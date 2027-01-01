"""Tests for image-promote: a released version goes to one environment of the tenant's GitOps repository.

`image-promote` is what a product's manual Promote workflow calls (platform-gitops ADR-018). It
has two jobs. `check` holds read scopes only: it checks the names, refuses a version that is not
a GitHub Release of the calling repository (a candidate `main-<sha>` never is one), and reads the
digest that the release tag names. `promote` needs `check`, holds no scope of the GITHUB_TOKEN,
and alone writes with the private key of the tenant's Promote App: it mints a token for the GitOps
repository only, with `contents: write` only, checks that repository out with it, and writes,
commits and pushes the version through the gitops-promote action. What is pinned here, on the
parsed workflow and by running its scripts with `gh` and `docker` faked, is:
- the shape: reusable only, one declared secret and nothing inherited, empty workflow
  permissions, `check` read-only, `promote` without any GITHUB_TOKEN scope, one Promote of an
  environment at a time per repository and none cancelled, no code of the caller anywhere, the
  only checkout the GitOps repository's, third-party actions pinned by commit;
- the key reaches the two token steps only, and each token is bound to the GitOps repository: the
  one of `promote` writes, the one of `check` only reads, and only when no version was typed and
  the version is the one of the environment before; each is revoked when its job ends;
- the order: the names and the version are checked before the registry is read, and what is
  written is what `check` read: the digest of the release tag, the tag, the commit it was
  released from;
- the scripts: a version that is not a release, or a draft, is refused and says why; what GitHub
  or the registry said is in the error, so an outage is not read as "no such release"; the names
  that reach a path or a URL are checked first; the author is the App's bot.
No linter checks these: drop the `needs:` or widen the token and actionlint and zizmor stay green
while a version that was never released, or another repository, is written.

The workflow is parsed with Ruby's standard YAML library, through yaml_helpers.py. Without
`ruby` the tests fail; they never skip.

Run from the repo root:  python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

from test_image_release import BUILDS_AN_IMAGE, OWN_REF, STATUS_FUNCTION, THIRD_PARTY_PIN
from test_publish_order import shell_code, writes_to_registry
from yaml_helpers import read, read_text

NAME = "image-promote.yml"
CHECK = "check"
PROMOTE = "promote"
PUBLISH_WORKFLOWS = ("service-publish.yml", "docker-publish.yml")
SECRET = "PROMOTE_APP_PRIVATE_KEY"
TOKEN_ACTION = "actions/create-github-app-token@"

COMMIT = "c" * 40
DIGEST = "sha256:" + "a" * 64
REPOSITORY = "cgf-studio/order-service"
IMAGE = "ghcr.io/cgf-studio/order-service"
TAG = "v4.6.0"


def workflow() -> dict:
    return read(NAME)


def job(job_id: str) -> dict:
    return workflow()["jobs"][job_id]


def steps(job_id: str) -> list[dict]:
    return job(job_id)["steps"]


def step(job_id: str, step_id: str) -> dict:
    found = [s for s in steps(job_id) if s.get("id") == step_id]
    assert len(found) == 1, f"expected one step with id {step_id} in {job_id}, found {len(found)}"
    return found[0]


def position(job_id: str, step_id: str) -> int:
    return next(i for i, s in enumerate(steps(job_id)) if s.get("id") == step_id)


def uses(s: dict) -> str:
    return str(s.get("uses", ""))


def call() -> dict:
    # Ruby's YAML reads the bare key `on` as the boolean true, which JSON spells "true".
    return (workflow().get("on") or workflow()["true"])["workflow_call"]


def all_steps() -> list[tuple[str, dict]]:
    return [(job_id, s) for job_id, j in workflow()["jobs"].items() for s in j["steps"]]


class ShapeTest(unittest.TestCase):
    def test_it_is_a_reusable_workflow_and_nothing_else(self) -> None:
        triggers = workflow().get("on") or workflow()["true"]

        self.assertEqual({"workflow_call"}, set(triggers))

    def test_the_inputs_and_outputs(self) -> None:
        inputs = call()["inputs"]

        self.assertEqual({"image-name", "version", "environment", "healthy-in", "gitops-repository", "app-client-id"}, set(inputs))
        for name, spec in inputs.items():
            with self.subTest(name):
                self.assertEqual("string", spec["type"])
        for name in ("image-name", "environment", "gitops-repository", "app-client-id"):
            with self.subTest(name):
                self.assertIs(True, inputs[name]["required"])
                self.assertNotIn("default", inputs[name])
        # Blank when the run starts from the release tag picked in "Use workflow from".
        self.assertIs(False, inputs["version"]["required"])
        self.assertEqual("", inputs["version"]["default"])
        # Blank by default: a caller that does not name an environment keeps what it had.
        self.assertIs(False, inputs["healthy-in"]["required"])
        self.assertEqual("", inputs["healthy-in"]["default"])
        self.assertEqual(
            {
                "digest": "${{ jobs.promote.outputs.digest }}",
                "tag": "${{ jobs.promote.outputs.tag }}",
                "commit": "${{ jobs.promote.outputs.commit }}",
            },
            {name: spec["value"] for name, spec in call()["outputs"].items()},
        )

    def test_the_one_secret_is_the_apps_key_and_it_is_required(self) -> None:
        self.assertEqual({SECRET}, set(call()["secrets"]))
        self.assertIs(True, call()["secrets"][SECRET]["required"])

    def test_the_workflow_grants_nothing_and_each_job_asks_for_its_own(self) -> None:
        self.assertEqual({}, workflow()["permissions"])
        self.assertEqual({CHECK, PROMOTE}, set(workflow()["jobs"]))
        self.assertEqual({"contents": "read", "packages": "read"}, job(CHECK)["permissions"])
        self.assertEqual({}, job(PROMOTE)["permissions"])

    def test_one_promote_of_an_environment_at_a_time_per_repository_and_none_is_cancelled(self) -> None:
        self.assertEqual(
            {"group": "image-promote-${{ github.repository }}-${{ inputs.environment }}", "cancel-in-progress": False},
            workflow()["concurrency"],
        )

    def test_promote_needs_check_and_nothing_can_run_it_without(self) -> None:
        self.assertEqual("check", job(PROMOTE)["needs"])
        for job_id in (CHECK, PROMOTE):
            with self.subTest(job_id):
                self.assertNotIn("if", job(job_id))
                self.assertNotIn("continue-on-error", job(job_id))
                self.assertIsInstance(job(job_id)["timeout-minutes"], int)
        for job_id, s in all_steps():
            with self.subTest(job=job_id, step=s.get("name")):
                self.assertNotIn("continue-on-error", s)
                self.assertIsNone(STATUS_FUNCTION.search(str(s.get("if", ""))))

    def test_the_only_checkout_is_the_gitops_repository_with_the_apps_token(self) -> None:
        checkouts = [(job_id, s) for job_id, s in all_steps() if uses(s).startswith("actions/checkout@")]

        self.assertEqual(1, len(checkouts))
        job_id, checkout = checkouts[0]
        self.assertEqual(PROMOTE, job_id)
        self.assertEqual("${{ inputs.gitops-repository }}", checkout["with"]["repository"])
        self.assertEqual("${{ steps.token.outputs.token }}", checkout["with"]["token"])
        self.assertEqual("gitops", checkout["with"]["path"])

    def test_the_key_reaches_the_two_token_steps_and_nothing_else(self) -> None:
        self.assertEqual(2, read_text(NAME).count(f"secrets.{SECRET}"))
        self.assertNotIn("secrets.GITHUB_TOKEN", read_text(NAME))
        for token in (step(CHECK, "before-token"), step(PROMOTE, "token")):
            with self.subTest(token["name"]):
                self.assertTrue(uses(token).startswith(TOKEN_ACTION))
                self.assertEqual(f"${{{{ secrets.{SECRET} }}}}", token["with"]["private-key"])
        self.assertEqual(uses(step(PROMOTE, "token")), uses(step(CHECK, "before-token")))

    def test_the_token_of_check_only_reads_the_gitops_repository(self) -> None:
        self.assertEqual(
            {
                "client-id": "${{ inputs.app-client-id }}",
                "private-key": f"${{{{ secrets.{SECRET} }}}}",
                "owner": "${{ steps.names.outputs.gitops-owner }}",
                "repositories": "${{ steps.names.outputs.gitops-name }}",
                "permission-contents": "read",
            },
            step(CHECK, "before-token")["with"],
        )

    def test_the_token_is_for_the_gitops_repository_contents_write_and_the_statuses_only_when_they_are_read(self) -> None:
        inputs = step(PROMOTE, "token")["with"]

        self.assertEqual(
            {
                "client-id": "${{ inputs.app-client-id }}",
                "private-key": f"${{{{ secrets.{SECRET} }}}}",
                "owner": "${{ needs.check.outputs.gitops-owner }}",
                "repositories": "${{ needs.check.outputs.gitops-name }}",
                "permission-contents": "write",
                "permission-statuses": "${{ inputs.healthy-in != '' && 'read' || '' }}",
            },
            inputs,
        )

    def test_nothing_is_built_and_nothing_is_written_to_the_registry_or_to_a_release(self) -> None:
        for job_id, s in all_steps():
            with self.subTest(job=job_id, step=s.get("name")):
                script = shell_code(s.get("run", ""))
                self.assertIsNone(BUILDS_AN_IMAGE.search(script))
                self.assertIsNone(BUILDS_AN_IMAGE.search(uses(s)))
                self.assertFalse(writes_to_registry(s))
                self.assertNotRegex(script, r"\bimagetools\s+create\b|\bgh\s+release\s+(?!view\b)\w+|\s-X\b")

    def test_expressions_reach_scripts_through_env_never_through_the_script_text(self) -> None:
        for job_id, s in all_steps():
            if "run" in s:
                with self.subTest(job=job_id, step=s.get("name")):
                    self.assertNotIn("${{", s["run"])

    def test_third_party_actions_are_pinned_by_commit_with_a_version_comment(self) -> None:
        lines = read_text(NAME).splitlines()
        for job_id, s in all_steps():
            reference = uses(s)
            if not reference or reference.startswith("cgf-platform/shared-workflows/"):
                continue
            with self.subTest(job=job_id, uses=reference):
                self.assertRegex(reference, THIRD_PARTY_PIN)
                line = next(line for line in lines if reference in line)
                self.assertRegex(line, r"@[0-9a-f]{40} # v\d+\.\d+\.\d+(?:  # zizmor: ignore\[[a-z-]+\])?$")

    def test_the_pins_shared_with_the_publish_workflows_are_theirs(self) -> None:
        pinned: dict[str, str] = {}
        for name in PUBLISH_WORKFLOWS:
            for j in read(name)["jobs"].values():
                for s in j["steps"]:
                    if THIRD_PARTY_PIN.match(uses(s)):
                        pinned[uses(s).split("@")[0]] = uses(s)
        for job_id, s in all_steps():
            action = uses(s).split("@")[0]
            if action in pinned:
                with self.subTest(job=job_id, uses=uses(s)):
                    self.assertEqual(pinned[action], uses(s))

    def test_the_internal_refs_are_the_ones_the_release_script_rewrites(self) -> None:
        internal = [uses(s) for _, s in all_steps() if uses(s).startswith("cgf-platform/")]

        self.assertTrue(internal)
        for reference in internal:
            with self.subTest(reference):
                self.assertRegex(reference, OWN_REF)
        for line in read_text(NAME).splitlines():
            if "cgf-platform/shared-workflows/.github" in line:
                with self.subTest(line.strip()):
                    self.assertRegex(line.strip(), r"^(?:- )?uses: \S+@v\d+\.\d+\.\d+$|^#")


class OrderTest(unittest.TestCase):
    def test_the_names_and_the_version_are_checked_before_the_registry_is_touched(self) -> None:
        login = next(i for i, s in enumerate(steps(CHECK)) if uses(s).startswith("docker/login-action@"))

        self.assertLess(position(CHECK, "names"), login)
        self.assertLess(position(CHECK, "version"), login)
        self.assertLess(position(CHECK, "version"), position(CHECK, "release"))
        self.assertLess(login, position(CHECK, "digest"))

    def test_the_version_is_taken_as_shown_on_the_releases_page_or_bare(self) -> None:
        version = step(CHECK, "version")

        self.assertTrue(uses(version).startswith("cgf-platform/shared-workflows/.github/actions/validate-release-version@"))
        self.assertEqual(
            {
                "version": "${{ inputs.version || steps.before.outputs.tag }}",
                "prefix": "allow",
                "existing-release": "ignore",
                "fallback-ref": "${{ github.ref }}",
                "default-branch": "${{ github.event.repository.default_branch }}",
                "github-token": "${{ github.token }}",
            },
            version["with"],
        )

    def test_the_version_of_the_environment_before_is_read_only_when_none_is_typed_on_the_default_branch(self) -> None:
        asked = (
            "inputs.version == '' && inputs.healthy-in != '' && "
            "github.ref == format('refs/heads/{0}', github.event.repository.default_branch)"
        )
        self.assertEqual(asked, " ".join(step(CHECK, "before-token")["if"].split()))
        self.assertEqual("steps.before-token.outputs.token != ''", step(CHECK, "before")["if"])
        order = [position(CHECK, name) for name in ("names", "before-token", "before", "version")]
        self.assertEqual(sorted(order), order)

    def test_the_check_names_the_tag_when_no_version_is_typed(self) -> None:
        self.assertIn("${{ inputs.version || github.ref_name }}", job(CHECK)["name"])

    def test_the_health_is_checked_before_the_write_and_only_when_an_environment_is_named(self) -> None:
        proof = step(PROMOTE, "healthy")
        checkout = next(s for s in steps(PROMOTE) if uses(s).startswith("actions/checkout@"))

        self.assertEqual("inputs.healthy-in != ''", proof["if"])
        self.assertTrue(uses(proof).startswith("cgf-platform/shared-workflows/.github/actions/gitops-healthy@"))
        self.assertEqual(
            {
                "directory": "${{ github.workspace }}/gitops",
                "repository": "${{ inputs.gitops-repository }}",
                "image-name": "${{ inputs.image-name }}",
                "environment": "${{ inputs.environment }}",
                "healthy-in": "${{ inputs.healthy-in }}",
                "tag": "${{ needs.check.outputs.tag }}",
                "digest": "${{ needs.check.outputs.digest }}",
                "token": "${{ steps.token.outputs.token }}",
            },
            proof["with"],
        )
        self.assertEqual("${{ inputs.healthy-in != '' && '0' || '1' }}", checkout["with"]["fetch-depth"])

    def test_the_token_then_the_bot_then_the_checkout_then_the_health_then_the_write(self) -> None:
        checkout = next(i for i, s in enumerate(steps(PROMOTE)) if uses(s).startswith("actions/checkout@"))

        self.assertEqual(
            [0, 1, 2, 3, 4],
            [position(PROMOTE, "token"), position(PROMOTE, "bot"), checkout, position(PROMOTE, "healthy"), position(PROMOTE, "write")],
        )

    def test_what_is_written_is_what_check_read(self) -> None:
        write = step(PROMOTE, "write")

        self.assertTrue(uses(write).startswith("cgf-platform/shared-workflows/.github/actions/gitops-promote@"))
        self.assertEqual(
            {
                "directory": "${{ github.workspace }}/gitops",
                "image-name": "${{ inputs.image-name }}",
                "environment": "${{ inputs.environment }}",
                "image": "${{ needs.check.outputs.image }}",
                "tag": "${{ needs.check.outputs.tag }}",
                "digest": "${{ needs.check.outputs.digest }}",
                "source": "${{ github.repository }}@${{ needs.check.outputs.commit }}",
                "author": "${{ steps.bot.outputs.author }}",
            },
            write["with"],
        )
        self.assertEqual(
            {
                "digest": "${{ needs.check.outputs.digest }}",
                "tag": "${{ needs.check.outputs.tag }}",
                "commit": "${{ steps.write.outputs.commit }}",
            },
            job(PROMOTE)["outputs"],
        )

    def test_check_hands_over_what_it_read(self) -> None:
        self.assertEqual(
            {
                "image": "${{ steps.names.outputs.image }}",
                "gitops-owner": "${{ steps.names.outputs.gitops-owner }}",
                "gitops-name": "${{ steps.names.outputs.gitops-name }}",
                "tag": "${{ steps.version.outputs.tag }}",
                "commit": "${{ steps.release.outputs.commit }}",
                "digest": "${{ steps.digest.outputs.digest }}",
            },
            job(CHECK)["outputs"],
        )


class ScriptTest(unittest.TestCase):
    """The scripts of the two jobs, run for real with `gh` and `docker` faked."""

    def run_step(
        self, job_id: str, step_id: str, fakes: dict[str, str] | None = None, env: dict[str, str] | None = None
    ) -> tuple[subprocess.CompletedProcess, dict[str, list[str]], dict[str, str]]:
        """Run the step; return the result, the calls of each fake, and the step's outputs."""
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        tmp = Path(directory.name)
        bin_dir = tmp / "bin"
        bin_dir.mkdir()
        calls = {command: tmp / f"{command}.calls" for command in (fakes or {})}
        for command, body in (fakes or {}).items():
            fake = bin_dir / command
            fake.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> {calls[command]}\n{body}\n')
            fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        output = tmp / "output"
        full_env = {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "RUNNER_TEMP": str(tmp),
            "GITHUB_OUTPUT": str(output),
            "GITHUB_REPOSITORY": REPOSITORY,
            "GITHUB_REPOSITORY_OWNER": "CGF-Studio",
            **(env or {}),
        }
        done = subprocess.run(
            ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", step(job_id, step_id)["run"]],
            env=full_env, capture_output=True, text=True, timeout=60, check=False,
        )
        seen = {command: path.read_text().splitlines() if path.exists() else [] for command, path in calls.items()}
        lines = output.read_text(encoding="utf-8").splitlines() if output.exists() else []
        return done, seen, dict(line.split("=", 1) for line in lines)

    # -- names ---------------------------------------------------------------------------------

    NAMES = {
        "IMAGE_NAME": "order-service",
        "ENVIRONMENT": "prod",
        "HEALTHY_IN": "staging",
        "GITOPS_REPOSITORY": "cgf-studio/dineroo-gitops",
        "APP_CLIENT_ID": "Iv23liExample0client",
    }

    def test_the_names_give_the_image_under_the_lower_case_owner_and_the_gitops_repository(self) -> None:
        done, _, outputs = self.run_step(CHECK, "names", env=self.NAMES)

        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        self.assertEqual(
            {"image": IMAGE, "gitops-owner": "cgf-studio", "gitops-name": "dineroo-gitops"}, outputs
        )

    def test_a_name_that_could_leave_its_folder_or_its_url_is_refused(self) -> None:
        bad = {
            "IMAGE_NAME": ["", "team/order-service", "../order-service", "Order-Service", "order-service\nx"],
            "ENVIRONMENT": ["", "Prod", "../prod", "prod/x", "prod\nx"],
            "HEALTHY_IN": ["Staging", "../staging", "staging/x", "staging\nx"],
            "GITOPS_REPOSITORY": [
                "", "dineroo-gitops", "cgf-studio/dineroo-gitops/x", "../x/y", "cgf-studio/a b", "cgf-studio/..", "cgf-studio/.",
            ],
            "APP_CLIENT_ID": ["", "Iv23 li", "Iv23li\nx", "Iv23li/x"],
        }
        for name, values in bad.items():
            for value in values:
                with self.subTest(name=name, value=value):
                    done, _, outputs = self.run_step(CHECK, "names", env={**self.NAMES, name: value})

                    self.assertNotEqual(0, done.returncode)
                    self.assertIn("::error title=Bad input::", done.stdout)
                    self.assertEqual({}, outputs)

    def test_no_environment_before_is_a_good_name(self) -> None:
        done, _, _ = self.run_step(CHECK, "names", env={**self.NAMES, "HEALTHY_IN": ""})

        self.assertEqual(0, done.returncode, done.stdout + done.stderr)

    # -- the version of the environment before -------------------------------------------------

    def read_before(self, gh: str) -> tuple[subprocess.CompletedProcess, dict[str, list[str]], dict[str, str]]:
        return self.run_step(
            CHECK, "before", fakes={"gh": gh},
            env={
                "IMAGE": IMAGE, "IMAGE_NAME": "order-service", "HEALTHY_IN": "staging",
                "GITOPS_REPOSITORY": "cgf-studio/dineroo-gitops", "GH_TOKEN": "not-printed",
            },
        )

    def test_the_version_is_the_one_that_the_environment_before_names(self) -> None:
        for quote in ("", '"', "'"):
            with self.subTest(quote=quote):
                done, calls, outputs = self.read_before(
                    "cat <<'E'\n# The version.\nspec:\n  containers:\n    - name: order-service\n"
                    f"      image: {quote}{IMAGE}:{TAG}@{DIGEST}{quote}\nE"
                )

                self.assertEqual(0, done.returncode, done.stdout + done.stderr)
                self.assertEqual({"tag": TAG}, outputs)
                self.assertIn(f"staging has {TAG}", done.stdout)
                self.assertEqual(
                    ["api -H Accept: application/vnd.github.raw repos/cgf-studio/dineroo-gitops/contents/"
                     "apps/order-service/envs/staging/version.yml"],
                    calls["gh"],
                )

    def test_an_environment_before_that_names_no_released_version_is_refused(self) -> None:
        other = IMAGE.replace("order", "user")
        for lines in ("", f"image: {IMAGE}:main-5e5975d@{DIGEST}", f"image: {IMAGE}:{TAG}", f"image: {other}:{TAG}@{DIGEST}",
                      f"# image: {IMAGE}:{TAG}@{DIGEST}",
                      f"image: {IMAGE}:{TAG}@{DIGEST}\nimage: {IMAGE}:v4.5.0@{DIGEST}"):
            with self.subTest(lines):
                done, _, outputs = self.read_before(f"cat <<'E'\n{lines}\nE")

                self.assertNotEqual(0, done.returncode)
                self.assertIn("::error title=No version in staging::", done.stdout)
                self.assertEqual({}, outputs)

    def test_an_environment_before_that_cannot_be_read_is_refused_with_what_github_said(self) -> None:
        done, _, outputs = self.read_before("echo 'gh: Not Found (HTTP 404)' >&2; exit 1")

        self.assertNotEqual(0, done.returncode)
        self.assertIn("::error title=staging unreadable::", done.stdout)
        self.assertIn("HTTP 404", done.stdout)
        self.assertEqual({}, outputs)

    # -- the release ---------------------------------------------------------------------------

    def read_release(self, gh: str) -> tuple[subprocess.CompletedProcess, dict[str, list[str]], dict[str, str]]:
        return self.run_step(CHECK, "release", fakes={"gh": gh}, env={"TAG": TAG, "GH_TOKEN": "not-printed"})

    @staticmethod
    def gh(release: str, commit: str = COMMIT) -> str:
        return (
            'case "$1 $2" in\n'
            f"  'release view') {release} ;;\n"
            f"  'api repos/{REPOSITORY}/commits/{TAG}') echo '{commit}' ;;\n"
            "  *) echo unexpected >&2; exit 9 ;;\n"
            "esac"
        )

    def test_a_published_release_gives_the_commit_its_tag_names(self) -> None:
        release = json.dumps({"tagName": TAG, "isDraft": False})

        done, calls, outputs = self.read_release(self.gh(f"echo '{release}'"))

        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        self.assertEqual({"commit": COMMIT}, outputs)
        self.assertEqual(
            [f"release view {TAG} --repo {REPOSITORY} --json tagName,isDraft", f"api repos/{REPOSITORY}/commits/{TAG} --jq .sha"],
            calls["gh"],
        )

    def test_a_version_that_is_not_a_release_is_refused_and_a_candidate_is_named(self) -> None:
        done, calls, outputs = self.read_release(self.gh("echo 'release not found' >&2; exit 1"))

        self.assertNotEqual(0, done.returncode)
        self.assertIn("::error title=Not a release::", done.stdout)
        self.assertIn("main-<sha>", done.stdout)
        self.assertEqual({}, outputs)
        self.assertEqual(1, len(calls["gh"]))

    def test_what_github_said_is_in_the_error_so_an_outage_is_not_read_as_no_release(self) -> None:
        done, _, outputs = self.read_release(self.gh("echo 'HTTP 502: Bad Gateway' >&2; exit 1"))

        self.assertNotEqual(0, done.returncode)
        self.assertIn("::error title=Releases unreadable::", done.stdout)
        self.assertIn("HTTP 502: Bad Gateway", done.stdout)
        self.assertNotIn("Not a release", done.stdout)
        self.assertEqual({}, outputs)

    def test_a_draft_or_an_answer_that_is_not_a_release_is_refused(self) -> None:
        for release in ({"tagName": TAG, "isDraft": True}, {"tagName": TAG}, {"tagName": "v4.5.0", "isDraft": False}):
            with self.subTest(release):
                done, _, outputs = self.read_release(self.gh(f"echo '{json.dumps(release)}'"))

                self.assertNotEqual(0, done.returncode)
                self.assertIn("::error title=Not a release::", done.stdout)
                self.assertEqual({}, outputs)

    def test_a_tag_that_names_no_commit_is_refused(self) -> None:
        release = json.dumps({"tagName": TAG, "isDraft": False})
        for commit in ("", "main", "c" * 39):
            with self.subTest(commit):
                done, _, outputs = self.read_release(self.gh(f"echo '{release}'", commit))

                self.assertNotEqual(0, done.returncode)
                self.assertIn("::error title=No commit::", done.stdout)
                self.assertEqual({}, outputs)

    # -- the digest ----------------------------------------------------------------------------

    def read_digest(self, docker: str) -> tuple[subprocess.CompletedProcess, dict[str, list[str]], dict[str, str]]:
        return self.run_step(CHECK, "digest", fakes={"docker": docker}, env={"IMAGE": IMAGE, "TAG": TAG})

    def test_the_digest_is_the_one_the_release_tag_names_in_the_registry(self) -> None:
        manifest = json.dumps({"mediaType": "application/vnd.oci.image.index.v1+json", "digest": DIGEST})

        done, calls, outputs = self.read_digest(f"echo '{manifest}'")

        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        self.assertEqual({"digest": DIGEST}, outputs)
        self.assertEqual([f"buildx imagetools inspect {IMAGE}:{TAG} --format {{{{json .Manifest}}}}"], calls["docker"])

    def test_a_tag_with_no_digest_stops_the_job_with_what_the_registry_said(self) -> None:
        for docker, said in (
            (f"echo 'ERROR: {IMAGE}:{TAG}: not found' >&2; exit 1", "not found"),
            ("echo '{}'", "nothing"),
            ("echo '{\"digest\": \"sha256:abc\"}'", "nothing"),
        ):
            with self.subTest(docker):
                done, _, outputs = self.read_digest(docker)

                self.assertNotEqual(0, done.returncode)
                self.assertIn("::error title=No image::", done.stdout)
                self.assertIn(said, done.stdout)
                self.assertEqual({}, outputs)

    # -- the bot -------------------------------------------------------------------------------

    def name_the_bot(self, slug: str, gh: str) -> tuple[subprocess.CompletedProcess, dict[str, list[str]], dict[str, str]]:
        return self.run_step(PROMOTE, "bot", fakes={"gh": gh}, env={"APP_SLUG": slug, "GH_TOKEN": "not-printed"})

    def test_the_author_is_the_apps_bot(self) -> None:
        done, calls, outputs = self.name_the_bot("cgf-studio-promote", "echo 123456")

        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        self.assertEqual(
            {"author": "cgf-studio-promote[bot] <123456+cgf-studio-promote[bot]@users.noreply.github.com>"}, outputs
        )
        self.assertEqual(["api /users/cgf-studio-promote[bot] --jq .id"], calls["gh"])

    def test_a_slug_or_an_id_of_another_form_is_refused(self) -> None:
        for slug, gh in (("", "echo 1"), ("Bad Slug", "echo 1"), ("a/b", "echo 1"), ("ok", "echo x"), ("ok", "exit 1")):
            with self.subTest(slug=slug, gh=gh):
                done, _, outputs = self.name_the_bot(slug, gh)

                self.assertNotEqual(0, done.returncode)
                self.assertIn("::error title=", done.stdout)
                self.assertEqual({}, outputs)


class WorkflowsTest(unittest.TestCase):
    def test_it_is_the_only_workflow_that_holds_an_app_key(self) -> None:
        from yaml_helpers import WORKFLOWS

        holders = [path.name for path in sorted(WORKFLOWS.glob("*.yml")) if TOKEN_ACTION in path.read_text(encoding="utf-8")]

        self.assertEqual([NAME], holders)


if __name__ == "__main__":
    unittest.main()
