"""Tests for find-healthy-commit: the commit of `main` that already ran healthy in development.

A product publishes every push to `main` as `main-<sha>` and the cluster reports the commit
status `dev/healthy` on the commit once that image runs healthy. A release promotes such a
commit's image to `vX.Y.Z`; this action finds the commit. What is pinned here:
- `find` (pure) returns the newest of the given commits whose latest `dev/healthy` status is
  `success`; a later `failure` overrides an earlier `success`, as in GitHub's combined status,
  and a later `success` an earlier `failure`; other contexts and other states never count;
- a commit asked for by SHA must be a full 40-digit SHA, one of the commits searched, and
  healthy: it is refused otherwise, in a message that names it, and never replaced by another;
- the command line reads the commits and the statuses the action fetched, writes the commit
  to `$GITHUB_OUTPUT` and refuses with an error annotation, and fails closed on a file that is
  not what the API returns;
- the action's script, run for real with `gh` faked, makes read-only calls only (the last 100
  commits of `main`, then the combined status of each, or of the one asked for), takes its
  inputs from the environment, and a failed call fails the step.

Run from the repo root:  python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from yaml_helpers import REPO_ROOT, read_repo_yaml

ACTION_DIR = REPO_ROOT / ".github/actions/find-healthy-commit"
SCRIPT_PATH = ACTION_DIR / "healthy.py"
ACTION = ".github/actions/find-healthy-commit/action.yml"
_spec = importlib.util.spec_from_file_location("healthy", SCRIPT_PATH)
healthy = importlib.util.module_from_spec(_spec)
sys.modules["healthy"] = healthy
_spec.loader.exec_module(healthy)

REPOSITORY = "cgf-dsi/batio-api"


def sha(n: int) -> str:
    return f"{n:040x}"


def status(state: str = "success", context: str = "dev/healthy", **extra: object) -> dict:
    return {"context": context, "state": state, **extra}


def healthy_status() -> list[dict]:
    return [status()]


class FindTest(unittest.TestCase):
    def test_newest_healthy_commit_chosen(self) -> None:
        commits = [sha(1), sha(2), sha(3), sha(4)]
        statuses = {sha(1): [], sha(2): healthy_status(), sha(3): healthy_status(), sha(4): healthy_status()}

        self.assertEqual(sha(2), healthy.find(commits, statuses, None))

    def test_the_newest_commit_is_taken_when_it_is_healthy(self) -> None:
        commits = [sha(1), sha(2)]
        statuses = {sha(1): healthy_status(), sha(2): healthy_status()}

        self.assertEqual(sha(1), healthy.find(commits, statuses, ""))

    def test_given_commit_without_status_refused(self) -> None:
        commits = [sha(1), sha(2)]
        statuses = {sha(1): [], sha(2): healthy_status()}

        with self.assertRaisesRegex(LookupError, sha(1)):
            healthy.find(commits, statuses, sha(1))

    def test_a_commit_with_no_entry_at_all_is_not_healthy(self) -> None:
        with self.assertRaisesRegex(LookupError, sha(1)):
            healthy.find([sha(1)], {}, sha(1))

    def test_given_commit_that_is_healthy_is_returned_even_when_it_is_not_the_newest(self) -> None:
        commits = [sha(1), sha(2), sha(3)]
        statuses = {sha(1): healthy_status(), sha(2): [], sha(3): healthy_status()}

        self.assertEqual(sha(3), healthy.find(commits, statuses, sha(3)))

    def test_given_commit_is_never_replaced_by_another_healthy_one(self) -> None:
        commits = [sha(1), sha(2)]
        statuses = {sha(1): healthy_status(), sha(2): [status("failure")]}

        with self.assertRaises(LookupError):
            healthy.find(commits, statuses, sha(2))

    def test_failed_status_is_not_healthy(self) -> None:
        commits = [sha(1), sha(2)]
        statuses = {sha(1): [status("failure")], sha(2): healthy_status()}

        self.assertEqual(sha(2), healthy.find(commits, statuses, None))
        with self.assertRaisesRegex(LookupError, sha(1) + r".*failure"):
            healthy.find(commits, statuses, sha(1))

    def test_a_state_other_than_success_is_not_healthy(self) -> None:
        for state in ("failure", "error", "pending", "SUCCESS", "succeeded", ""):
            with self.subTest(state):
                with self.assertRaises(LookupError):
                    healthy.find([sha(1)], {sha(1): [status(state)]}, None)

    def test_none_healthy_refused(self) -> None:
        commits = [sha(1), sha(2), sha(3)]
        statuses = {sha(1): [], sha(2): [status("failure")], sha(3): [status("pending")]}

        with self.assertRaisesRegex(LookupError, r"none of the last 3 commits"):
            healthy.find(commits, statuses, None)

    def test_no_commits_refused(self) -> None:
        with self.assertRaisesRegex(LookupError, r"none of the last 0 commits"):
            healthy.find([], {}, None)

    def test_only_the_dev_healthy_context_counts(self) -> None:
        for context in ("ci/build", "dev/healthy-ish", "prod/healthy", "dev/Healthy", "Dev/healthy", "healthy", ""):
            with self.subTest(context):
                with self.assertRaises(LookupError):
                    healthy.find([sha(1)], {sha(1): [status("success", context)]}, None)

    def test_other_contexts_do_not_hide_the_healthy_one(self) -> None:
        statuses = {sha(1): [status("failure", "ci/build"), status("success"), status("pending", "ci/lint")]}

        self.assertEqual(sha(1), healthy.find([sha(1)], statuses, None))

    def test_a_later_failure_overrides_an_earlier_success(self) -> None:
        # The combined status keeps the latest status of each context: a pod that went
        # unhealthy after it was healthy is not healthy.
        statuses = {
            sha(1): [
                status("success", id=1, created_at="2026-12-20T10:00:00Z"),
                status("failure", id=2, created_at="2026-12-20T11:00:00Z"),
            ]
        }

        with self.assertRaisesRegex(LookupError, sha(1)):
            healthy.find([sha(1)], statuses, sha(1))
        with self.assertRaises(LookupError):
            healthy.find([sha(1)], statuses, None)

    def test_a_later_success_overrides_an_earlier_failure(self) -> None:
        statuses = {
            sha(1): [
                status("failure", id=1, created_at="2026-12-20T10:00:00Z"),
                status("success", id=2, created_at="2026-12-20T11:00:00Z"),
            ]
        }

        self.assertEqual(sha(1), healthy.find([sha(1)], statuses, None))

    def test_the_latest_status_wins_whatever_the_order_of_the_list(self) -> None:
        older, newer = (
            status("success", id=1, created_at="2026-12-20T10:00:00Z"),
            status("failure", id=2, created_at="2026-12-20T11:00:00Z"),
        )
        for listed in ([older, newer], [newer, older]):
            with self.subTest(order=[s["state"] for s in listed]):
                with self.assertRaises(LookupError):
                    healthy.find([sha(1)], {sha(1): listed}, None)

    def test_statuses_of_the_same_second_are_ordered_by_id(self) -> None:
        at = "2026-12-20T10:00:00Z"
        failure_last = [status("success", id=7, created_at=at), status("failure", id=8, created_at=at)]
        success_last = [status("failure", id=8, created_at=at), status("success", id=9, created_at=at)]

        with self.assertRaises(LookupError):
            healthy.find([sha(1)], {sha(1): failure_last}, None)
        self.assertEqual(sha(1), healthy.find([sha(1)], {sha(1): success_last}, None))

    def test_statuses_that_carry_no_time_are_read_newest_first_as_the_api_lists_them(self) -> None:
        newest_first_failure = [status("failure"), status("success")]
        newest_first_success = [status("success"), status("failure")]

        with self.assertRaises(LookupError):
            healthy.find([sha(1)], {sha(1): newest_first_failure}, None)
        self.assertEqual(sha(1), healthy.find([sha(1)], {sha(1): newest_first_success}, None))

    def test_a_commit_that_is_not_among_the_searched_ones_is_refused_by_name(self) -> None:
        commits = [sha(1), sha(2)]
        statuses = {sha(3): healthy_status()}

        with self.assertRaisesRegex(LookupError, sha(3) + r".*not among the last 2 commits of main"):
            healthy.find(commits, statuses, sha(3))

    def test_a_commit_that_is_not_a_full_sha_is_refused(self) -> None:
        commits = [sha(1)]
        statuses = {sha(1): healthy_status()}
        refused = {
            "a branch": "main",
            "a short sha": sha(1)[:7],
            "39 digits": sha(1)[:39],
            "41 digits": sha(1) + "0",
            "upper case": sha(255).upper(),
            "a leading space": " " + sha(1),
            "a trailing newline": sha(1) + "\n",
            "not hex": "g" * 40,
            "a ref": "refs/heads/main",
            "a revision expression": "HEAD~1",
        }
        for case, wanted in refused.items():
            with self.subTest(case):
                with self.assertRaisesRegex(ValueError, r"40"):
                    healthy.find(commits, statuses, wanted)


class CommandLineTest(unittest.TestCase):
    """The command line the action calls: what the action fetched in, the commit out."""

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.commits = self.directory / "commits.txt"
        self.statuses = self.directory / "statuses"
        self.statuses.mkdir()
        self.output = self.directory / "output"

    def write_commits(self, *commits: str) -> None:
        self.commits.write_text("".join(f"{commit}\n" for commit in commits), encoding="utf-8")

    def write_status(self, commit: str, *statuses: dict, state: str = "success") -> None:
        """What `GET /repos/{repo}/commits/{sha}/status` returns for `commit`."""
        body = {"state": state, "sha": commit, "total_count": len(statuses), "statuses": list(statuses)}
        (self.statuses / f"{commit}.json").write_text(json.dumps(body), encoding="utf-8")

    def run_cli(self, **env: str) -> subprocess.CompletedProcess:
        full_env = {
            "PATH": os.environ["PATH"],
            "COMMITS_FILE": str(self.commits),
            "STATUSES_DIR": str(self.statuses),
            "WANTED_COMMIT": "",
            "GITHUB_OUTPUT": str(self.output),
            **env,
        }
        return subprocess.run(
            [sys.executable, "-I", str(SCRIPT_PATH)],
            env=full_env, capture_output=True, text=True, timeout=60, check=False,
        )

    def written(self) -> str:
        return self.output.read_text(encoding="utf-8") if self.output.exists() else ""

    def test_the_newest_healthy_commit_is_written_as_the_output(self) -> None:
        self.write_commits(sha(1), sha(2), sha(3))
        self.write_status(sha(1), status("failure"), state="failure")
        self.write_status(sha(2), status())
        self.write_status(sha(3), status())

        done = self.run_cli()

        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        self.assertEqual(f"commit={sha(2)}\n", self.written())
        self.assertIn(sha(2), done.stdout)

    def test_a_commit_asked_for_is_the_one_checked(self) -> None:
        self.write_commits(sha(1), sha(2))
        self.write_status(sha(2), status())

        done = self.run_cli(WANTED_COMMIT=sha(2))

        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        self.assertEqual(f"commit={sha(2)}\n", self.written())

    def test_a_commit_asked_for_that_is_not_healthy_is_refused_and_nothing_is_written(self) -> None:
        self.write_commits(sha(1), sha(2))
        self.write_status(sha(1), status())
        self.write_status(sha(2), status("failure"), state="failure")

        done = self.run_cli(WANTED_COMMIT=sha(2))

        self.assertEqual(1, done.returncode)
        self.assertRegex(done.stdout, r"::error title=No healthy commit::.*" + sha(2))
        self.assertEqual("", self.written())

    def test_no_healthy_commit_is_refused_and_nothing_is_written(self) -> None:
        self.write_commits(sha(1))
        self.write_status(sha(1))

        done = self.run_cli()

        self.assertEqual(1, done.returncode)
        self.assertRegex(done.stdout, r"::error title=No healthy commit::none of the last 1 commits")
        self.assertEqual("", self.written())

    def test_a_status_file_that_is_absent_means_no_status_for_that_commit(self) -> None:
        # Only the commit asked for is fetched; the others have no file.
        self.write_commits(sha(1), sha(2))
        self.write_status(sha(2), status())

        done = self.run_cli()

        self.assertEqual(0, done.returncode, done.stdout)
        self.assertEqual(f"commit={sha(2)}\n", self.written())

    def test_files_that_are_not_what_the_api_returns_fail_closed(self) -> None:
        self.write_commits(sha(1))
        cases = {
            "statuses that are not JSON": "<html>rate limited</html>",
            "a body that is not an object": "[]",
            "a body without statuses": json.dumps({"state": "success"}),
            "statuses that are not a list": json.dumps({"statuses": {"state": "success"}}),
            "a status that is not an object": json.dumps({"statuses": ["success"]}),
        }
        for case, body in cases.items():
            with self.subTest(case):
                (self.statuses / f"{sha(1)}.json").write_text(body, encoding="utf-8")

                done = self.run_cli()

                self.assertEqual(1, done.returncode)
                self.assertRegex(done.stdout, r"::error title=")
                self.assertEqual("", self.written())

    def test_a_commit_list_that_is_not_full_shas_is_refused(self) -> None:
        for case, content in {
            "a short sha": "abc1234\n",
            "a blank line": f"{sha(1)}\n\n",
            "a word": "main\n",
        }.items():
            with self.subTest(case):
                self.commits.write_text(content, encoding="utf-8")

                done = self.run_cli()

                self.assertEqual(1, done.returncode)
                self.assertRegex(done.stdout, r"::error title=")
                self.assertEqual("", self.written())

    def test_a_commit_asked_for_that_is_not_a_full_sha_is_refused(self) -> None:
        self.write_commits(sha(1))
        self.write_status(sha(1), status())

        done = self.run_cli(WANTED_COMMIT="main")

        self.assertEqual(1, done.returncode)
        self.assertRegex(done.stdout, r"::error title=.*40")
        self.assertEqual("", self.written())

    def test_an_input_that_is_missing_is_refused(self) -> None:
        self.write_commits(sha(1))
        self.write_status(sha(1), status())
        for variable in ("COMMITS_FILE", "STATUSES_DIR", "GITHUB_OUTPUT"):
            with self.subTest(variable):
                env = {
                    "PATH": os.environ["PATH"], "COMMITS_FILE": str(self.commits),
                    "STATUSES_DIR": str(self.statuses), "GITHUB_OUTPUT": str(self.output),
                }
                del env[variable]

                done = subprocess.run(
                    [sys.executable, "-I", str(SCRIPT_PATH)],
                    env=env, capture_output=True, text=True, timeout=60, check=False,
                )

                self.assertEqual(1, done.returncode)
                self.assertRegex(done.stdout, r"::error title=.*" + variable)
                self.assertEqual("", self.written())


class ActionTest(unittest.TestCase):
    """The action's script, run for real with `gh` faked."""

    COMMITS = [sha(1), sha(2), sha(3)]

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.calls = self.directory / "gh.calls"
        self.output = self.directory / "output"

    def steps(self) -> list[dict]:
        return read_repo_yaml(ACTION)["runs"]["steps"]

    def find_step(self) -> dict:
        found = [step for step in self.steps() if step.get("id") == "find"]
        assert len(found) == 1, f"expected one step with id find, found {len(found)}"
        return found[0]

    def run_find(
        self,
        gh: str,
        commit: str = "",
        commits: list[str] | None = None,
    ) -> tuple[subprocess.CompletedProcess, list[str]]:
        """Run the step. `gh` is the body of the fake: it sees the arguments as "$@"."""
        bin_dir = self.directory / "bin"
        bin_dir.mkdir(exist_ok=True)
        fake = bin_dir / "gh"
        listed = "\n".join(self.COMMITS if commits is None else commits)
        fake.write_text(
            "#!/bin/sh\n"
            f'echo "$*" >> {self.calls}\n'
            'case "$2" in\n'
            f'  "repos/{REPOSITORY}/commits?sha=main&per_page=100") printf "%s\\n" "{listed}" ;;\n'
            "  *)\n"
            f"{gh}\n"
            "  ;;\n"
            "esac\n"
        )
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        env = {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "RUNNER_TEMP": str(self.directory),
            "GITHUB_OUTPUT": str(self.output),
            "GH_TOKEN": "token-that-must-not-be-printed",
            "REPOSITORY": REPOSITORY,
            "WANTED_COMMIT": commit,
            "ACTION_PATH": str(ACTION_DIR),
        }
        done = subprocess.run(
            ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", self.find_step()["run"]],
            env=env, capture_output=True, text=True, timeout=60, check=False,
        )
        calls = self.calls.read_text().splitlines() if self.calls.exists() else []
        return done, calls

    @staticmethod
    def combined_status(*states: str) -> str:
        """A fake gh answer for a commit's combined status: `states` are its dev/healthy statuses."""
        body = {"state": "success", "statuses": [{"context": "dev/healthy", "state": s} for s in states]}
        return "cat <<'EOF'\n" + json.dumps(body) + "\nEOF\n"

    def written(self) -> str:
        return self.output.read_text(encoding="utf-8") if self.output.exists() else ""

    def test_the_action_takes_a_repository_a_commit_and_a_token_and_gives_back_the_commit(self) -> None:
        action = read_repo_yaml(ACTION)

        self.assertEqual({"repository", "commit", "github-token"}, set(action["inputs"]))
        self.assertIs(True, action["inputs"]["repository"]["required"])
        self.assertIs(True, action["inputs"]["github-token"]["required"])
        self.assertIs(False, action["inputs"]["commit"]["required"])
        self.assertEqual("", action["inputs"]["commit"]["default"])
        self.assertEqual({"commit"}, set(action["outputs"]))
        self.assertEqual("${{ steps.find.outputs.commit }}", action["outputs"]["commit"]["value"])
        self.assertEqual("composite", action["runs"]["using"])

    def test_the_step_takes_its_inputs_from_the_environment_not_from_the_script_text(self) -> None:
        step = self.find_step()

        self.assertEqual("bash", step["shell"])
        self.assertEqual(
            {
                "GH_TOKEN": "${{ inputs.github-token }}",
                "REPOSITORY": "${{ inputs.repository }}",
                "WANTED_COMMIT": "${{ inputs.commit }}",
                "ACTION_PATH": "${{ github.action_path }}",
            },
            step["env"],
        )
        self.assertNotIn("${{", step["run"])
        self.assertIn("set -euo pipefail", step["run"])

    def test_it_reads_the_last_100_commits_of_main_and_the_status_of_each(self) -> None:
        done, calls = self.run_find(self.combined_status("success"))

        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        self.assertEqual(
            [
                f"api repos/{REPOSITORY}/commits?sha=main&per_page=100 --jq .[].sha",
                *[f"api repos/{REPOSITORY}/commits/{commit}/status?per_page=100" for commit in self.COMMITS],
            ],
            calls,
        )
        self.assertEqual(f"commit={sha(1)}\n", self.written())

    def test_the_newest_healthy_commit_is_the_output(self) -> None:
        gh = (
            'case "$2" in\n'
            f"  *{sha(1)}*)\n{self.combined_status('failure')}  ;;\n"
            f"  *)\n{self.combined_status('success')}  ;;\n"
            "esac"
        )

        done, _ = self.run_find(gh)

        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        self.assertEqual(f"commit={sha(2)}\n", self.written())

    def test_only_the_commit_asked_for_has_its_status_fetched(self) -> None:
        done, calls = self.run_find(self.combined_status("success"), commit=sha(2))

        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        self.assertEqual(2, len(calls), calls)
        self.assertEqual(f"api repos/{REPOSITORY}/commits/{sha(2)}/status?per_page=100", calls[1])
        self.assertEqual(f"commit={sha(2)}\n", self.written())

    def test_a_commit_asked_for_that_is_not_among_the_last_100_is_refused_without_another_call(self) -> None:
        done, calls = self.run_find(self.combined_status("success"), commit=sha(9))

        self.assertEqual(1, done.returncode)
        self.assertEqual(1, len(calls), calls)
        self.assertRegex(done.stdout, r"::error[^\n]*" + sha(9) + r"[^\n]*not among")
        self.assertEqual("", self.written())

    def test_a_commit_asked_for_that_is_not_a_sha_never_reaches_a_url(self) -> None:
        for wanted in ("main", "../../orgs/x", sha(2) + "/../x", "$(touch pwned)"):
            with self.subTest(wanted):
                self.calls.unlink(missing_ok=True)

                done, calls = self.run_find(self.combined_status("success"), commit=wanted)

                self.assertEqual(1, done.returncode)
                self.assertEqual(1, len(calls), calls)
                self.assertEqual("", self.written())

    def test_every_call_is_a_read(self) -> None:
        _, calls = self.run_find(self.combined_status("success"))

        self.assertTrue(calls)
        for call in calls:
            with self.subTest(call):
                arguments = call.split()
                self.assertEqual("api", arguments[0])
                self.assertFalse(
                    {"-X", "--method", "-f", "-F", "--field", "--raw-field", "--input", "-i"} & set(arguments)
                )

    def test_a_failed_call_fails_the_step_and_writes_nothing(self) -> None:
        done, calls = self.run_find("exit 1")

        self.assertNotEqual(0, done.returncode)
        self.assertEqual(1 + 1, len(calls), calls)
        self.assertEqual("", self.written())

    def test_the_commit_list_failing_fails_the_step_before_any_status_call(self) -> None:
        bin_dir = self.directory / "bin"
        bin_dir.mkdir()
        fake = bin_dir / "gh"
        fake.write_text(f'#!/bin/sh\necho "$*" >> {self.calls}\nexit 1\n')
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        env = {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "RUNNER_TEMP": str(self.directory),
            "GITHUB_OUTPUT": str(self.output), "REPOSITORY": REPOSITORY, "WANTED_COMMIT": "",
            "ACTION_PATH": str(ACTION_DIR), "GH_TOKEN": "x",
        }

        done = subprocess.run(
            ["bash", "-e", "-o", "pipefail", "-c", self.find_step()["run"]],
            env=env, capture_output=True, text=True, timeout=60, check=False,
        )

        self.assertNotEqual(0, done.returncode)
        self.assertEqual(1, len(self.calls.read_text().splitlines()))
        self.assertEqual("", self.written())

    def test_a_sha_that_the_api_returns_malformed_is_refused_before_it_reaches_a_url_or_a_path(self) -> None:
        for malformed in ("not-a-sha", sha(255).upper(), sha(1)[:39], sha(1) + "0", "../../etc/passwd", "a b"):
            with self.subTest(malformed):
                self.calls.unlink(missing_ok=True)

                done, calls = self.run_find(self.combined_status("success"), commits=[malformed, sha(1)])

                self.assertNotEqual(0, done.returncode)
                self.assertEqual(1, len(calls), calls)
                self.assertRegex(done.stdout, r"::error title=Unexpected commit::")
                self.assertEqual("", self.written())

    def test_the_token_is_not_printed(self) -> None:
        done, _ = self.run_find(self.combined_status("success"))

        self.assertNotIn("token-that-must-not-be-printed", done.stdout + done.stderr)

    def test_a_later_status_of_the_same_context_overrides_an_earlier_one(self) -> None:
        # The combined endpoint already keeps one per context; a listing of the history must give
        # the same answer: the later failure wins.
        status_history = json.dumps(
            {
                "state": "failure",
                "statuses": [
                    {"context": "dev/healthy", "state": "failure", "id": 2, "created_at": "2026-12-20T11:00:00Z"},
                    {"context": "dev/healthy", "state": "success", "id": 1, "created_at": "2026-12-20T10:00:00Z"},
                ],
            }
        )

        done, _ = self.run_find(f"cat <<'EOF'\n{status_history}\nEOF\n")

        self.assertEqual(1, done.returncode)
        self.assertRegex(done.stdout, r"::error title=No healthy commit::")
        self.assertEqual("", self.written())

    def test_the_script_never_calls_a_command_made_of_the_commit_input(self) -> None:
        script = self.find_step()["run"]

        self.assertIsNone(re.search(r"\beval\b", script))
        self.assertIsNone(re.search(r"\bbash -c\b|\bsh -c\b", script))


if __name__ == "__main__":
    unittest.main()
