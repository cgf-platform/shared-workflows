"""Tests for release-commit: the commit of `main` that a release tags.

A product publishes every push to `main` as `main-<sha>`, signed and with its SBOM attested, and
then moves the alias `main` to it, only forward (main-alias). A release tags one of those images
`vX.Y.Z` without rebuilding it: by default the one that `main` names, the newest image that was
published; or the commit the person asked for. No commit status is read: since platform-gitops
ADR-018 a release no longer waits for an environment to report the commit healthy, as staging
proves a release before Promote takes it to prod. What is pinned here:
- `find` (pure): a commit asked for must be a full 40-digit SHA among the last commits of `main`,
  and is never replaced by the one `main` names; with none asked for, the commit that `main`
  names, if it is a full SHA among them. Anything else is refused, in a message that names it;
- the command line reads `<image>:main` only when no commit is asked for, with main-alias's own
  reading of what `main` names, writes the commit to `$GITHUB_OUTPUT`, and refuses with an error
  annotation: no `main` yet, or a registry that cannot be read, is not a commit to release;
- the action's script, run for real with `gh` and `docker` faked: one read of the last 100
  commits of `main` and no status call, its inputs taken from the environment.

Run from the repo root:  python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import importlib.util
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from yaml_helpers import REPO_ROOT, read_repo_yaml

ACTION_DIR = REPO_ROOT / ".github/actions/release-commit"
SCRIPT_PATH = ACTION_DIR / "release_commit.py"
ACTION = ".github/actions/release-commit/action.yml"
_spec = importlib.util.spec_from_file_location("release_commit", SCRIPT_PATH)
release_commit = importlib.util.module_from_spec(_spec)
sys.modules["release_commit"] = release_commit
_spec.loader.exec_module(release_commit)

REPOSITORY = "cgf-dsi/batio-api"
IMAGE = "ghcr.io/cgf-dsi/batio-api"
LABEL = "org.opencontainers.image.revision"


def sha(n: int) -> str:
    return f"{n:040x}"


COMMITS = [sha(1), sha(2), sha(3)]


def image_config(revision: str | None) -> dict:
    """What `docker buildx imagetools inspect --format '{{json .Image}}'` prints for one image."""
    config: dict = {"Env": ["PATH=/usr/bin"]}
    if revision is not None:
        config["Labels"] = {LABEL: revision}
    return {"architecture": "amd64", "os": "linux", "config": config}


class FindTest(unittest.TestCase):
    def test_the_commit_that_main_names_is_released_when_none_is_asked_for(self) -> None:
        self.assertEqual(sha(2), release_commit.find(COMMITS, "", sha(2)))

    def test_a_commit_asked_for_is_released_and_never_replaced_by_the_one_main_names(self) -> None:
        self.assertEqual(sha(3), release_commit.find(COMMITS, sha(3), sha(1)))
        self.assertEqual(sha(3), release_commit.find(COMMITS, sha(3), ""))

    def test_a_commit_asked_for_that_is_not_a_full_sha_is_refused(self) -> None:
        for wanted in ("abc", "AB" * 20, "main", sha(1)[:7], sha(1) + "\n", "v1.2.3"):
            with self.subTest(wanted):
                with self.assertRaisesRegex(ValueError, "not a full 40-digit"):
                    release_commit.find(COMMITS, wanted, sha(1))

    def test_a_commit_asked_for_that_is_not_among_the_last_commits_of_main_is_refused_by_name(self) -> None:
        with self.assertRaisesRegex(LookupError, f"{sha(9)} is not among the last 3 commits of main"):
            release_commit.find(COMMITS, sha(9), sha(1))

    def test_the_commits_are_those_of_the_default_branch_and_the_refusal_names_it(self) -> None:
        with self.assertRaisesRegex(LookupError, f"{sha(9)} is not among the last 3 commits of master"):
            release_commit.find(COMMITS, sha(9), sha(1), IMAGE, "master")
        with self.assertRaisesRegex(LookupError, "not one of the last 3 commits of master"):
            release_commit.find(COMMITS, "", sha(9), IMAGE, "master")

    def test_a_main_that_names_no_commit_is_refused(self) -> None:
        with self.assertRaisesRegex(LookupError, f"{IMAGE}:main names no commit"):
            release_commit.find(COMMITS, "", "", IMAGE)

    def test_a_main_that_names_anything_but_one_of_the_last_commits_of_main_is_refused_by_name(self) -> None:
        for revision in ("v1.2.3", sha(9), sha(2)[:7], "AB" * 20):
            with self.subTest(revision):
                with self.assertRaisesRegex(LookupError, f"names {revision}"):
                    release_commit.find(COMMITS, "", revision, IMAGE)


class CommandLineTest(unittest.TestCase):
    """The command line, run for real with `docker` faked."""

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.output = self.directory / "output"
        self.docker_calls = self.directory / "docker.calls"
        self.commits = self.directory / "commits.txt"
        self.commits.write_text("\n".join(COMMITS) + "\n", encoding="utf-8")

    def run_script(self, docker: str, environ: dict[str, str] | None = None, omit: tuple[str, ...] = ()) -> subprocess.CompletedProcess:
        bin_dir = self.directory / "bin"
        bin_dir.mkdir(exist_ok=True)
        fake = bin_dir / "docker"
        fake.write_text(f'#!/bin/sh\necho "$*" >> {self.docker_calls}\n{docker}\n')
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        env = {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "COMMITS_FILE": str(self.commits),
            "IMAGE": IMAGE,
            "WANTED_COMMIT": "",
            "GITHUB_OUTPUT": str(self.output),
            **(environ or {}),
        }
        for name in omit:
            del env[name]
        return subprocess.run(
            [sys.executable, "-I", str(SCRIPT_PATH)], env=env, capture_output=True, text=True, timeout=60, check=False
        )

    @staticmethod
    def registry_says(document: object) -> str:
        return "cat <<'EOF'\n" + json.dumps(document) + "\nEOF\n"

    def written(self) -> str:
        return self.output.read_text(encoding="utf-8") if self.output.exists() else ""

    def docker(self) -> list[str]:
        return self.docker_calls.read_text().splitlines() if self.docker_calls.exists() else []

    def test_with_no_commit_asked_for_the_commit_that_main_names_is_written(self) -> None:
        done = self.run_script(self.registry_says(image_config(sha(2))))

        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        self.assertEqual(f"commit={sha(2)}\n", self.written())
        self.assertEqual([f"buildx imagetools inspect {IMAGE}:main --format {{{{json .Image}}}}"], self.docker())
        self.assertIn(f"{IMAGE}:main names it", done.stdout)

    def test_with_a_commit_asked_for_the_registry_is_not_read(self) -> None:
        done = self.run_script("exit 99", {"WANTED_COMMIT": sha(3)})

        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        self.assertEqual(f"commit={sha(3)}\n", self.written())
        self.assertEqual([], self.docker())

    def test_no_main_yet_or_a_main_without_a_revision_is_refused_and_nothing_is_written(self) -> None:
        for docker in (f"echo 'ERROR: {IMAGE}:main: not found' >&2; exit 1", self.registry_says(image_config(None))):
            with self.subTest(docker[:30]):
                done = self.run_script(docker)

                self.assertEqual(1, done.returncode)
                self.assertIn("::error title=No commit to release::", done.stdout)
                self.assertIn("names no commit", done.stdout)
                self.assertEqual("", self.written())

    def test_a_registry_that_cannot_be_read_fails_with_what_it_said_and_is_not_read_as_no_main(self) -> None:
        done = self.run_script("echo 'ERROR: unauthorized: authentication required' >&2; exit 1")

        self.assertEqual(1, done.returncode)
        self.assertIn("::error title=No commit to release::", done.stdout)
        self.assertIn("unauthorized: authentication required", done.stdout)
        self.assertNotIn("names no commit", done.stdout)
        self.assertEqual("", self.written())

    def test_a_main_that_names_a_commit_outside_main_is_refused_by_name(self) -> None:
        done = self.run_script(self.registry_says(image_config(sha(9))))

        self.assertEqual(1, done.returncode)
        self.assertIn(sha(9), done.stdout)
        self.assertEqual("", self.written())

    def test_a_commit_list_that_is_not_full_shas_is_refused(self) -> None:
        self.commits.write_text(f"{sha(1)}\nmain\n", encoding="utf-8")

        done = self.run_script("exit 99", {"WANTED_COMMIT": sha(1)})

        self.assertEqual(1, done.returncode)
        self.assertIn("'main', which is not a full commit SHA", done.stdout)
        self.assertEqual("", self.written())

    def test_an_input_that_is_missing_is_refused(self) -> None:
        for name in ("COMMITS_FILE", "IMAGE", "GITHUB_OUTPUT"):
            with self.subTest(name):
                done = self.run_script("exit 99", omit=(name,))

                self.assertEqual(1, done.returncode)
                self.assertIn(name, done.stdout)
                self.assertEqual("", self.written())


class ActionTest(unittest.TestCase):
    """The action's script, run for real with `gh` and `docker` faked."""

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.output = self.directory / "output"

    def find_step(self) -> dict:
        found = [step for step in read_repo_yaml(ACTION)["runs"]["steps"] if step.get("id") == "find"]
        assert len(found) == 1, f"expected one step with id find, found {len(found)}"
        return found[0]

    def run_find(
        self, commit: str = "", gh_fails: bool = False, branch: str = "main"
    ) -> tuple[subprocess.CompletedProcess, list[str], list[str]]:
        bin_dir = self.directory / "bin"
        bin_dir.mkdir(exist_ok=True)
        listed = "\n".join(COMMITS)
        answer = "echo 'HTTP 502' >&2; exit 1" if gh_fails else f'printf "%s\\n" "{listed}"'
        for command, body in (
            ("gh", f'case "$2" in\n  "repos/{REPOSITORY}/commits?sha={branch}&per_page=100") {answer} ;;\n  *) exit 99 ;;\nesac'),
            ("docker", "cat <<'EOF'\n" + json.dumps(image_config(sha(2))) + "\nEOF"),
        ):
            fake = bin_dir / command
            fake.write_text(f'#!/bin/sh\necho "$*" >> {self.directory / (command + ".calls")}\n{body}\n')
            fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        env = {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "RUNNER_TEMP": str(self.directory),
            "GITHUB_OUTPUT": str(self.output),
            "GH_TOKEN": "token-that-must-not-be-printed",
            "REPOSITORY": REPOSITORY,
            "WANTED_COMMIT": commit,
            "IMAGE": IMAGE,
            "BRANCH": branch,
            "ACTION_PATH": str(ACTION_DIR),
        }
        done = subprocess.run(
            ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", self.find_step()["run"]],
            env=env, capture_output=True, text=True, timeout=60, check=False,
        )
        calls = {
            command: (self.directory / f"{command}.calls").read_text().splitlines()
            if (self.directory / f"{command}.calls").exists() else []
            for command in ("gh", "docker")
        }
        return done, calls["gh"], calls["docker"]

    def test_the_action_takes_a_repository_a_commit_an_image_and_a_token_and_gives_back_the_commit(self) -> None:
        action = read_repo_yaml(ACTION)

        self.assertEqual({"repository", "commit", "image", "branch", "github-token"}, set(action["inputs"]))
        for name in ("repository", "image", "github-token"):
            with self.subTest(name):
                self.assertIs(True, action["inputs"][name]["required"])
        self.assertIs(False, action["inputs"]["commit"]["required"])
        self.assertEqual("", action["inputs"]["commit"]["default"])
        self.assertIs(False, action["inputs"]["branch"]["required"])
        self.assertEqual("main", action["inputs"]["branch"]["default"])
        self.assertEqual({"commit": "${{ steps.find.outputs.commit }}"}, {k: v["value"] for k, v in action["outputs"].items()})
        self.assertEqual("composite", action["runs"]["using"])

    def test_the_step_takes_its_inputs_from_the_environment_not_from_the_script_text(self) -> None:
        step = self.find_step()

        self.assertEqual("bash", step["shell"])
        self.assertEqual(
            {
                "GH_TOKEN": "${{ inputs.github-token }}",
                "REPOSITORY": "${{ inputs.repository }}",
                "WANTED_COMMIT": "${{ inputs.commit }}",
                "IMAGE": "${{ inputs.image }}",
                "BRANCH": "${{ inputs.branch }}",
                "ACTION_PATH": "${{ github.action_path }}",
            },
            step["env"],
        )
        self.assertNotIn("${{", step["run"])
        self.assertIn("set -euo pipefail", step["run"])

    def test_it_reads_the_last_100_commits_of_main_once_and_no_commit_status(self) -> None:
        done, gh, docker = self.run_find()

        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        self.assertEqual([f"api repos/{REPOSITORY}/commits?sha=main&per_page=100 --jq .[].sha"], gh)
        self.assertEqual(1, len(docker))
        self.assertEqual(f"commit={sha(2)}\n", self.output.read_text(encoding="utf-8"))
        self.assertNotIn("status", self.find_step()["run"])

    def test_the_commits_are_those_of_the_branch_given_master_as_well_as_main(self) -> None:
        done, gh, _ = self.run_find(branch="master")

        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        self.assertEqual([f"api repos/{REPOSITORY}/commits?sha=master&per_page=100 --jq .[].sha"], gh)
        self.assertEqual(f"commit={sha(2)}\n", self.output.read_text(encoding="utf-8"))

    def test_a_branch_that_is_not_a_plain_name_never_reaches_a_url(self) -> None:
        for branch in ("", "main&per_page=1", "../main", "-x", "ma in"):
            with self.subTest(branch):
                done, gh, docker = self.run_find(branch=branch)

                self.assertNotEqual(0, done.returncode)
                self.assertIn("::error title=No commit to release::", done.stdout)
                self.assertEqual([], gh)
                self.assertEqual([], docker)
                self.assertFalse(self.output.exists())

    def test_a_failed_listing_fails_the_step_and_writes_nothing(self) -> None:
        done, _, docker = self.run_find(gh_fails=True)

        self.assertNotEqual(0, done.returncode)
        self.assertFalse(self.output.exists())
        self.assertEqual([], docker)

    def test_the_token_is_not_printed(self) -> None:
        done, _, _ = self.run_find(commit=sha(9))

        self.assertNotIn("token-that-must-not-be-printed", done.stdout + done.stderr)


if __name__ == "__main__":
    unittest.main()
