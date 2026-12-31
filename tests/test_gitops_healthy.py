"""Tests for gitops-healthy: a version goes to prod only if it was seen healthy in staging.

The action reads the history of the tenant's GitOps repository and the commit statuses that
staging's Argo CD gives (platform-gitops ADR-018). What is pinned here, by running the command line
on a real repository with GitHub's answers faked, is:
- a digest that staging named, at a commit with the status `staging/healthy/<service>`, passes,
  whether the status is on the commit that wrote it, on the merge that brought it, or on one a
  little later, and even if staging has another version since;
- it is refused, with the reason, when staging never had it, had it without that status, has the
  status for another service, for another version, or with another state than success;
- a digest that prod already had passes without asking GitHub: going back never waits;
- what GitHub said is in the error, so an outage or a missing permission is not read as "not
  healthy"; a checkout without history, or an input of the wrong form, is refused.

Run from the repo root:  python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from yaml_helpers import REPO_ROOT, read_repo_yaml

ACTION = ".github/actions/gitops-healthy/action.yml"
_spec = importlib.util.spec_from_file_location("healthy", REPO_ROOT / ".github/actions/gitops-healthy/healthy.py")
healthy = importlib.util.module_from_spec(_spec)
sys.modules["healthy"] = healthy
_spec.loader.exec_module(healthy)

NEW, OLD, OTHER = ("sha256:" + letter * 64 for letter in "abc")
CONTEXT = "staging/healthy/order-service"


class HealthyTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.repository = Path(directory.name) / "gitops"
        self.repository.mkdir()
        self.statuses: dict[str, list[dict]] = {}
        self.asked: list[str] = []
        self.refusal = ""
        self.git("init", "--quiet", "--initial-branch=main")
        self.write("prod", OLD)

    def git(self, *args: str) -> str:
        identity = ("-c", "user.name=test", "-c", "user.email=test@example.invalid")
        return subprocess.run(["git", "-C", str(self.repository), *identity, *args], capture_output=True, text=True, check=True).stdout.strip()

    def write(self, environment: str, digest: str, service: str = "order-service") -> str:
        file = self.repository / f"apps/{service}/envs/{environment}/version.yml"
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(f"image: ghcr.io/cgf-studio/{service}:v1.0.0@{digest}\n")
        self.git("add", "-A")
        self.git("commit", "--quiet", "--message", f"{service} {environment}")
        return self.git("rev-parse", "HEAD")

    def healthy_at(self, commit: str, context: str = CONTEXT, state: str = "success") -> None:
        self.statuses.setdefault(commit, []).append({"context": context, "state": state})

    def run_command(self, command: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        if command[0] != "gh":
            return subprocess.run(command, **kwargs)
        self.asked.append(command[-1])
        if self.refusal:
            return subprocess.CompletedProcess(command, 1, "", self.refusal)
        commit = command[-1].split("/commits/")[1].split("/")[0]
        return subprocess.CompletedProcess(command, 0, json.dumps([self.statuses.get(commit, []), []]), "")

    def promote(self, **changes: str) -> tuple[int, str]:
        env = {
            "GITOPS_DIR": str(self.repository), "GITOPS_REPOSITORY": "cgf-studio/dineroo-gitops", "IMAGE_NAME": "order-service",
            "ENVIRONMENT": "prod", "HEALTHY_IN": "staging", "TAG": "v4.6.0", "DIGEST": NEW, "GH_TOKEN": "not-printed", **changes,
        }
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = healthy.main(env, self.run_command)
        self.assertNotIn("not-printed", out.getvalue())
        return code, out.getvalue()

    def assert_refused(self, title: str, **changes: str) -> None:
        code, out = self.promote(**changes)
        self.assertEqual(1, code, out)
        self.assertIn(f"::error title={title}::", out)

    def test_a_version_seen_healthy_in_staging_passes(self) -> None:
        self.healthy_at(self.write("staging", NEW))

        code, out = self.promote()

        self.assertEqual(0, code, out)
        self.assertIn("was healthy in staging", out)

    def test_a_version_that_staging_has_no_more_passes(self) -> None:
        self.healthy_at(self.write("staging", NEW))
        self.write("staging", OTHER)

        self.assertEqual(0, self.promote()[0])

    def test_the_status_may_be_on_a_later_commit_while_staging_still_had_the_version(self) -> None:
        self.write("staging", NEW)
        self.healthy_at(self.write("staging", OTHER, service="user-service"))

        self.assertEqual(0, self.promote()[0])

    def test_the_status_may_be_on_the_merge_that_brought_the_version(self) -> None:
        self.git("switch", "--quiet", "--create", "change")
        self.write("staging", NEW)
        self.git("switch", "--quiet", "main")
        self.git("merge", "--quiet", "--no-ff", "--message", "merge", "change")
        self.healthy_at(self.git("rev-parse", "HEAD"))

        self.assertEqual(0, self.promote()[0])

    def test_a_version_that_staging_never_had_is_refused(self) -> None:
        self.assert_refused("Never in staging")
        self.healthy_at(self.write("staging", OTHER))
        self.assert_refused("Never in staging")

        self.assertEqual([], self.asked)

    def test_a_version_never_reported_healthy_is_refused(self) -> None:
        commit = self.write("staging", NEW)
        self.assert_refused("Not healthy in staging")
        self.healthy_at(commit, context="staging/healthy/user-service")
        self.healthy_at(commit, context="prod/healthy/order-service")
        self.healthy_at(commit, state="failure")
        self.assert_refused("Not healthy in staging")

    def test_the_health_of_another_version_proves_nothing(self) -> None:
        self.write("staging", NEW)
        self.healthy_at(self.write("staging", OTHER))

        self.assert_refused("Not healthy in staging")

    def test_going_back_to_a_version_that_prod_had_never_waits(self) -> None:
        self.write("prod", OTHER)

        code, out = self.promote(DIGEST=OLD)

        self.assertEqual(0, code, out)
        self.assertEqual([], self.asked)

    def test_what_github_said_is_in_the_error(self) -> None:
        self.write("staging", NEW)
        self.refusal = "HTTP 403: Resource not accessible by integration"

        code, out = self.promote()

        self.assertEqual(1, code)
        self.assertIn("::error title=Statuses unreadable::", out)
        self.assertIn("HTTP 403", out)
        self.assertIn("Commit statuses: read", out)

    def test_a_checkout_without_its_history_is_refused(self) -> None:
        self.write("staging", NEW)
        shallow = self.repository.parent / "shallow"
        subprocess.run(["git", "clone", "--quiet", "--depth=1", f"file://{self.repository}", str(shallow)], check=True)

        self.assert_refused("Incomplete history", GITOPS_DIR=str(shallow))

    def test_an_input_that_is_missing_or_of_the_wrong_form_is_refused(self) -> None:
        for change in (
            {"HEALTHY_IN": ""}, {"HEALTHY_IN": "prod"}, {"HEALTHY_IN": "../prod"}, {"IMAGE_NAME": "../x"}, {"DIGEST": "sha256:1"},
            {"GITOPS_REPOSITORY": "a/.."}, {"TAG": "main-1234567"}, {"GH_TOKEN": ""},
        ):
            with self.subTest(change):
                self.assert_refused("Bad input", **change)


class HeldTest(unittest.TestCase):
    def test_only_the_first_commits_of_each_period_are_looked_at(self) -> None:
        commits = [str(n) for n in range(100)]

        found = healthy.held(commits, {"10": True, "50": False, "60": True, "62": False})

        self.assertEqual([str(n) for n in [*range(10, 10 + healthy.COMMITS), 60, 61]], found)


class ActionTest(unittest.TestCase):
    def test_every_input_is_required_and_reaches_the_script_through_env(self) -> None:
        action = read_repo_yaml(ACTION)
        step = action["runs"]["steps"][0]

        self.assertTrue(all(spec["required"] is True for spec in action["inputs"].values()))
        self.assertNotIn("${{", step["run"])
        for name in action["inputs"]:
            with self.subTest(name):
                self.assertIn(f"${{{{ inputs.{name} }}}}", step["env"].values())


if __name__ == "__main__":
    unittest.main()
