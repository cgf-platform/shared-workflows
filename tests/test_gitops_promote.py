"""Tests for gitops-promote: a Promote writes one version, in one environment, and pushes it.

`image-promote` checks that a version is released and reads its digest, then calls this action
in a checkout of the tenant's GitOps repository, made with the token of the tenant's Promote App.
The action writes `apps/<service>/envs/<environment>/version.yml` and nothing else (platform-gitops
ADR-018), commits it and pushes it to the branch of the checkout. What is pinned here:
- `pin` (pure) rewrites the one line that names the image to `<image>:<tag>@<digest>` and keeps
  every other byte; a file where no line, or more than one, names the image is refused, and a
  line that names another image, or one whose name only starts like it, is not that line;
- the command line, run for real against a bare repository in a temp directory, cloned shallow as
  `actions/checkout` does: a new version is one commit `deploy(<env>): <service> vX.Y.Z` by the
  given author, which changes that one file, names who promoted it and the run, and is pushed;
  the version already there writes nothing and pushes nothing; an environment the service has no
  folder for is refused, and nothing is written;
- the race, since every service of the tenant pushes to the same branch: when another commit was
  pushed first, this one is rebased on it and pushed again, and the other is kept; a rebase that
  conflicts stops with nothing pushed; a version that another Promote already wrote ends with
  nothing to write; a push refused for any other reason is not retried; after 5 refusals it stops;
  the waits between attempts grow, with jitter, and are capped;
- every input is checked before anything is read or written.

Run from the repo root:  python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from yaml_helpers import REPO_ROOT, read_repo_yaml

ACTION_DIR = REPO_ROOT / ".github/actions/gitops-promote"
SCRIPT_PATH = ACTION_DIR / "promote.py"
ACTION = ".github/actions/gitops-promote/action.yml"
_spec = importlib.util.spec_from_file_location("promote", SCRIPT_PATH)
promote = importlib.util.module_from_spec(_spec)
sys.modules["promote"] = promote
_spec.loader.exec_module(promote)

IMAGE = "ghcr.io/cgf-studio/order-service"
TAG = "v4.6.0"
DIGEST = "sha256:" + "a" * 64
OLD_DIGEST = "sha256:" + "9" * 64
VERSION_FILE = "apps/order-service/envs/prod/version.yml"
OTHER_FILE = "apps/user-service/envs/prod/version.yml"
BOT = "cgf-studio-promote[bot]"
BOT_EMAIL = "123456+cgf-studio-promote[bot]@users.noreply.github.com"
AUTHOR = f"{BOT} <{BOT_EMAIL}>"
SOURCE = "cgf-studio/order-service@" + "c" * 40
RUN_URL = "https://github.com/cgf-studio/order-service/actions/runs/42"


def version_yml(service: str, reference: str) -> str:
    """The shape of a version.yml in dineroo-gitops: a patch of the service's Deployment."""
    return (
        f"# The version of {service} in prod. Promote writes this file, and nothing else does (ADR-018).\n"
        "apiVersion: apps/v1\n"
        "kind: Deployment\n"
        "metadata:\n"
        f"  name: {service}\n"
        "spec:\n"
        "  template:\n"
        "    spec:\n"
        "      containers:\n"
        f"        - name: {service}\n"
        f"          image: {reference}\n"
    )


OLD = version_yml("order-service", f"{IMAGE}:v4.5.0@{OLD_DIGEST}")
NEW = version_yml("order-service", f"{IMAGE}:{TAG}@{DIGEST}")


class PinTest(unittest.TestCase):
    def test_the_line_that_names_the_image_takes_the_tag_and_the_digest(self) -> None:
        for reference in (f"{IMAGE}:v4.5.0@{OLD_DIGEST}", f"{IMAGE}:v2.0.0", IMAGE, f"{IMAGE}@{OLD_DIGEST}"):
            with self.subTest(reference):
                pinned = promote.pin(version_yml("order-service", reference), IMAGE, TAG, DIGEST)

                self.assertEqual(NEW, pinned)

    def test_every_other_byte_is_kept(self) -> None:
        text = OLD.replace("kind: Deployment\n", "kind: Deployment  \n# a note\n\n") + "# end, no newline"

        pinned = promote.pin(text, IMAGE, TAG, DIGEST)

        self.assertEqual(text.replace(f"{IMAGE}:v4.5.0@{OLD_DIGEST}", f"{IMAGE}:{TAG}@{DIGEST}"), pinned)

    def test_a_quoted_reference_stays_quoted(self) -> None:
        for quote in ('"', "'"):
            with self.subTest(quote):
                text = version_yml("order-service", f"{quote}{IMAGE}:v4.5.0{quote}")

                pinned = promote.pin(text, IMAGE, TAG, DIGEST)

                self.assertIn(f"image: {quote}{IMAGE}:{TAG}@{DIGEST}{quote}\n", pinned)

    def test_a_file_where_no_line_names_the_image_is_refused(self) -> None:
        for text in ("", version_yml("user-service", "ghcr.io/cgf-studio/user-service:v3.1.0")):
            with self.subTest(text[:40]):
                with self.assertRaisesRegex(promote.PromoteError, "no line names"):
                    promote.pin(text, IMAGE, TAG, DIGEST)

    def test_a_file_where_several_lines_name_the_image_is_refused(self) -> None:
        text = OLD + f"        - name: copy\n          image: {IMAGE}:v4.5.0\n"

        with self.assertRaisesRegex(promote.PromoteError, "2 lines name"):
            promote.pin(text, IMAGE, TAG, DIGEST)

    def test_another_image_or_one_whose_name_only_starts_like_it_is_not_the_line(self) -> None:
        for other in (f"{IMAGE}-worker:v1.0.0", "docker.io/cgf-studio/order-service:v1.0.0", "order-service:v1.0.0"):
            with self.subTest(other):
                text = OLD + f"        - name: sidecar\n          image: {other}\n"

                pinned = promote.pin(text, IMAGE, TAG, DIGEST)

                self.assertIn(f"image: {other}\n", pinned)
                self.assertIn(f"image: {IMAGE}:{TAG}@{DIGEST}\n", pinned)

    def test_a_registry_port_is_not_read_as_a_tag(self) -> None:
        self.assertEqual("registry.local:5000/team/app", promote.repository_of("registry.local:5000/team/app:1.0"))
        self.assertEqual("registry.local:5000/team/app", promote.repository_of("registry.local:5000/team/app"))
        self.assertEqual(IMAGE, promote.repository_of(f"{IMAGE}:v1.0.0@{DIGEST}"))


class BackoffTest(unittest.TestCase):
    def test_the_waits_grow_with_jitter_and_are_capped(self) -> None:
        with mock.patch.object(promote.random, "uniform", side_effect=lambda low, high: high):
            longest = [promote.backoff(attempt) for attempt in range(1, 8)]
        with mock.patch.object(promote.random, "uniform", side_effect=lambda low, high: low):
            shortest = [promote.backoff(attempt) for attempt in range(1, 8)]

        self.assertEqual([3, 5, 9, 17, 17, 17, 17], longest)
        self.assertEqual([1] * 7, shortest)


def git(*args: str, cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, timeout=60, check=check
    )


class CommandTest(unittest.TestCase):
    """`main`, run for real against a bare repository: the checkout is a shallow clone of it."""

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.tmp = Path(directory.name)
        # No global or system configuration (signing, hooks, identity) reaches these repositories,
        # and git may not guess an identity from the machine: on a runner it cannot, so every
        # command that writes a commit (the commit, and the rebase) must be given the author's.
        patcher = mock.patch.dict(
            os.environ,
            {
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "user.useConfigOnly",
                "GIT_CONFIG_VALUE_0": "true",
            },
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.origin = self.tmp / "origin.git"
        git("init", "--quiet", "--bare", "--initial-branch=main", str(self.origin))
        self.commit_from_elsewhere(
            {VERSION_FILE: OLD, OTHER_FILE: version_yml("user-service", "ghcr.io/cgf-studio/user-service:v3.1.0")},
            "seed",
        )
        self.work = self.tmp / "work"
        git("clone", "--quiet", "--depth=1", f"file://{self.origin}", str(self.work))
        self.output = self.tmp / "output"
        self.output.touch()
        self.waits: list[float] = []

    def commit_from_elsewhere(self, files: dict[str, str], subject: str) -> None:
        """Another Promote, or a person: a commit pushed to the origin from another clone."""
        other = self.tmp / f"other-{len(list(self.tmp.glob('other-*')))}"
        if self.origin_commits():
            git("clone", "--quiet", f"file://{self.origin}", str(other))
        else:
            git("init", "--quiet", "--initial-branch=main", str(other))
            git("remote", "add", "origin", f"file://{self.origin}", cwd=other)
        for path, text in files.items():
            (other / path).parent.mkdir(parents=True, exist_ok=True)
            (other / path).write_text(text, encoding="utf-8")
        git("add", "--all", cwd=other)
        git("-c", "user.name=someone", "-c", "user.email=someone@example.com", "commit", "--quiet", "-m", subject, cwd=other)
        git("push", "--quiet", "origin", "HEAD:main", cwd=other)

    def origin_commits(self) -> list[str]:
        done = git("--git-dir", str(self.origin), "log", "--format=%s", "main", check=False)
        return done.stdout.splitlines() if done.returncode == 0 else []

    def origin_file(self, path: str = VERSION_FILE) -> str:
        return git("--git-dir", str(self.origin), "show", f"main:{path}").stdout

    def environ(self, **overrides: str) -> dict[str, str]:
        return {
            "GITOPS_DIR": str(self.work),
            "IMAGE_NAME": "order-service",
            "ENVIRONMENT": "prod",
            "IMAGE": IMAGE,
            "TAG": TAG,
            "DIGEST": DIGEST,
            "SOURCE": SOURCE,
            "AUTHOR": AUTHOR,
            "PROMOTED_BY": "fofanaabou",
            "RUN_URL": RUN_URL,
            "GITHUB_OUTPUT": str(self.output),
            "GITHUB_STEP_SUMMARY": str(self.tmp / "summary"),
            **overrides,
        }

    def run_main(self, run=subprocess.run, **overrides: str) -> tuple[int, str]:
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = promote.main(self.environ(**overrides), run=run, sleep=self.waits.append)
        return code, stdout.getvalue()

    def outputs(self) -> dict[str, str]:
        return dict(line.split("=", 1) for line in self.output.read_text(encoding="utf-8").splitlines())

    def test_a_new_version_is_one_commit_of_that_file_pushed_to_the_branch(self) -> None:
        code, out = self.run_main()

        self.assertEqual(0, code, out)
        self.assertEqual(["deploy(prod): order-service v4.6.0", "seed"], self.origin_commits())
        self.assertEqual(NEW, self.origin_file())
        changed = git("--git-dir", str(self.origin), "show", "--name-only", "--format=", "main").stdout.split()
        self.assertEqual([VERSION_FILE], changed)
        author = git("--git-dir", str(self.origin), "log", "-1", "--format=%an|%ae|%cn|%ce", "main").stdout.strip()
        self.assertEqual(f"{BOT}|{BOT_EMAIL}|{BOT}|{BOT_EMAIL}", author)
        body = git("--git-dir", str(self.origin), "log", "-1", "--format=%b", "main").stdout
        self.assertIn(f"{IMAGE}:{TAG}@{DIGEST}", body)
        self.assertIn(f"Released from {SOURCE}.", body)
        self.assertIn("Promoted-by: fofanaabou", body)
        self.assertIn(f"Run: {RUN_URL}", body)
        head = git("--git-dir", str(self.origin), "rev-parse", "main").stdout.strip()
        self.assertEqual({"commit": head}, self.outputs())
        self.assertEqual([], self.waits)

    def test_the_version_already_there_writes_and_pushes_nothing(self) -> None:
        self.commit_from_elsewhere({VERSION_FILE: NEW}, "deploy(prod): order-service v4.6.0")
        git("pull", "--quiet", cwd=self.work)

        code, out = self.run_main()

        self.assertEqual(0, code, out)
        self.assertIn("nothing was written", out)
        self.assertEqual(["deploy(prod): order-service v4.6.0", "seed"], self.origin_commits())
        self.assertEqual({"commit": ""}, self.outputs())
        self.assertEqual("", git("status", "--porcelain", cwd=self.work).stdout)

    def test_an_environment_or_a_service_with_no_folder_is_refused_and_nothing_is_written(self) -> None:
        for overrides in ({"ENVIRONMENT": "staging"}, {"IMAGE_NAME": "review-service", "IMAGE": "ghcr.io/cgf-studio/review-service"}):
            with self.subTest(overrides):
                code, out = self.run_main(**overrides)

                self.assertEqual(1, code)
                self.assertIn("::error title=No such environment::", out)
                self.assertIn("never creates one", out)
                self.assertEqual(["seed"], self.origin_commits())
                self.assertEqual("", git("status", "--porcelain", "--untracked-files=all", cwd=self.work).stdout)

    def test_a_commit_pushed_first_is_kept_and_this_one_is_rebased_on_it(self) -> None:
        self.commit_from_elsewhere({OTHER_FILE: version_yml("user-service", "ghcr.io/cgf-studio/user-service:v3.2.0")}, "deploy(prod): user-service v3.2.0")

        code, out = self.run_main()

        self.assertEqual(0, code, out)
        self.assertEqual(
            ["deploy(prod): order-service v4.6.0", "deploy(prod): user-service v3.2.0", "seed"], self.origin_commits()
        )
        self.assertEqual(NEW, self.origin_file())
        self.assertIn("v3.2.0", self.origin_file(OTHER_FILE))
        self.assertEqual(1, len(self.waits))
        author = git("--git-dir", str(self.origin), "log", "-1", "--format=%an|%cn", "main").stdout.strip()
        self.assertEqual(f"{BOT}|{BOT}", author)

    def test_a_rebase_that_conflicts_stops_and_pushes_nothing(self) -> None:
        other = version_yml("order-service", f"{IMAGE}:v4.5.1@{OLD_DIGEST}")
        self.commit_from_elsewhere({VERSION_FILE: other}, "deploy(prod): order-service v4.5.1")

        code, out = self.run_main()

        self.assertEqual(1, code)
        self.assertIn("::error title=Promote conflict::", out)
        self.assertIn("run Promote again", out)
        self.assertEqual(["deploy(prod): order-service v4.5.1", "seed"], self.origin_commits())
        self.assertFalse((self.work / ".git/rebase-merge").exists())
        self.assertFalse((self.work / ".git/rebase-apply").exists())

    def test_a_rebase_that_fails_for_another_reason_says_so_and_is_not_called_a_conflict(self) -> None:
        self.commit_from_elsewhere({OTHER_FILE: version_yml("user-service", "ghcr.io/cgf-studio/user-service:v3.2.0")}, "deploy(prod): user-service v3.2.0")

        def run_with_a_broken_rebase(args, **kwargs):
            if "rebase" in args and "--abort" not in args:
                return subprocess.CompletedProcess(args, 128, "", "fatal: the disk is full\n")
            return subprocess.run(args, **kwargs)

        code, out = self.run_main(run=run_with_a_broken_rebase)

        self.assertEqual(1, code)
        self.assertIn("::error title=Rebase failed::", out)
        self.assertIn("fatal: the disk is full", out)
        self.assertNotIn("Promote conflict", out)
        self.assertNotIn("deploy(prod): order-service v4.6.0", self.origin_commits())

    def test_a_version_that_another_promote_already_wrote_ends_with_nothing_to_write(self) -> None:
        self.commit_from_elsewhere({VERSION_FILE: NEW}, "deploy(prod): order-service v4.6.0, by another run")

        code, out = self.run_main()

        self.assertEqual(0, code, out)
        self.assertIn("nothing was written", out)
        self.assertEqual(["deploy(prod): order-service v4.6.0, by another run", "seed"], self.origin_commits())
        self.assertEqual({"commit": ""}, self.outputs())

    def test_a_push_refused_for_another_reason_is_not_retried(self) -> None:
        hook = self.origin / "hooks/pre-receive"
        hook.write_text("#!/bin/sh\necho 'refused by the server' >&2\nexit 1\n", encoding="utf-8")
        hook.chmod(0o755)

        code, out = self.run_main()

        self.assertEqual(1, code)
        self.assertIn("::error title=Push refused::", out)
        self.assertIn("refused by the server", out)
        self.assertEqual(["seed"], self.origin_commits())
        self.assertEqual([], self.waits)

    def test_it_stops_after_five_refusals_with_nothing_of_its_own_pushed(self) -> None:
        pushes: list[int] = []

        def run_while_the_branch_keeps_moving(args, **kwargs):
            if "push" in args and str(self.work) in args:
                pushes.append(1)
                self.commit_from_elsewhere(
                    {f"apps/s{len(pushes)}/envs/prod/version.yml": version_yml(f"s{len(pushes)}", f"x/s:v{len(pushes)}.0.0")},
                    f"another promote {len(pushes)}",
                )
            return subprocess.run(args, **kwargs)

        code, out = self.run_main(run=run_while_the_branch_keeps_moving)

        self.assertEqual(1, code)
        self.assertIn("::error title=Branch kept moving::", out)
        self.assertEqual(5, len(pushes))
        self.assertEqual(4, len(self.waits))
        self.assertNotIn("deploy(prod): order-service v4.6.0", self.origin_commits())
        self.assertEqual(OLD, self.origin_file())

    def test_every_input_is_checked_before_anything_is_read_or_written(self) -> None:
        bad = {
            "IMAGE_NAME": ["", "../order-service", "Order-Service", "team/order-service", "order-service\n"],
            "ENVIRONMENT": ["", "Prod", "../prod", "prod/x", "prod\n"],
            "TAG": ["", "4.6.0", "v4.6", "main-" + "c" * 40, "v4.6.0-rc.1", "v4.6.0\n"],
            "DIGEST": ["", "sha256:abc", "sha256:" + "A" * 64, DIGEST + "\n"],
            "IMAGE": ["", "ghcr.io/cgf-studio/user-service", "ghcr.io/cgf-studio/order-service:v1", IMAGE + "\n"],
            "SOURCE": ["", "cgf-studio/order-service", "cgf-studio/order-service@main", SOURCE + "\nx"],
            "AUTHOR": ["", BOT, f"{BOT} <>", AUTHOR + "\n"],
            "PROMOTED_BY": ["", "a b", "fofanaabou\nSigned-off-by: x"],
            "RUN_URL": ["", "http://example.com", RUN_URL + "\nx"],
        }
        for name, values in bad.items():
            for value in values:
                with self.subTest(name=name, value=value):
                    code, out = self.run_main(**{name: value})

                    self.assertEqual(1, code)
                    self.assertIn("::error title=Bad input::", out)
                    self.assertIn(name, out)
                    self.assertEqual(OLD, (self.work / VERSION_FILE).read_text(encoding="utf-8"))
                    self.assertEqual(["seed"], self.origin_commits())


class ActionTest(unittest.TestCase):
    def test_the_action_runs_the_script_with_its_inputs_through_the_environment(self) -> None:
        action = read_repo_yaml(ACTION)
        steps = action["runs"]["steps"]

        self.assertEqual("composite", action["runs"]["using"])
        self.assertEqual(1, len(steps))
        self.assertEqual('python3 -I "$ACTION_PATH/promote.py"', steps[0]["run"].strip().splitlines()[-1])
        self.assertNotIn("${{", steps[0]["run"])
        self.assertEqual(
            {
                "GITOPS_DIR": "${{ inputs.directory }}",
                "IMAGE_NAME": "${{ inputs.image-name }}",
                "ENVIRONMENT": "${{ inputs.environment }}",
                "IMAGE": "${{ inputs.image }}",
                "TAG": "${{ inputs.tag }}",
                "DIGEST": "${{ inputs.digest }}",
                "SOURCE": "${{ inputs.source }}",
                "AUTHOR": "${{ inputs.author }}",
                "PROMOTED_BY": "${{ github.actor }}",
                "RUN_URL": "${{ github.server_url }}/${{ github.repository }}/actions/runs/${{ github.run_id }}",
                "ACTION_PATH": "${{ github.action_path }}",
            },
            steps[0]["env"],
        )
        self.assertEqual(
            {"directory", "image-name", "environment", "image", "tag", "digest", "source", "author"},
            set(action["inputs"]),
        )
        for name, spec in action["inputs"].items():
            with self.subTest(name):
                self.assertIs(True, spec["required"])
        self.assertEqual({"commit": "${{ steps.promote.outputs.commit }}"}, {k: v["value"] for k, v in action["outputs"].items()})
        self.assertEqual("promote", steps[0]["id"])


if __name__ == "__main__":
    unittest.main()
