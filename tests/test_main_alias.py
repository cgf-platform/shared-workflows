"""Tests for main-alias: the `main` alias never moves behind a newer publication.

The image updater deploys what the `main` alias names. Every push to main publishes
`main-<sha>` and then moves `main` to it, but a run can finish late: an older run that failed
at signing and is re-run (the annotation says to re-run it) would otherwise move `main` back
to its commit while a newer commit is already deployed. The action reads the commit that the
current `main` names (its `org.opencontainers.image.revision` label) and asks GitHub how the
commit just published relates to it. What is pinned here:
- `decide` (pure) moves `main` on `ahead` and `identical`, keeps it on `behind` and
  `diverged`, and refuses any other answer;
- the revision is read from the image config of `main`, for a single image and for an index
  of platforms, and an image with no label, no config or no labels has none;
- the command line, run for real with `docker` and `gh` faked: `ahead` and `identical` write
  `move=true`; `behind` and `diverged` write `move=false`, with a notice that the image is
  pushed and signed and `main` stays, and succeed; no `main` yet, a `main` with no revision
  label, or one whose label is not a commit SHA moves it without asking GitHub; any error,
  from the registry (but "not found") or from the API, fails the step and writes nothing;
- every call to GitHub is one read (`gh api <path> --jq .status`) of the repository that the
  workflow runs in, and the commit and the revision reach the URL only as full SHAs;
- the action takes the image and a token, gives back `move`, and reads the commit and the
  repository from the run, never from an input.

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

ACTION_DIR = REPO_ROOT / ".github/actions/main-alias"
SCRIPT_PATH = ACTION_DIR / "alias.py"
ACTION = ".github/actions/main-alias/action.yml"
_spec = importlib.util.spec_from_file_location("alias", SCRIPT_PATH)
alias = importlib.util.module_from_spec(_spec)
sys.modules["alias"] = alias
_spec.loader.exec_module(alias)

IMAGE = "ghcr.io/cgf-dsi/batio-api"
REPOSITORY = "cgf-dsi/batio-api"
MAIN_COMMIT = "a" * 40
NEW_COMMIT = "b" * 40
LABEL = "org.opencontainers.image.revision"


def image_config(revision: str | None = MAIN_COMMIT) -> dict:
    """What `docker buildx imagetools inspect --format '{{json .Image}}'` prints for one image."""
    config: dict = {"Env": ["PATH=/usr/bin"]}
    if revision is not None:
        config["Labels"] = {LABEL: revision, "org.opencontainers.image.source": "https://github.com/x/y"}
    return {"architecture": "amd64", "os": "linux", "config": config}


class DecideTest(unittest.TestCase):
    def test_a_commit_ahead_of_main_or_the_same_moves_it(self) -> None:
        for status in ("ahead", "identical"):
            with self.subTest(status):
                self.assertTrue(alias.decide(status))

    def test_a_commit_behind_main_or_diverged_from_it_leaves_it(self) -> None:
        for status in ("behind", "diverged"):
            with self.subTest(status):
                self.assertFalse(alias.decide(status))

    def test_any_other_answer_is_refused_never_read_as_a_yes(self) -> None:
        for status in ("", "AHEAD", "ahead ", "ahead\nbehind", "null", "unknown", "ahead_by", "0"):
            with self.subTest(status):
                with self.assertRaisesRegex(ValueError, "status"):
                    alias.decide(status)


class RevisionTest(unittest.TestCase):
    def test_the_revision_label_of_a_single_image(self) -> None:
        self.assertEqual(MAIN_COMMIT, alias.revision_of(image_config()))

    def test_an_index_of_platforms_gives_the_label_of_the_first_that_has_one(self) -> None:
        index = {"linux/amd64": image_config(None), "linux/arm64": image_config(NEW_COMMIT)}

        self.assertEqual(NEW_COMMIT, alias.revision_of(index))

    def test_an_image_without_the_label_has_no_revision(self) -> None:
        for name, document in (
            ("no labels", image_config(None)),
            ("other labels", {"config": {"Labels": {"a": "b"}}}),
            ("null labels", {"config": {"Labels": None}}),
            ("no config", {"architecture": "amd64"}),
            ("null config", {"config": None}),
            ("empty", {}),
            ("null document", None),
            ("a list", []),
            ("a string", "x"),
            ("a label that is not text", {"config": {"Labels": {LABEL: 7}}}),
        ):
            with self.subTest(name):
                self.assertEqual("", alias.revision_of(document))


class ScriptTest(unittest.TestCase):
    """The command line, run for real with `docker` and `gh` faked."""

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.output = self.directory / "output"
        self.gh_calls = self.directory / "gh.calls"
        self.docker_calls = self.directory / "docker.calls"

    def run_script(
        self,
        docker: str,
        gh: str = "exit 99",
        environ: dict[str, str] | None = None,
        omit: tuple[str, ...] = (),
    ) -> subprocess.CompletedProcess:
        bin_dir = self.directory / "bin"
        bin_dir.mkdir(exist_ok=True)
        for command, calls, body in (("docker", self.docker_calls, docker), ("gh", self.gh_calls, gh)):
            fake = bin_dir / command
            fake.write_text(f'#!/bin/sh\necho "$*" >> {calls}\n{body}\n')
            fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        env = {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "IMAGE": IMAGE,
            "GITHUB_SHA": NEW_COMMIT,
            "GITHUB_REPOSITORY": REPOSITORY,
            "GITHUB_OUTPUT": str(self.output),
            "GH_TOKEN": "token-that-must-not-be-printed",
            **(environ or {}),
        }
        for name in omit:
            del env[name]
        return subprocess.run(
            [sys.executable, "-I", str(SCRIPT_PATH)],
            env=env, capture_output=True, text=True, timeout=60, check=False,
        )

    @staticmethod
    def registry_says(document: object) -> str:
        return "cat <<'EOF'\n" + json.dumps(document) + "\nEOF\n"

    @staticmethod
    def github_says(status: str) -> str:
        return f"echo '{status}'"

    def written(self) -> str:
        return self.output.read_text(encoding="utf-8") if self.output.exists() else ""

    def calls(self, path: Path) -> list[str]:
        return path.read_text().splitlines() if path.exists() else []

    def test_a_commit_ahead_of_main_moves_it(self) -> None:
        done = self.run_script(self.registry_says(image_config()), self.github_says("ahead"))

        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        self.assertEqual("move=true\n", self.written())
        self.assertNotIn("::notice", done.stdout)
        self.assertNotIn("::error", done.stdout)

    def test_the_same_commit_moves_it(self) -> None:
        # A re-run of the publication that main already names.
        done = self.run_script(self.registry_says(image_config(NEW_COMMIT)), self.github_says("identical"))

        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        self.assertEqual("move=true\n", self.written())

    def test_a_commit_behind_main_leaves_it_and_succeeds_with_a_notice(self) -> None:
        done = self.run_script(self.registry_says(image_config()), self.github_says("behind"))

        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        self.assertEqual("move=false\n", self.written())
        notice = re.findall(r"^::notice[^\n]*$", done.stdout, re.MULTILINE)
        self.assertEqual(1, len(notice), done.stdout)
        self.assertIn("pushed and signed", notice[0])
        self.assertIn("main stays", notice[0])
        self.assertIn(MAIN_COMMIT, notice[0])
        self.assertIn(NEW_COMMIT, notice[0])
        self.assertNotIn("::error", done.stdout)

    def test_a_commit_that_diverged_from_main_leaves_it_and_succeeds_with_a_notice(self) -> None:
        done = self.run_script(self.registry_says(image_config()), self.github_says("diverged"))

        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        self.assertEqual("move=false\n", self.written())
        self.assertRegex(done.stdout, r"::notice[^\n]*pushed and signed[^\n]*main stays")
        self.assertIn(MAIN_COMMIT, done.stdout)

    def test_no_main_yet_moves_it_without_asking_github(self) -> None:
        done = self.run_script(f"echo 'ERROR: {IMAGE}:main: not found' >&2; exit 1")

        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        self.assertEqual("move=true\n", self.written())
        self.assertEqual([], self.calls(self.gh_calls))

    def test_a_main_without_a_revision_label_moves_without_asking_github(self) -> None:
        for name, document in (("no labels", image_config(None)), ("no config", {"os": "linux"}), ("null", None)):
            with self.subTest(name):
                self.output.unlink(missing_ok=True)

                done = self.run_script(self.registry_says(document))

                self.assertEqual(0, done.returncode, done.stdout + done.stderr)
                self.assertEqual("move=true\n", self.written())
                self.assertEqual([], self.calls(self.gh_calls))

    def test_a_label_that_is_not_a_commit_sha_moves_main_with_a_warning_and_never_reaches_a_url(self) -> None:
        for revision in ("main", "../../orgs/x", NEW_COMMIT[:39], NEW_COMMIT.upper(), NEW_COMMIT + "0", "a b"):
            with self.subTest(revision):
                self.output.unlink(missing_ok=True)
                self.gh_calls.unlink(missing_ok=True)

                done = self.run_script(self.registry_says(image_config(revision)))

                self.assertEqual(0, done.returncode, done.stdout + done.stderr)
                self.assertEqual("move=true\n", self.written())
                self.assertRegex(done.stdout, r"::warning[^\n]*not a commit SHA")
                self.assertEqual([], self.calls(self.gh_calls))

    def test_github_is_asked_once_how_the_new_commit_relates_to_the_one_main_names(self) -> None:
        self.run_script(self.registry_says(image_config()), self.github_says("ahead"))

        self.assertEqual(
            [f"api repos/{REPOSITORY}/compare/{MAIN_COMMIT}...{NEW_COMMIT} --jq .status"],
            self.calls(self.gh_calls),
        )

    def test_the_registry_is_asked_for_the_image_config_of_the_main_alias_only(self) -> None:
        self.run_script(self.registry_says(image_config()), self.github_says("ahead"))

        self.assertEqual(
            [f"buildx imagetools inspect {IMAGE}:main --format {{{{json .Image}}}}"],
            self.calls(self.docker_calls),
        )

    def test_every_call_to_github_is_a_read(self) -> None:
        self.run_script(self.registry_says(image_config()), self.github_says("ahead"))

        calls = self.calls(self.gh_calls)
        self.assertTrue(calls)
        for call in calls:
            with self.subTest(call):
                arguments = call.split()
                self.assertEqual("api", arguments[0])
                self.assertFalse(
                    {"-X", "--method", "-f", "-F", "--field", "--raw-field", "--input", "-i"} & set(arguments)
                )

    def test_an_api_error_fails_the_step_and_writes_nothing(self) -> None:
        done = self.run_script(
            self.registry_says(image_config()), "echo 'gh: Not Found (HTTP 404)' >&2; exit 1"
        )

        self.assertEqual(1, done.returncode)
        self.assertRegex(done.stdout, r"::error[^\n]*" + MAIN_COMMIT + r"[^\n]*" + NEW_COMMIT)
        self.assertRegex(done.stdout, r"::error[^\n]*Not Found \(HTTP 404\)")
        self.assertEqual("", self.written())

    def test_an_answer_that_is_not_a_known_status_fails_the_step_and_writes_nothing(self) -> None:
        for answer in ("", "ahead behind", "null", "weird"):
            with self.subTest(answer):
                self.gh_calls.unlink(missing_ok=True)

                done = self.run_script(self.registry_says(image_config()), f"echo '{answer}'")

                self.assertEqual(1, done.returncode)
                self.assertRegex(done.stdout, r"::error[^\n]*status")
                self.assertEqual("", self.written())

    def test_a_registry_error_other_than_not_found_fails_the_step_and_says_what_it_was(self) -> None:
        for stderr in (
            f"ERROR: failed to authorize: {IMAGE}:main: 401 Unauthorized",
            "ERROR: failed to do request: dial tcp: connection refused",
            f"ERROR: {IMAGE}:main: not found in the cache, retry",
            "not found: but only in the middle",
        ):
            with self.subTest(stderr):
                self.gh_calls.unlink(missing_ok=True)

                done = self.run_script(f"echo '{stderr}' >&2; exit 1", self.github_says("ahead"))

                self.assertEqual(1, done.returncode)
                self.assertRegex(done.stdout, r"::error[^\n]*" + re.escape(stderr))
                self.assertEqual("", self.written())
                self.assertEqual([], self.calls(self.gh_calls))

    def test_a_registry_answer_that_is_not_json_fails_the_step(self) -> None:
        done = self.run_script("echo 'this is not json'", self.github_says("ahead"))

        self.assertEqual(1, done.returncode)
        self.assertRegex(done.stdout, r"::error[^\n]*main")
        self.assertEqual("", self.written())
        self.assertEqual([], self.calls(self.gh_calls))

    def test_an_error_message_stays_on_one_annotation_line(self) -> None:
        done = self.run_script("printf 'first line\\nsecond line\\n' >&2; exit 1")

        self.assertEqual(1, done.returncode)
        self.assertRegex(done.stdout, r"::error[^\n]*first line second line")

    def test_a_commit_that_is_not_a_full_sha_is_refused_before_any_call(self) -> None:
        for commit in ("main", "", "../x", NEW_COMMIT[:39], NEW_COMMIT.upper()):
            with self.subTest(commit):
                done = self.run_script(self.registry_says(image_config()), "exit 0", {"GITHUB_SHA": commit})

                self.assertEqual(1, done.returncode)
                self.assertRegex(done.stdout, r"::error")
                self.assertEqual("", self.written())
                self.assertEqual([], self.calls(self.gh_calls))
                self.assertEqual([], self.calls(self.docker_calls))

    def test_an_input_that_is_missing_is_refused(self) -> None:
        for variable in ("IMAGE", "GITHUB_SHA", "GITHUB_REPOSITORY", "GITHUB_OUTPUT"):
            with self.subTest(variable):
                self.docker_calls.unlink(missing_ok=True)

                done = self.run_script(self.registry_says(image_config()), omit=(variable,))

                self.assertEqual(1, done.returncode)
                self.assertRegex(done.stdout, r"::error[^\n]*" + variable)
                self.assertEqual("", self.written())
                self.assertEqual([], self.calls(self.docker_calls))

    def test_the_token_is_not_printed(self) -> None:
        for gh in (self.github_says("ahead"), "echo 'gh: bad credentials' >&2; exit 1"):
            with self.subTest(gh):
                done = self.run_script(self.registry_says(image_config()), gh)

                self.assertNotIn("token-that-must-not-be-printed", done.stdout + done.stderr)


class ActionTest(unittest.TestCase):
    def action(self) -> dict:
        return read_repo_yaml(ACTION)

    def test_the_action_takes_an_image_and_a_token_and_gives_back_whether_main_moves(self) -> None:
        action = self.action()

        self.assertEqual({"image", "github-token"}, set(action["inputs"]))
        self.assertIs(True, action["inputs"]["image"]["required"])
        self.assertIs(True, action["inputs"]["github-token"]["required"])
        self.assertEqual({"move"}, set(action["outputs"]))
        self.assertEqual("${{ steps.decide.outputs.move }}", action["outputs"]["move"]["value"])
        self.assertEqual("composite", action["runs"]["using"])

    def test_the_commit_and_the_repository_are_the_runs_own_not_inputs(self) -> None:
        # An input could name another commit, or another repository, and move `main` there.
        step = self.action()["runs"]["steps"][0]

        self.assertEqual({"image", "github-token"}, set(self.action()["inputs"]))
        self.assertNotIn("GITHUB_SHA", step["env"])
        self.assertNotIn("GITHUB_REPOSITORY", step["env"])

    def test_the_step_takes_its_inputs_from_the_environment_not_from_the_script_text(self) -> None:
        steps = self.action()["runs"]["steps"]

        self.assertEqual(1, len(steps))
        step = steps[0]
        self.assertEqual("decide", step["id"])
        self.assertEqual("bash", step["shell"])
        self.assertEqual(
            {
                "IMAGE": "${{ inputs.image }}",
                "GH_TOKEN": "${{ inputs.github-token }}",
                "ACTION_PATH": "${{ github.action_path }}",
            },
            step["env"],
        )
        self.assertNotIn("${{", step["run"])
        self.assertIn("set -euo pipefail", step["run"])
        self.assertIn('python3 -I "$ACTION_PATH/alias.py"', step["run"])

    def test_the_step_has_no_condition_and_never_continues_on_error(self) -> None:
        step = self.action()["runs"]["steps"][0]

        self.assertNotIn("if", step)
        self.assertNotIn("continue-on-error", step)


if __name__ == "__main__":
    unittest.main()
