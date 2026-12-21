"""Tests for the release script: it keeps every internal ref at one version.

The reusable workflows reference this repo's own composite actions and, since a workflow
may call another, its own reusable workflows, by tag, and GitHub allows no expression in
`uses:`. A release must therefore rewrite every such ref, and `--check` must see every
one: a ref the script does not match is left at the previous release, and the new
workflow silently loads older code. What is pinned here is:
- `--check` accepts refs all at the version, and rejects one stale ref, naming it, when
  it is a workflow ref as when it is an action ref;
- a release rewrites both kinds, commits the rewrite and tags the version;
- the ref check in ci.yml sees a workflow ref that differs from the others.
The tests run the real script, on a copy of the real workflows in a temporary directory
(the script works from its parent's parent); a release test gets a throwaway git repo.
The repo's own git state is never touched.

Run from the repo root:  python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from yaml_helpers import REPO_ROOT, read

VERSION = "v9.9.9"
STALE_VERSION = "v9.9.8"

# Wider than what the script matches, on purpose: any ref into this repo's `.github`.
# The script has to cover everything this finds.
ANY_INTERNAL_REF = re.compile(r"(cgf-platform/shared-workflows/\.github/\S+)@v\d+\.\d+\.\d+")
WORKFLOW_REF = re.compile(
    r"cgf-platform/shared-workflows/\.github/workflows/[a-z-]+\.yml@v\d+\.\d+\.\d+"
)
ACTION_REF = re.compile(
    r"cgf-platform/shared-workflows/\.github/actions/[a-z-]+@v\d+\.\d+\.\d+"
)

RELEASE_COMMIT_AUTHOR = {
    "GIT_AUTHOR_NAME": "Release Test",
    "GIT_AUTHOR_EMAIL": "release-test@example.invalid",
    "GIT_COMMITTER_NAME": "Release Test",
    "GIT_COMMITTER_EMAIL": "release-test@example.invalid",
}


def write_release_tree(root: Path, version: str) -> None:
    """The release script and a copy of the workflows, every internal ref at `version`."""
    (root / "scripts").mkdir()
    shutil.copy(REPO_ROOT / "scripts/release.sh", root / "scripts")
    workflows = root / ".github/workflows"
    workflows.mkdir(parents=True)
    for source in sorted((REPO_ROOT / ".github/workflows").glob("*.yml")):
        text = source.read_text(encoding="utf-8")
        (workflows / source.name).write_text(
            ANY_INTERNAL_REF.sub(rf"\1@{version}", text), encoding="utf-8"
        )


def workflow_files(root: Path) -> list[Path]:
    return sorted((root / ".github/workflows").glob("*.yml"))


def make_first_match_stale(root: Path, ref: re.Pattern[str]) -> tuple[str, str]:
    """Move the first ref that `ref` matches to the stale version; return its file and text."""
    for path in workflow_files(root):
        text = path.read_text(encoding="utf-8")
        match = ref.search(text)
        if match:
            stale = match[0].rsplit("@", 1)[0] + f"@{STALE_VERSION}"
            path.write_text(text.replace(match[0], stale, 1), encoding="utf-8")
            return path.name, stale
    raise AssertionError(f"no workflow holds a ref matching {ref.pattern}")


def internal_ref_versions(root: Path) -> set[str]:
    return {
        match[0].rsplit("@", 1)[1]
        for path in workflow_files(root)
        for match in ANY_INTERNAL_REF.finditer(path.read_text(encoding="utf-8"))
    }


def run_release(root: Path, *arguments: str, env: dict[str, str] | None = None):
    return subprocess.run(
        [str(root / "scripts/release.sh"), *arguments],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        env=env,
    )


def git(root: Path, env: dict[str, str], *arguments: str) -> str:
    return subprocess.run(
        ["git", *arguments],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
        env=env,
    ).stdout.strip()


class ReleaseRefsTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def test_the_workflows_hold_both_kinds_of_internal_ref(self) -> None:
        # Without both, the tests below would pass while checking nothing.
        write_release_tree(self.root, VERSION)
        text = "\n".join(p.read_text(encoding="utf-8") for p in workflow_files(self.root))

        self.assertRegex(text, ACTION_REF)
        self.assertRegex(text, WORKFLOW_REF)

    def test_check_accepts_every_ref_at_the_version(self) -> None:
        write_release_tree(self.root, VERSION)

        result = run_release(self.root, VERSION, "--check")

        self.assertEqual(0, result.returncode, result.stderr)

    def test_check_rejects_a_stale_workflow_ref_and_names_it(self) -> None:
        write_release_tree(self.root, VERSION)
        file_name, stale = make_first_match_stale(self.root, WORKFLOW_REF)

        result = run_release(self.root, VERSION, "--check")

        self.assertNotEqual(0, result.returncode)
        self.assertIn(file_name, result.stderr)
        self.assertIn(stale, result.stderr)

    def test_check_rejects_a_stale_action_ref_and_names_it(self) -> None:
        write_release_tree(self.root, VERSION)
        file_name, stale = make_first_match_stale(self.root, ACTION_REF)

        result = run_release(self.root, VERSION, "--check")

        self.assertNotEqual(0, result.returncode)
        self.assertIn(file_name, result.stderr)
        self.assertIn(stale, result.stderr)

    def test_check_reports_only_the_stale_ref(self) -> None:
        write_release_tree(self.root, VERSION)
        make_first_match_stale(self.root, WORKFLOW_REF)

        result = run_release(self.root, VERSION, "--check")

        reported = [line for line in result.stderr.splitlines() if ANY_INTERNAL_REF.search(line)]
        self.assertEqual(1, len(reported), result.stderr)

    def test_release_script_rewrites_workflow_refs(self) -> None:
        env = {
            **os.environ,
            **RELEASE_COMMIT_AUTHOR,
            # Nothing of the developer's git configuration (signing, hooks) reaches the run.
            "HOME": str(self.root),
            "XDG_CONFIG_HOME": str(self.root / ".config"),
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        write_release_tree(self.root, STALE_VERSION)
        git(self.root, env, "init", "--quiet")
        git(self.root, env, "add", "--all")
        git(self.root, env, "commit", "--quiet", "--message", "fixture")

        result = run_release(self.root, VERSION, env=env)

        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual({VERSION}, internal_ref_versions(self.root))
        self.assertEqual(VERSION, git(self.root, env, "tag", "--list", VERSION))
        self.assertEqual("", git(self.root, env, "status", "--porcelain"))


class CiRefCheckTest(unittest.TestCase):
    """The `release-refs` job of ci.yml reads the refs by itself, then calls the script."""

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        write_release_tree(self.root, VERSION)

    def run_ci_ref_check(self) -> subprocess.CompletedProcess[str]:
        steps = read("ci.yml")["jobs"]["release-refs"]["steps"]
        scripts = [s["run"] for s in steps if "--check" in s.get("run", "")]
        self.assertEqual(1, len(scripts), "expected one step that runs the ref check")
        return subprocess.run(
            ["bash", "-c", scripts[0]],
            cwd=self.root,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    def test_ci_accepts_every_ref_at_one_version(self) -> None:
        result = self.run_ci_ref_check()

        self.assertEqual(0, result.returncode, result.stdout + result.stderr)

    def test_ci_rejects_a_workflow_ref_at_another_version(self) -> None:
        make_first_match_stale(self.root, WORKFLOW_REF)

        result = self.run_ci_ref_check()

        self.assertNotEqual(0, result.returncode)
        self.assertIn("Mixed internal refs", result.stdout)

    def test_ci_rejects_an_action_ref_at_another_version(self) -> None:
        make_first_match_stale(self.root, ACTION_REF)

        result = self.run_ci_ref_check()

        self.assertNotEqual(0, result.returncode)
        self.assertIn("Mixed internal refs", result.stdout)


if __name__ == "__main__":
    unittest.main()
