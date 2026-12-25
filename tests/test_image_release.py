"""Tests for image-release: a published digest is released without rebuilding.

`image-release` is what a product's manual `release.yml` calls to promote the image of a
commit of `main` to `vX.Y.Z`. It has two jobs. `check` holds no write scope: it takes the
commit that the alias `main` names (or the one asked for), reads the digest of its
`main-<sha>` image, refuses a version that already exists, verifies the signature and the SBOM
attestation against the exact identity of the platform publish workflow, scans the digest
again and gates. `release` needs `check`, and alone holds the write scopes: it copies the tag
registry-side and cuts the GitHub Release with the SBOM. What is pinned here, on the parsed
workflow and by running its scripts with `gh`, `docker` and `cosign` faked, is:
- the shape: reusable only, empty workflow permissions, `check` read-only, `release` the only
  job with a write scope, one release at a time per repository, no checkout and no code of the
  caller anywhere, third-party actions pinned by commit like the publish workflows;
- the order: verification, the rescan and the gate come before the tag copy, which comes before
  the GitHub Release, and `release` cannot run unless `check` passed;
- an existing tag, in git or in the registry, is refused and never moved: asked in `check`,
  and asked again in `release`, right before the copy, for a tag created in between;
- the digest that was verified, scanned and gated is the only one that is tagged, and it is
  tagged by a registry-side copy: nothing is built;
- the policy is bound to the calling repository, which is not an input, and the vulnerability
  exceptions are those of the released commit, read through the API.
No linter checks these: swap two steps or drop the `needs:` and actionlint and zizmor stay
green while an image that was never gated is released.

The workflow is parsed with Ruby's standard YAML library, through yaml_helpers.py. Without
`ruby` the tests fail; they never skip.

Run from the repo root:  python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import base64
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

from test_publish_order import shell_code, writes_to_registry
from yaml_helpers import REPO_ROOT, WORKFLOWS, read, read_text

NAME = "image-release.yml"
CHECK = "check"
RELEASE = "release"
PUBLISH_WORKFLOWS = ("service-publish.yml", "docker-publish.yml")

SHA = "1" * 40
DIGEST = "sha256:" + "a" * 64
OTHER_DIGEST = "sha256:" + "b" * 64
IMAGE = "ghcr.io/cgf-dsi/batio-api"
TAG = "v1.2.3"
REPOSITORY = "cgf-dsi/batio-api"

_cleanup_spec = importlib.util.spec_from_file_location(
    "cleanup", REPO_ROOT / ".github/actions/registry-cleanup/cleanup.py"
)
cleanup = importlib.util.module_from_spec(_cleanup_spec)
sys.modules["cleanup"] = cleanup
_cleanup_spec.loader.exec_module(cleanup)

THIRD_PARTY_PIN = re.compile(r"^[\w.-]+/[\w./-]+@([0-9a-f]{40})$")
OWN_REF = re.compile(
    r"^cgf-platform/shared-workflows/\.github/(actions/[a-z-]+|workflows/[a-z-]+\.yml)@v\d+\.\d+\.\d+$"
)
BUILDS_AN_IMAGE = re.compile(
    r"\bdocker\s+(?:buildx\s+)?build\b|build-push-action|bootBuildImage|\bgradlew?\b|\bkaniko\b|\bdocker\s+tag\b"
    r"|\bdocker\s+push\b|\bdocker\s+load\b|\bdocker\s+save\b"
)
STATUS_FUNCTION = re.compile(r"\b(?:always|failure|cancelled|success)\s*\(")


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


def call_inputs() -> dict:
    # Ruby's YAML reads the bare key `on` as the boolean true, which JSON spells "true".
    return (workflow().get("on") or workflow()["true"])["workflow_call"]


def all_steps() -> list[tuple[str, dict]]:
    return [(job_id, s) for job_id, j in workflow()["jobs"].items() for s in j["steps"]]


class ShapeTest(unittest.TestCase):
    def test_it_is_a_reusable_workflow_and_nothing_else(self) -> None:
        triggers = workflow().get("on") or workflow()["true"]

        self.assertEqual({"workflow_call"}, set(triggers))

    def test_the_inputs_and_outputs(self) -> None:
        inputs = call_inputs()["inputs"]

        self.assertEqual(
            {"image-name", "version", "commit", "publish-workflow", "exceptions-file"}, set(inputs)
        )
        for name, spec in inputs.items():
            self.assertEqual("string", spec["type"], name)
        for required in ("image-name", "version", "publish-workflow"):
            self.assertIs(True, inputs[required]["required"], required)
        self.assertIs(False, inputs["commit"]["required"])
        self.assertEqual("", inputs["commit"]["default"])
        self.assertIs(False, inputs["exceptions-file"]["required"])
        self.assertEqual(".github/vulnerability-exceptions.json", inputs["exceptions-file"]["default"])
        outputs = call_inputs()["outputs"]
        self.assertEqual({"digest", "tag"}, set(outputs))
        self.assertEqual("${{ jobs.release.outputs.digest }}", outputs["digest"]["value"])
        self.assertEqual("${{ jobs.release.outputs.tag }}", outputs["tag"]["value"])

    def test_the_repository_that_the_signature_must_name_is_not_an_input(self) -> None:
        self.assertNotIn("repository", call_inputs()["inputs"])
        self.assertEqual("${{ github.repository }}", step(CHECK, "verify")["with"]["repository"])

    def test_no_secret_is_declared_so_none_can_be_inherited(self) -> None:
        self.assertNotIn("secrets", call_inputs())

    def test_the_workflow_grants_nothing_and_each_job_asks_for_its_own(self) -> None:
        self.assertEqual({}, workflow()["permissions"])
        self.assertEqual({CHECK, RELEASE}, set(workflow()["jobs"]))

    def test_the_check_job_is_read_only(self) -> None:
        self.assertEqual({"contents": "read", "packages": "read"}, job(CHECK)["permissions"])

    def test_the_commit_is_the_one_asked_for_or_the_one_main_names_and_no_status_is_read(self) -> None:
        # platform-gitops ADR-018: a release no longer waits for an environment to report the
        # commit healthy; staging proves it, before Promote takes it to prod.
        commit = step(CHECK, "commit")

        self.assertTrue(uses(commit).startswith("cgf-platform/shared-workflows/.github/actions/release-commit@"))
        self.assertEqual(
            {
                "repository": "${{ github.repository }}",
                "commit": "${{ inputs.commit }}",
                "image": "${{ steps.image.outputs.image }}",
                "branch": "${{ steps.branch.outputs.name }}",
                "github-token": "${{ github.token }}",
            },
            commit["with"],
        )
        self.assertNotIn("dev/healthy", read_text(NAME))
        self.assertNotIn("statuses", read_text(NAME))

    def test_a_release_runs_from_the_default_branch_only_first_and_names_it_for_what_follows(self) -> None:
        # main or master, whatever the repository's default branch is (default-branch). The
        # signature names that branch, so the verification is given it, as the commit search is.
        first = steps(CHECK)[0]

        self.assertEqual("branch", first.get("id"))
        self.assertTrue(uses(first).startswith("cgf-platform/shared-workflows/.github/actions/default-branch@"))
        self.assertEqual({"github-token": "${{ github.token }}"}, first["with"])
        self.assertEqual("${{ steps.branch.outputs.name }}", step(CHECK, "verify")["with"]["branch"])
        self.assertNotIn("refs/heads/main", read_text(NAME))

    def test_the_release_job_holds_the_write_scopes_and_nothing_else(self) -> None:
        self.assertEqual({"contents": "write", "packages": "write"}, job(RELEASE)["permissions"])

    def test_no_job_can_mint_an_oidc_token(self) -> None:
        for job_id, j in workflow()["jobs"].items():
            with self.subTest(job_id):
                self.assertNotIn("id-token", j["permissions"])

    def test_the_release_job_is_the_only_one_that_writes(self) -> None:
        writers = {
            job_id
            for job_id, j in workflow()["jobs"].items()
            if "write" in j["permissions"].values()
        }

        self.assertEqual({RELEASE}, writers)
        for s in steps(CHECK):
            with self.subTest(step=s.get("name")):
                self.assertFalse(writes_to_registry(s))
                self.assertNotIn("gh release", s.get("run", ""))
                self.assertNotIn("-X", s.get("run", ""))

    def test_one_release_at_a_time_per_repository_and_none_is_cancelled(self) -> None:
        self.assertEqual(
            {"group": "image-release-${{ github.repository }}", "cancel-in-progress": False},
            workflow()["concurrency"],
        )

    def test_release_needs_check_and_has_no_condition_that_could_run_it_without(self) -> None:
        self.assertEqual("check", job(RELEASE)["needs"])
        self.assertNotIn("if", job(RELEASE))
        self.assertNotIn("if", job(CHECK))
        self.assertNotIn("continue-on-error", job(RELEASE))
        self.assertNotIn("continue-on-error", job(CHECK))
        for job_id, s in all_steps():
            with self.subTest(job=job_id, step=s.get("name")):
                self.assertIsNone(STATUS_FUNCTION.search(str(s.get("if", ""))))

    def test_no_step_continues_on_error(self) -> None:
        for job_id, s in all_steps():
            with self.subTest(job=job_id, step=s.get("name")):
                self.assertNotIn("continue-on-error", s)

    def test_no_job_checks_out_or_runs_the_code_of_the_caller(self) -> None:
        for job_id, s in all_steps():
            with self.subTest(job=job_id, step=s.get("name")):
                self.assertFalse(uses(s).startswith("actions/checkout@"))
                self.assertFalse(uses(s).startswith("./"), "a local action runs the caller's workspace")
                self.assertNotIn("working-directory", s)
        self.assertIsNone(re.search(r"\bactions/checkout\b", read_text(NAME)))

    def test_nothing_is_built(self) -> None:
        for job_id, s in all_steps():
            with self.subTest(job=job_id, step=s.get("name")):
                self.assertIsNone(BUILDS_AN_IMAGE.search(shell_code(s.get("run", ""))))
                self.assertIsNone(BUILDS_AN_IMAGE.search(uses(s)))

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
                self.assertRegex(line, r"@[0-9a-f]{40} # v\d+\.\d+\.\d+$")

    def test_the_pins_are_the_ones_of_the_publish_workflows(self) -> None:
        pinned: dict[str, str] = {}
        for name in PUBLISH_WORKFLOWS:
            for j in read(name)["jobs"].values():
                for s in j["steps"]:
                    reference = uses(s)
                    if THIRD_PARTY_PIN.match(reference):
                        pinned[reference.split("@")[0]] = reference
        for job_id, s in all_steps():
            reference = uses(s)
            if THIRD_PARTY_PIN.match(reference):
                with self.subTest(job=job_id, uses=reference):
                    self.assertEqual(pinned[reference.split("@")[0]], reference)

    def test_the_internal_refs_are_the_ones_the_release_script_rewrites(self) -> None:
        internal = [uses(s) for _, s in all_steps() if uses(s).startswith("cgf-platform/")]

        self.assertTrue(internal)
        for reference in internal:
            with self.subTest(reference):
                self.assertRegex(reference, OWN_REF)
        # A ref that is not alone at the end of its line is reported as stale by `--check`.
        for line in read_text(NAME).splitlines():
            if "cgf-platform/shared-workflows/.github" in line:
                with self.subTest(line.strip()):
                    self.assertRegex(line.strip(), r"^(?:- )?uses: \S+@v\d+\.\d+\.\d+$|^#")


class OrderTest(unittest.TestCase):
    def test_order_verify_rescan_gate_then_tag_then_release(self) -> None:
        verify = position(CHECK, "verify")
        scan = position(CHECK, "scan")
        gate = position(CHECK, "gate")
        keep_sbom = position(CHECK, "sbom")
        tag = position(RELEASE, "tag-image")
        cut = position(RELEASE, "github-release")

        self.assertLess(verify, scan)
        self.assertLess(scan, gate)
        self.assertLess(gate, keep_sbom)
        self.assertLess(tag, cut)
        self.assertEqual("check", job(RELEASE)["needs"])

    def test_the_digest_is_known_and_the_tag_checked_before_anything_is_verified(self) -> None:
        digest = position(CHECK, "digest")

        self.assertLess(position(CHECK, "commit"), digest)
        self.assertLess(digest, position(CHECK, "tag-free"))
        self.assertLess(position(CHECK, "tag-free"), position(CHECK, "verify"))

    def test_the_version_is_new_and_above_every_published_release(self) -> None:
        version = step(CHECK, "version")

        self.assertTrue(uses(version).startswith("cgf-platform/shared-workflows/.github/actions/validate-release-version@"))
        self.assertEqual(
            {"version": "${{ inputs.version }}", "github-token": "${{ github.token }}", "order": "ascending"},
            version["with"],
        )

    def test_the_version_and_the_image_are_checked_before_the_registry_is_touched(self) -> None:
        login = next(i for i, s in enumerate(steps(CHECK)) if uses(s).startswith("docker/login-action@"))

        self.assertLess(position(CHECK, "image"), login)
        self.assertLess(position(CHECK, "version"), login)
        self.assertLess(0, position(CHECK, "image"), "the ref check is the first step")
        self.assertLess(login, position(CHECK, "commit"))

    def test_scan_and_gate_have_no_condition_and_cannot_fail_silently(self) -> None:
        for step_id in ("verify", "exceptions", "scan", "gate"):
            with self.subTest(step_id):
                self.assertNotIn("if", step(CHECK, step_id))
                self.assertNotIn("continue-on-error", step(CHECK, step_id))

    def test_the_digest_that_is_verified_scanned_and_gated_is_the_one_that_is_tagged(self) -> None:
        by_digest = "${{ steps.image.outputs.image }}@${{ steps.digest.outputs.digest }}"

        self.assertEqual(by_digest, step(CHECK, "verify")["with"]["image"])
        self.assertEqual(by_digest, step(CHECK, "scan")["with"]["image"])
        self.assertEqual("${{ steps.digest.outputs.digest }}", workflow()["jobs"][CHECK]["outputs"]["digest"])
        self.assertEqual("${{ needs.check.outputs.digest }}", job(RELEASE)["env"]["DIGEST"])
        self.assertEqual("${{ needs.check.outputs.image }}", job(RELEASE)["env"]["IMAGE"])
        self.assertEqual("${{ needs.check.outputs.tag }}", job(RELEASE)["env"]["TAG"])
        self.assertEqual("${{ needs.check.outputs.commit }}", job(RELEASE)["env"]["COMMIT"])

    def test_the_gate_reads_the_rescan_and_blocks_at_high_for_fixable_findings_only(self) -> None:
        scan, gate = step(CHECK, "scan")["with"], step(CHECK, "gate")["with"]

        self.assertEqual("${{ steps.scan.outputs.sarif }}", gate["sarif-file"])
        self.assertIs(True, scan["only-fixed"])
        self.assertIs(False, scan["fail-build"])
        self.assertEqual("sarif", scan["output-format"])
        self.assertEqual("${{ env.SEVERITY_CUTOFF }}", scan["severity-cutoff"])
        self.assertEqual("${{ env.SEVERITY_CUTOFF }}", gate["severity-cutoff"])
        self.assertEqual("high", job(CHECK)["env"]["SEVERITY_CUTOFF"])
        self.assertEqual("${{ steps.exceptions.outputs.file }}", gate["exceptions-file"])

    def test_the_rescan_and_the_gate_are_the_ones_the_publish_workflows_use(self) -> None:
        publish_scan = [
            uses(s) for s in read(PUBLISH_WORKFLOWS[0])["jobs"]["build"]["steps"] if "scan-action" in uses(s)
        ]

        self.assertEqual(publish_scan, [uses(step(CHECK, "scan"))])
        self.assertRegex(
            uses(step(CHECK, "gate")),
            r"^cgf-platform/shared-workflows/\.github/actions/vulnerability-gate@v\d+\.\d+\.\d+$",
        )

    def test_the_tag_is_checked_again_right_before_the_copy(self) -> None:
        # A tag created after `check` ran (by a person, or a run that is not this workflow's)
        # must stop the copy: the registry would move it silently.
        recheck = position(RELEASE, "tag-free")
        copy = position(RELEASE, "tag-image")
        login = next(i for i, s in enumerate(steps(RELEASE)) if uses(s).startswith("docker/login-action@"))

        self.assertEqual(copy - 1, recheck, "nothing may come between the re-check and the copy")
        self.assertLess(login, recheck, "the registry is read with the login of this job")
        self.assertNotIn("if", step(RELEASE, "tag-free"))
        self.assertNotIn("continue-on-error", step(RELEASE, "tag-free"))
        self.assertFalse(writes_to_registry(step(RELEASE, "tag-free")))

    def test_the_recheck_is_the_check_and_says_the_same(self) -> None:
        # Two copies of one script drift; one test keeps them one.
        self.assertEqual(step(CHECK, "tag-free")["run"], step(RELEASE, "tag-free")["run"])
        self.assertEqual(step(CHECK, "tag-free")["name"], step(RELEASE, "tag-free")["name"])
        self.assertEqual("${{ github.token }}", step(RELEASE, "tag-free")["env"]["GH_TOKEN"])
        self.assertEqual("${{ needs.check.outputs.image }}", job(RELEASE)["env"]["IMAGE"])
        self.assertEqual("${{ needs.check.outputs.tag }}", job(RELEASE)["env"]["TAG"])

    def test_the_exceptions_are_read_at_the_released_commit_not_at_the_head_of_main(self) -> None:
        env = step(CHECK, "exceptions")["env"]

        self.assertEqual("${{ steps.commit.outputs.commit }}", env["COMMIT"])
        self.assertEqual("${{ inputs.exceptions-file }}", env["EXCEPTIONS_FILE"])
        self.assertNotIn("GITHUB_SHA", step(CHECK, "exceptions")["run"])
        self.assertLess(position(CHECK, "commit"), position(CHECK, "exceptions"))

    def test_the_release_downloads_the_sbom_before_it_writes_anything(self) -> None:
        names = [uses(s) for s in steps(RELEASE)]
        download = next(i for i, name in enumerate(names) if name.startswith("actions/download-artifact@"))

        self.assertLess(download, position(RELEASE, "tag-image"))
        self.assertEqual(
            "${{ needs.check.outputs.sbom-artifact-id }}", steps(RELEASE)[download]["with"]["artifact-ids"]
        )

    def test_the_sbom_is_checked_before_the_registry_tag_is_copied(self) -> None:
        # The copy cannot be undone, so nothing that can still fail locally may come after it:
        # the downloaded file must be an SPDX document before the first write.
        check = position(RELEASE, "sbom-check")
        names = [uses(s) for s in steps(RELEASE)]
        download = next(i for i, name in enumerate(names) if name.startswith("actions/download-artifact@"))

        self.assertLess(download, check)
        self.assertLess(check, position(RELEASE, "tag-free"))
        self.assertLess(check, position(RELEASE, "tag-image"))
        self.assertLess(check, position(RELEASE, "github-release"))
        self.assertNotIn("if", step(RELEASE, "sbom-check"))
        self.assertNotIn("continue-on-error", step(RELEASE, "sbom-check"))
        self.assertFalse(writes_to_registry(step(RELEASE, "sbom-check")))

    def test_the_sbom_check_reads_the_file_that_the_release_will_attach(self) -> None:
        check = shell_code(step(RELEASE, "sbom-check")["run"])
        cut = shell_code(step(RELEASE, "github-release")["run"])

        self.assertIn('"$RUNNER_TEMP/sbom/sbom.spdx.json"', check)
        self.assertIn('"$RUNNER_TEMP/sbom/sbom.spdx.json"', cut)
        self.assertIn("""jq -e '(.spdxVersion // "") | startswith("SPDX-")'""", check)

    def test_the_sbom_artifact_is_kept_seven_days_and_named_for_the_run_and_its_attempt(self) -> None:
        keep = step(CHECK, "sbom")["with"]

        self.assertEqual(7, keep["retention-days"])
        self.assertEqual("error", keep["if-no-files-found"])
        self.assertIn("${{ github.run_attempt }}", keep["name"])
        self.assertEqual("${{ steps.sbom.outputs.artifact-id }}", job(CHECK)["outputs"]["sbom-artifact-id"])
        self.assertEqual(step(CHECK, "verify")["with"]["sbom-output"], keep["path"])

    def test_only_the_release_job_has_write_steps_and_the_tag_copy_comes_first(self) -> None:
        writers = [
            (job_id, s.get("id"))
            for job_id, s in all_steps()
            if writes_to_registry(s) or "gh release" in s.get("run", "")
        ]

        self.assertEqual([(RELEASE, "tag-image"), (RELEASE, "github-release")], writers)


class ScriptTest(unittest.TestCase):
    """The scripts of the two jobs, run for real with `gh` and `docker` faked."""

    def run_step(
        self,
        job_id: str,
        step_id: str,
        fakes: dict[str, str] | None = None,
        env: dict[str, str] | None = None,
        files: dict[str, str] | None = None,
    ) -> tuple[subprocess.CompletedProcess, dict[str, list[str]], Path]:
        """Run the step; return the result, the calls of each fake, and the temp directory."""
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        tmp = Path(directory.name)
        bin_dir = tmp / "bin"
        bin_dir.mkdir()
        calls = {command: tmp / f"{command}.calls" for command in (fakes or {})}
        for command, body in (fakes or {}).items():
            fake = bin_dir / command
            # One line per call, even when an argument (release notes) holds line breaks.
            fake.write_text(f'#!/bin/sh\nprintf "%s\\n" "$(printf "%s" "$*" | tr "\\n" " ")" >> {calls[command]}\n{body}\n')
            fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        for name, content in (files or {}).items():
            (tmp / name).parent.mkdir(parents=True, exist_ok=True)
            (tmp / name).write_text(content, encoding="utf-8")
        output = tmp / "output"
        full_env = {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "RUNNER_TEMP": str(tmp),
            "GITHUB_OUTPUT": str(output),
            "GITHUB_STEP_SUMMARY": str(tmp / "summary"),
            "GITHUB_REPOSITORY": REPOSITORY,
            "GITHUB_REPOSITORY_OWNER": "cgf-dsi",
            "GITHUB_SHA": SHA,
            "GITHUB_REF": "refs/heads/main",
            "GH_TOKEN": "token-that-must-not-be-printed",
            **(env or {}),
        }
        script = step(job_id, step_id)["run"]
        done = subprocess.run(
            ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", script],
            env=full_env, capture_output=True, text=True, timeout=60, check=False,
        )
        seen = {
            command: path.read_text().splitlines() if path.exists() else []
            for command, path in calls.items()
        }
        return done, seen, tmp

    @staticmethod
    def outputs(tmp: Path) -> dict[str, str]:
        path = tmp / "output"
        lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
        return dict(line.split("=", 1) for line in lines)

    # -- the first steps of `check` (the branch check is default-branch's, tested there) ----------

    def test_the_image_is_under_the_lower_case_owner_of_the_caller(self) -> None:
        done, _, tmp = self.run_step(
            CHECK, "image", env={"IMAGE_NAME": "batio-api", "GITHUB_REPOSITORY_OWNER": "CGF-DSI"}
        )

        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        self.assertEqual({"image": IMAGE}, self.outputs(tmp))

    def test_the_image_name_is_checked_against_the_package_name_rule_of_registry_cleanup(self) -> None:
        names = {
            "batio-api": True, "a": True, "a.b_c-d": True, "team/app": True, "a/b/c": True, "x1/y2.z3": True,
            "Batio": False, "batio api": False, "-x": False, "x-": False, "a--b": False, "a//b": False,
            "/a": False, "a/": False, "a/../b": False, "..": False, "a:b": False, "a@sha256:x": False,
            "a\nb": False, "": False, "a b/c": False, "$(id)": False, "a;b": False, "a/-b": False,
        }
        for name, accepted in names.items():
            with self.subTest(repr(name)):
                done, _, tmp = self.run_step(
                    CHECK, "image", env={"IMAGE_NAME": name}
                )

                self.assertEqual(accepted, done.returncode == 0, done.stdout + done.stderr)
                self.assertEqual(accepted, bool(cleanup.PACKAGE_NAME.fullmatch(name)))
                if accepted:
                    self.assertEqual({"image": f"ghcr.io/cgf-dsi/{name}"}, self.outputs(tmp))
                else:
                    self.assertRegex(done.stdout, r"::error title=Bad image name::")
                    self.assertEqual({}, self.outputs(tmp))

    # -- reading the digest ---------------------------------------------------------------------

    def read_digest(self, docker: str):
        return self.run_step(
            CHECK, "digest", {"docker": docker}, {"IMAGE": IMAGE, "COMMIT": SHA}
        )

    def test_the_digest_is_read_from_the_registry_for_the_commit_that_will_be_released(self) -> None:
        manifest = json.dumps({"mediaType": "application/vnd.oci.image.manifest.v1+json", "digest": DIGEST})
        done, calls, tmp = self.read_digest(f"echo '{manifest}'")

        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        self.assertEqual([f"buildx imagetools inspect {IMAGE}:main-{SHA} --format {{{{json .Manifest}}}}"], calls["docker"])
        self.assertEqual({"digest": DIGEST}, self.outputs(tmp))

    def test_what_the_registry_said_is_in_the_error_so_an_outage_is_not_read_as_never_published(self) -> None:
        # Still fail-closed: the job stops either way. But "never published" and "the registry
        # refused us" are different problems, and the one who reads the log needs to tell them apart.
        cases = {
            "not authorised": f"ERROR: failed to authorize: {IMAGE}:main-{SHA}: 401 Unauthorized",
            "not found": f"ERROR: {IMAGE}:main-{SHA}: not found",
            "unreachable": "ERROR: failed to do request: Head https://ghcr.io/v2/: dial tcp: connection refused",
        }
        for case, stderr in cases.items():
            with self.subTest(case):
                done, _, tmp = self.read_digest(f"echo '{stderr}' >&2; exit 1")

                self.assertEqual(1, done.returncode)
                self.assertRegex(done.stdout, r"::error title=No image::[^\n]*" + re.escape(stderr))
                self.assertEqual({}, self.outputs(tmp))

    def test_a_registry_error_over_several_lines_stays_on_one_annotation_line(self) -> None:
        done, _, _ = self.read_digest("printf 'first line\\nsecond line\\n' >&2; exit 1")

        self.assertEqual(1, done.returncode)
        self.assertRegex(done.stdout, r"::error title=No image::[^\n]*first line second line")

    def test_the_error_still_names_the_image_when_the_registry_said_nothing(self) -> None:
        done, _, _ = self.read_digest("exit 1")

        self.assertEqual(1, done.returncode)
        self.assertRegex(done.stdout, r"::error title=No image::[^\n]*main-" + SHA)

    def test_an_image_that_cannot_be_read_or_has_no_digest_stops_the_job(self) -> None:
        cases = {
            "the registry refuses": "exit 1",
            "no digest in the manifest": "echo '{}'",
            "a digest of another algorithm": 'echo \'{"digest":"sha512:' + "a" * 64 + '"}\'',
            "a digest that is too short": 'echo \'{"digest":"sha256:abc"}\'',
            "not JSON": "echo 'unauthorized'",
        }
        for case, docker in cases.items():
            with self.subTest(case):
                done, _, tmp = self.read_digest(docker)

                self.assertEqual(1, done.returncode)
                self.assertRegex(done.stdout, r"::error title=No image::.*main-" + SHA)
                self.assertEqual({}, self.outputs(tmp))

    # -- an existing tag is refused -------------------------------------------------------------

    # The same script runs in `check` and again in `release`, right before the copy.
    TAG_FREE_JOBS = (CHECK, RELEASE)

    def tag_free(self, gh: str, docker: str, job_id: str = CHECK):
        return self.run_step(
            job_id, "tag-free", {"gh": gh, "docker": docker}, {"IMAGE": IMAGE, "TAG": TAG}
        )

    NO_TAG_IN_GIT = "echo ''"
    TAG_IN_GIT = f"echo refs/tags/{TAG}"
    NOT_FOUND = f'echo "ERROR: {IMAGE}:{TAG}: not found" >&2\nexit 1'

    def test_a_version_that_is_new_in_git_and_in_the_registry_goes_on(self) -> None:
        for job_id in self.TAG_FREE_JOBS:
            with self.subTest(job_id):
                done, calls, _ = self.tag_free(self.NO_TAG_IN_GIT, self.NOT_FOUND, job_id)

                self.assertEqual(0, done.returncode, done.stdout + done.stderr)
                self.assertEqual(
                    [f"api repos/{REPOSITORY}/git/matching-refs/tags/{TAG} --jq .[].ref"], calls["gh"]
                )
                self.assertEqual([f"buildx imagetools inspect {IMAGE}:{TAG}"], calls["docker"])

    def test_existing_tag_is_refused(self) -> None:
        # The tag in git, and the tag in the registry, each refuse on their own, in both jobs.
        for job_id in self.TAG_FREE_JOBS:
            with self.subTest(job_id, where="git"):
                done, calls, _ = self.tag_free(self.TAG_IN_GIT, self.NOT_FOUND, job_id)

                self.assertEqual(1, done.returncode)
                self.assertRegex(done.stdout, r"::error title=Tag exists::refs/tags/" + TAG)
                self.assertEqual([], calls["docker"], "the registry is not asked once git has refused")

            with self.subTest(job_id, where="registry"):
                done, _, _ = self.tag_free(self.NO_TAG_IN_GIT, "exit 0", job_id)

                self.assertEqual(1, done.returncode)
                self.assertRegex(done.stdout, r"::error title=Tag exists::" + re.escape(f"{IMAGE}:{TAG}"))

    def test_a_tag_that_only_starts_like_the_version_does_not_refuse_it(self) -> None:
        # matching-refs matches by prefix: v1.2.30 and v1.2.3-rc.1 are not v1.2.3.
        gh = f"printf 'refs/tags/{TAG}0\\nrefs/tags/{TAG}-rc.1\\nrefs/tags/x{TAG}\\n'"
        for job_id in self.TAG_FREE_JOBS:
            with self.subTest(job_id):
                done, _, _ = self.tag_free(gh, self.NOT_FOUND, job_id)

                self.assertEqual(0, done.returncode, done.stdout + done.stderr)

    def test_what_cannot_be_asked_is_not_read_as_a_tag_that_does_not_exist(self) -> None:
        cases = {
            "git lookup fails": ("exit 1", self.NOT_FOUND),
            "the registry is unreachable": (
                self.NO_TAG_IN_GIT, 'echo "ERROR: failed to do request: connection refused" >&2\nexit 1'
            ),
            "the registry denies access": (
                self.NO_TAG_IN_GIT, 'echo "ERROR: unauthorized: authentication required" >&2\nexit 1'
            ),
            "a message that only mentions not found": (
                self.NO_TAG_IN_GIT, 'echo "ERROR: lookup ghcr.io: not found in dns cache, retry later" >&2\nexit 1'
            ),
        }
        for job_id in self.TAG_FREE_JOBS:
            for case, (gh, docker) in cases.items():
                with self.subTest(job_id, case=case):
                    done, _, _ = self.tag_free(gh, docker, job_id)

                    self.assertNotEqual(0, done.returncode)

    # -- the exceptions file of the caller ------------------------------------------------------

    RELEASED = "2" * 40  # the released commit, which is not the commit that called the release
    EXCEPTIONS = [{"id": f"CVE-2026-{n:04d}", "owner": "porteur", "reason": "no fix upstream", "expires": "2027-03-01"} for n in range(5)]

    def exceptions(self, gh: str, response: str | None = None, path: str = ".github/vulnerability-exceptions.json"):
        files = {"response.json": response} if response is not None else None
        return self.run_step(
            CHECK, "exceptions", {"gh": gh},
            {"COMMIT": self.RELEASED, "EXCEPTIONS_FILE": path},
            files=files,
        )

    @staticmethod
    def contents_response(text: str, **fields: str) -> str:
        """What the contents API returns for a file: base64 wrapped in lines, as GitHub wraps it."""
        document = {
            "type": "file", "encoding": "base64",
            "content": base64.encodebytes(text.encode()).decode(), **fields,
        }
        return json.dumps(document)

    SERVE_RESPONSE = 'cat "$RUNNER_TEMP/response.json"'
    NOT_FOUND_ON_GITHUB = 'echo \'{"message":"Not Found"}\'\necho "gh: Not Found (HTTP 404)" >&2\nexit 1'

    def test_the_exceptions_file_is_read_through_the_api_at_the_released_commit(self) -> None:
        text = json.dumps(self.EXCEPTIONS, indent=2) + "\n"

        done, calls, tmp = self.exceptions(self.SERVE_RESPONSE, self.contents_response(text))

        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        self.assertEqual(
            [f"api repos/{REPOSITORY}/contents/.github/vulnerability-exceptions.json?ref={self.RELEASED}"],
            calls["gh"],
        )
        self.assertNotIn(SHA, " ".join(calls["gh"]), "the commit that called the release is not the ref")
        written = self.outputs(tmp)["file"]
        self.assertEqual(str(tmp / "vulnerability-exceptions.json"), written)
        self.assertEqual(text, Path(written).read_text(), "decoded, line breaks of the base64 included")

    def test_the_path_is_the_input_and_no_other_file_is_read(self) -> None:
        text = "[]\n"

        done, calls, tmp = self.exceptions(
            self.SERVE_RESPONSE, self.contents_response(text), path="config/security/exceptions-2026.json"
        )

        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        self.assertEqual(
            [f"api repos/{REPOSITORY}/contents/config/security/exceptions-2026.json?ref={self.RELEASED}"],
            calls["gh"],
        )
        self.assertEqual(text, Path(self.outputs(tmp)["file"]).read_text())

    def test_a_missing_exceptions_file_means_no_exceptions_and_the_gate_gets_an_empty_path(self) -> None:
        done, calls, tmp = self.exceptions(self.NOT_FOUND_ON_GITHUB)

        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        self.assertEqual({"file": ""}, self.outputs(tmp))
        self.assertEqual(1, len(calls["gh"]))
        self.assertFalse((tmp / "vulnerability-exceptions.json").exists())

    def test_any_other_api_error_fails_the_step_and_never_means_no_exceptions(self) -> None:
        cases = {
            "server error": 'echo "gh: Server Error (HTTP 500)" >&2',
            "bad gateway": 'echo "gh: Bad Gateway (HTTP 502)" >&2',
            "rate limited": 'echo "gh: API rate limit exceeded (HTTP 403)" >&2',
            "bad credentials": 'echo "gh: Bad credentials (HTTP 401)" >&2',
            "the API is unreachable": 'echo "error connecting to api.github.com" >&2',
            "a 404 that is only a word of the message": 'echo "gh: could not resolve 404.example.com (HTTP 502)" >&2',
            "no message at all": "true",
        }
        for case, stderr in cases.items():
            with self.subTest(case):
                done, _, tmp = self.exceptions(f"{stderr}\nexit 1")

                self.assertEqual(1, done.returncode)
                self.assertRegex(done.stdout, r"::error title=Exceptions unreadable::")
                self.assertEqual({}, self.outputs(tmp), "no output: the gate does not run on a guess")

    def test_what_is_not_a_file_of_base64_fails_the_step(self) -> None:
        cases = {
            "a directory (a list)": json.dumps([{"type": "file", "name": "a.json"}]),
            "a submodule": json.dumps({"type": "submodule"}),
            "a symlink": json.dumps({"type": "symlink", "target": "x"}),
            "another encoding": json.dumps({"type": "file", "encoding": "none", "content": ""}),
            "not JSON": "<html>login</html>",
            "content that is not base64": json.dumps({"type": "file", "encoding": "base64", "content": "!!not base64!!"}),
        }
        for case, response in cases.items():
            with self.subTest(case):
                done, _, tmp = self.exceptions(self.SERVE_RESPONSE, response)

                self.assertEqual(1, done.returncode, done.stdout + done.stderr)
                self.assertEqual({}, self.outputs(tmp))

    def test_a_path_that_could_leave_the_file_or_change_the_request_is_refused_before_any_call(self) -> None:
        paths = [
            "", "/etc/passwd", "../x.json", "a/../b.json", "a/./b.json", "./a.json", "a//b.json", "a/",
            "a.json?ref=main", "a.json#x", "a b.json", "a\nb.json", "$(id).json", "a;b.json", "a%2e%2e/b.json",
        ]
        for path in paths:
            with self.subTest(repr(path)):
                done, calls, tmp = self.exceptions(self.SERVE_RESPONSE, "{}", path=path)

                self.assertEqual(1, done.returncode, done.stdout + done.stderr)
                self.assertRegex(done.stdout, r"::error title=Bad exceptions path::")
                self.assertEqual([], calls["gh"])
                self.assertEqual({}, self.outputs(tmp))

    # -- the SBOM, before anything is written ---------------------------------------------------

    def check_sbom(self, content: str | None):
        files = {} if content is None else {"sbom/sbom.spdx.json": content}
        return self.run_step(RELEASE, "sbom-check", files=files)

    def test_an_spdx_document_goes_on(self) -> None:
        for version in ("SPDX-2.2", "SPDX-2.3", "SPDX-3.0"):
            with self.subTest(version):
                done, _, _ = self.check_sbom(json.dumps({"spdxVersion": version, "packages": []}))

                self.assertEqual(0, done.returncode, done.stdout + done.stderr)
                self.assertNotIn("::error", done.stdout)

    def test_a_missing_empty_or_foreign_sbom_stops_the_job_with_an_error_before_anything_is_written(self) -> None:
        cases = {
            "missing": None,
            "empty": "",
            "not JSON": "this is not json",
            "an empty object": "{}",
            "no spdxVersion": '{"packages": []}',
            "a null spdxVersion": '{"spdxVersion": null}',
            "a CycloneDX document": '{"bomFormat": "CycloneDX", "specVersion": "1.5"}',
            "another version prefix": '{"spdxVersion": "XSPDX-2.3"}',
            "a lower-case prefix": '{"spdxVersion": "spdx-2.3"}',
            "a version that is not text": '{"spdxVersion": 2.3}',
            "a list": '[{"spdxVersion": "SPDX-2.3"}]',
            "a string": '"SPDX-2.3"',
        }
        for case, content in cases.items():
            with self.subTest(case):
                done, _, _ = self.check_sbom(content)

                self.assertEqual(1, done.returncode, done.stdout + done.stderr)
                self.assertRegex(done.stdout, r"::error title=[^:]*::[^\n]*SBOM")

    # -- the tag copy ---------------------------------------------------------------------------

    TAG_ENV = {"IMAGE": IMAGE, "DIGEST": DIGEST, "TAG": TAG, "COMMIT": SHA}

    def tag_image(self, docker: str):
        return self.run_step(RELEASE, "tag-image", {"docker": docker}, self.TAG_ENV)

    @staticmethod
    def registry(copy_gives: str, inspect_gives: str | None = None) -> str:
        """A fake docker: `imagetools create` copies, `imagetools inspect` reports `inspect_gives`."""
        reported = copy_gives if inspect_gives is None else inspect_gives
        return (
            'case "$3" in\n'
            "  create) exit 0 ;;\n"
            f'  inspect) echo \'{{"digest": "{reported}"}}\' ;;\n'
            "esac"
        )

    def test_tag_copy_never_rebuilds(self) -> None:
        # Registry-side only: one `imagetools create` from the digest, then a read of the tag.
        done, calls, _ = self.tag_image(self.registry(DIGEST))

        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        self.assertEqual(
            [
                f"buildx imagetools create --prefer-index=false --tag {IMAGE}:{TAG} {IMAGE}@{DIGEST}",
                f"buildx imagetools inspect {IMAGE}:{TAG} --format {{{{json .Manifest}}}}",
            ],
            calls["docker"],
        )

    def test_the_copy_is_made_of_the_digest_never_of_a_tag(self) -> None:
        script = shell_code(step(RELEASE, "tag-image")["run"])

        self.assertIn('"$IMAGE@$DIGEST"', script)
        self.assertNotRegex(script, r"main-|:main\b")
        # A single image manifest is wrapped in a new index, with another digest, unless told to copy it as it is.
        self.assertIn("--prefer-index=false", script)

    def test_a_tag_that_does_not_name_the_verified_digest_fails_the_job(self) -> None:
        for case, reported in {"another digest": OTHER_DIGEST, "none": ""}.items():
            with self.subTest(case):
                done, _, _ = self.tag_image(self.registry(DIGEST, reported))

                self.assertEqual(1, done.returncode)
                self.assertRegex(done.stdout, r"::error title=Tag mismatch::.*" + re.escape(DIGEST))

    def test_a_copy_that_fails_fails_the_job_before_the_release_is_cut(self) -> None:
        done, calls, _ = self.tag_image('case "$3" in create) exit 1 ;; esac')

        self.assertNotEqual(0, done.returncode)
        self.assertEqual(1, len(calls["docker"]), "the tag is not read back after a failed copy")

    # -- the GitHub Release ---------------------------------------------------------------------

    def cut_release(self, gh: str = "exit 0"):
        return self.run_step(
            RELEASE, "github-release", {"gh": gh}, self.TAG_ENV,
            files={"sbom/sbom.spdx.json": '{"spdxVersion": "SPDX-2.3"}'},
        )

    def test_the_release_targets_the_commit_and_attaches_the_sbom(self) -> None:
        # gh refuses an asset that is not a file at the time of the call.
        gh = 'for f in "$@"; do case "$f" in *.spdx.json*) [ -f "${f%%#*}" ] || exit 9 ;; esac; done'

        done, calls, tmp = self.cut_release(gh)

        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        self.assertEqual(1, len(calls["gh"]), calls["gh"])
        call = calls["gh"][0]
        self.assertTrue(call.startswith(f"release create {TAG} "), call)
        self.assertIn(f"{tmp}/batio-api-{TAG}.spdx.json#SBOM (SPDX JSON)", call)
        self.assertIn(f"--repo {REPOSITORY}", call)
        self.assertIn(f"--target {SHA}", call)
        self.assertIn(f"--title {TAG}", call)
        self.assertIn("--generate-notes", call)
        self.assertIn(f"{IMAGE}@{DIGEST}", call)
        self.assertEqual('{"spdxVersion": "SPDX-2.3"}', (tmp / f"batio-api-{TAG}.spdx.json").read_text())

    def test_a_release_that_cannot_be_cut_fails_the_job(self) -> None:
        done, _, _ = self.cut_release("exit 1")

        self.assertNotEqual(0, done.returncode)

    def test_a_missing_sbom_fails_before_gh_is_called(self) -> None:
        done, calls, _ = self.run_step(RELEASE, "github-release", {"gh": "exit 0"}, self.TAG_ENV)

        self.assertNotEqual(0, done.returncode)
        self.assertEqual([], calls["gh"])

    def test_the_release_script_only_creates_a_release(self) -> None:
        script = shell_code(step(RELEASE, "github-release")["run"])

        self.assertEqual(["gh release create"], re.findall(r"\bgh\s+\w+\s+\w+", script))
        self.assertNotRegex(script, r"--verify-tag|--draft|\brelease (?:edit|delete|upload)\b|-X\b")


class WorkflowsTest(unittest.TestCase):
    def test_it_is_the_only_workflow_that_tags_an_image_and_cuts_a_release_of_a_digest(self) -> None:
        holders = [
            path.name
            for path in sorted(WORKFLOWS.glob("*.yml"))
            if "imagetools create" in path.read_text(encoding="utf-8")
        ]

        self.assertEqual([NAME], holders)


if __name__ == "__main__":
    unittest.main()
