"""Tests for the release script: it keeps every internal ref at one version.

The reusable workflows reference this repo's own composite actions and, since a workflow
may call another, its own reusable workflows, by tag, and GitHub allows no expression in
`uses:`. A release must therefore rewrite every such ref, and `--check` must see every
one: a ref the script does not match is left at the previous release, and the new
workflow silently loads older code. What is pinned here is:
- `--check` accepts refs all at the version, and rejects one stale ref, naming it, when
  it is a workflow ref as when it is an action ref;
- a release rewrites both kinds, commits the rewrite and tags the version;
- the ref check in ci.yml sees a workflow ref that differs from the others;
- the default `major` of the verify-signature action is the major of the version: a release
  rewrites it, `--check` refuses a tree where it differs, and the repository's own tree holds
  it. v6.0.0 shipped with the default still at 5, so image-release refused every image that
  the v6 publish workflows had signed.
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
from unittest import mock

from yaml_helpers import REPO_ROOT, read

VERSION = "v9.9.9"
STALE_VERSION = "v9.9.8"
STALE_MAJOR = "8"
VERIFY_SIGNATURE = ".github/actions/verify-signature/action.yml"
# The `default:` of the `major` input, whatever lines sit between them.
DEFAULT_MAJOR = re.compile(r'(?m)^  major:\n(?:    .*\n)*?    default: "(?P<major>[0-9]+)"$')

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


def major_of(version: str) -> str:
    return version[1:].split(".")[0]


def default_major(root: Path) -> str:
    match = DEFAULT_MAJOR.search((root / VERIFY_SIGNATURE).read_text(encoding="utf-8"))
    if match is None:
        raise AssertionError(f"{VERIFY_SIGNATURE} declares no default major")
    return match["major"]


def write_release_tree(root: Path, version: str, major: str | None = None) -> None:
    """The release script, a copy of the workflows with every internal ref at `version`, and
    the verify-signature action with its default major at `major` (the version's by default)."""
    (root / "scripts").mkdir()
    shutil.copy(REPO_ROOT / "scripts/release.sh", root / "scripts")
    workflows = root / ".github/workflows"
    workflows.mkdir(parents=True)
    for source in sorted((REPO_ROOT / ".github/workflows").glob("*.yml")):
        text = source.read_text(encoding="utf-8")
        (workflows / source.name).write_text(
            ANY_INTERNAL_REF.sub(rf"\1@{version}", text), encoding="utf-8"
        )
    action = root / VERIFY_SIGNATURE
    action.parent.mkdir(parents=True)
    source = (REPO_ROOT / VERIFY_SIGNATURE).read_text(encoding="utf-8")
    rewritten, count = DEFAULT_MAJOR.subn(
        lambda m: m[0][: m.start("major") - m.start()] + (major or major_of(version)) + '"', source
    )
    assert count == 1, f"{VERIFY_SIGNATURE} declares no default major"
    action.write_text(rewritten, encoding="utf-8")


def release_environment(root: Path) -> dict[str, str]:
    """The environment of the git and release commands of a test, for the repository at `root`.

    The caller's own `GIT_*` variables are dropped, whichever they are: a suite run from a git
    hook or under `git rebase --exec` inherits GIT_DIR, GIT_WORK_TREE and GIT_INDEX_FILE, and
    git would then commit and tag in the real repository instead of the throwaway one.
    """
    return {
        **{name: value for name, value in os.environ.items() if not name.startswith("GIT_")},
        **RELEASE_COMMIT_AUTHOR,
        # Nothing of the developer's git configuration (signing, hooks) reaches the run.
        "HOME": str(root),
        "XDG_CONFIG_HOME": str(root / ".config"),
        "GIT_CONFIG_NOSYSTEM": "1",
    }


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

    def release_in_a_fresh_repository(self) -> tuple[subprocess.CompletedProcess, dict[str, str]]:
        """Cut VERSION in a throwaway git repository holding the stale tree; return the run and its env."""
        env = release_environment(self.root)
        write_release_tree(self.root, STALE_VERSION)
        git(self.root, env, "init", "--quiet")
        git(self.root, env, "add", "--all")
        git(self.root, env, "commit", "--quiet", "--message", "fixture")
        return run_release(self.root, VERSION, env=env), env

    def test_check_rejects_a_default_major_that_is_not_the_versions_and_says_so(self) -> None:
        write_release_tree(self.root, VERSION, major=STALE_MAJOR)

        result = run_release(self.root, VERSION, "--check")

        self.assertNotEqual(0, result.returncode)
        self.assertIn(VERIFY_SIGNATURE, result.stderr)
        self.assertIn(f"major {STALE_MAJOR}", result.stderr)
        self.assertIn(major_of(VERSION), result.stderr)

    def test_a_release_rewrites_the_default_major_to_the_versions(self) -> None:
        env = release_environment(self.root)
        write_release_tree(self.root, STALE_VERSION, major=STALE_MAJOR)
        git(self.root, env, "init", "--quiet")
        git(self.root, env, "add", "--all")
        git(self.root, env, "commit", "--quiet", "--message", "fixture")

        result = run_release(self.root, VERSION, env=env)

        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(major_of(VERSION), default_major(self.root))
        self.assertEqual("", git(self.root, env, "status", "--porcelain"))

    def test_the_repositorys_default_major_is_the_major_of_its_internal_refs(self) -> None:
        (version,) = internal_ref_versions(REPO_ROOT)

        self.assertEqual(major_of(version), default_major(REPO_ROOT))

    def test_release_script_rewrites_workflow_refs(self) -> None:
        result, env = self.release_in_a_fresh_repository()

        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual({VERSION}, internal_ref_versions(self.root))
        self.assertEqual(VERSION, git(self.root, env, "tag", "--list", VERSION))
        self.assertEqual("", git(self.root, env, "status", "--porcelain"))

    def test_the_child_environment_holds_no_git_variable_of_the_caller(self) -> None:
        # A suite run from a git hook or `git rebase --exec` inherits GIT_DIR, GIT_WORK_TREE and
        # GIT_INDEX_FILE, which point every git command at the real repository.
        inherited = {
            "GIT_DIR": "/somewhere/.git",
            "GIT_WORK_TREE": "/somewhere",
            "GIT_INDEX_FILE": "/somewhere/.git/index",
            "GIT_OBJECT_DIRECTORY": "/somewhere/.git/objects",
            "GIT_AUTHOR_NAME": "Someone Else",
            "GIT_COMMITTER_DATE": "2000-01-01T00:00:00Z",
            "GIT_SSH_COMMAND": "ssh -v",
            "GIT_ANYTHING_FUTURE": "1",
        }
        with mock.patch.dict(os.environ, inherited):
            env = release_environment(self.root)

        self.assertEqual(
            {"GIT_CONFIG_NOSYSTEM", *RELEASE_COMMIT_AUTHOR},
            {name for name in env if name.startswith("GIT_")},
        )
        self.assertEqual(RELEASE_COMMIT_AUTHOR["GIT_AUTHOR_NAME"], env["GIT_AUTHOR_NAME"])

    def test_a_release_never_touches_the_repository_that_the_caller_points_git_at(self) -> None:
        decoy = self.root / "decoy"
        decoy.mkdir()
        clean = release_environment(self.root)
        git(decoy, clean, "init", "--quiet")
        git(decoy, clean, "commit", "--quiet", "--allow-empty", "--message", "the real repository")
        before = git(decoy, clean, "rev-parse", "HEAD")
        pointing = {
            "GIT_DIR": str(decoy / ".git"),
            "GIT_WORK_TREE": str(decoy),
            "GIT_INDEX_FILE": str(decoy / ".git/index"),
        }

        with mock.patch.dict(os.environ, pointing):
            self.root = self.root / "release"
            self.root.mkdir()
            result, env = self.release_in_a_fresh_repository()

        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(VERSION, git(self.root, env, "tag", "--list", VERSION))
        self.assertEqual(before, git(decoy, clean, "rev-parse", "HEAD"))
        self.assertEqual("", git(decoy, clean, "tag", "--list"))
        self.assertEqual("", git(decoy, clean, "status", "--porcelain"))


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
