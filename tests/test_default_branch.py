"""Tests for default-branch: the golden paths publish and release from the repository's default branch.

A product's default branch is `main` or `master`, whatever its owner chose. `service-publish`,
`docker-publish` and `image-release` run from that branch only: the keyless signature names the
branch of the push, `image-release` verifies that name, and a run from any other ref would put
unmerged code in a published or a released image. This action reads the default branch from the
REST API, refuses a run that is not on it, and gives back its name. What is pinned here, by
running the action's script with `gh` faked:
- a run on the default branch goes on, whether it is `main` or `master`, and the name is the output;
- a run on any other ref is refused: another branch, a name that only starts like the default
  one, a pull request, a tag, nothing;
- the default branch is read, never assumed: what GitHub said is in the error when it cannot be
  read, and an answer that is not a plain branch name is refused before it is used;
- the only call is one read of the repository, and the token is not printed.

Run from the repo root:  python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

from yaml_helpers import read_repo_yaml

ACTION = ".github/actions/default-branch/action.yml"
REPOSITORY = "cgf-studio/order-service"


class ActionTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.output = self.directory / "output"
        self.calls = self.directory / "gh.calls"

    def step(self) -> dict:
        found = [s for s in read_repo_yaml(ACTION)["runs"]["steps"] if s.get("id") == "branch"]
        assert len(found) == 1, f"expected one step with id branch, found {len(found)}"
        return found[0]

    def run_step(self, ref: str, gh: str) -> subprocess.CompletedProcess:
        bin_dir = self.directory / "bin"
        bin_dir.mkdir(exist_ok=True)
        fake = bin_dir / "gh"
        fake.write_text(f'#!/bin/sh\necho "$*" >> {self.calls}\n{gh}\n')
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        env = {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "GITHUB_OUTPUT": str(self.output),
            "GITHUB_REPOSITORY": REPOSITORY,
            "GITHUB_REF": ref,
            "GH_TOKEN": "token-that-must-not-be-printed",
        }
        return subprocess.run(
            ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", self.step()["run"]],
            env=env, capture_output=True, text=True, timeout=60, check=False,
        )

    def written(self) -> str:
        return self.output.read_text(encoding="utf-8") if self.output.exists() else ""

    def test_a_run_on_the_default_branch_goes_on_and_gives_its_name_whatever_it_is(self) -> None:
        for branch in ("main", "master"):
            with self.subTest(branch):
                self.output.unlink(missing_ok=True)

                done = self.run_step(f"refs/heads/{branch}", f"echo {branch}")

                self.assertEqual(0, done.returncode, done.stdout + done.stderr)
                self.assertEqual(f"name={branch}\n", self.written())

    def test_a_run_on_any_other_ref_is_refused_and_writes_nothing(self) -> None:
        for ref in (
            "refs/heads/main", "refs/heads/master-2", "refs/heads/feature", "refs/pull/1/merge",
            "refs/tags/v1.0.0", "refs/heads/MASTER", "master", "",
        ):
            with self.subTest(ref):
                done = self.run_step(ref, "echo master")

                self.assertNotEqual(0, done.returncode)
                self.assertIn("::error title=Not the default branch::", done.stdout)
                self.assertIn("master", done.stdout)
                self.assertEqual("", self.written())

    def test_a_default_branch_that_cannot_be_read_is_refused_with_what_github_said(self) -> None:
        done = self.run_step("refs/heads/main", "echo 'HTTP 502: Bad Gateway' >&2; exit 1")

        self.assertNotEqual(0, done.returncode)
        self.assertIn("::error title=No default branch::", done.stdout)
        self.assertIn("HTTP 502: Bad Gateway", done.stdout)
        self.assertEqual("", self.written())

    def test_an_answer_that_is_not_a_plain_branch_name_is_refused_before_it_is_used(self) -> None:
        for answer in ("", "-x", "../main", "a/../b", ".hidden", "ma in", "null"):
            with self.subTest(answer):
                done = self.run_step(f"refs/heads/{answer}", f"printf '%s\\n' '{answer}'")

                self.assertNotEqual(0, done.returncode)
                self.assertEqual("", self.written())

    def test_the_only_call_is_one_read_of_the_repository_and_the_token_is_not_printed(self) -> None:
        done = self.run_step("refs/heads/master", "echo master")

        self.assertEqual([f"api repos/{REPOSITORY} --jq .default_branch"], self.calls.read_text().splitlines())
        self.assertNotIn("token-that-must-not-be-printed", done.stdout + done.stderr)

    def test_the_action_takes_a_token_and_gives_the_name_from_the_environment_only(self) -> None:
        action = read_repo_yaml(ACTION)

        self.assertEqual({"github-token"}, set(action["inputs"]))
        self.assertIs(True, action["inputs"]["github-token"]["required"])
        self.assertEqual({"name": "${{ steps.branch.outputs.name }}"}, {k: v["value"] for k, v in action["outputs"].items()})
        self.assertEqual({"GH_TOKEN": "${{ inputs.github-token }}"}, self.step()["env"])
        self.assertNotIn("${{", self.step()["run"])


if __name__ == "__main__":
    unittest.main()
