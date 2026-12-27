"""Tests for the exact-identity signature policy and the verify-signature action.

The publish workflows sign each pushed digest with cosign, keyless, and attest its SBOM. A
signature only means something against the identity that made it, and a pattern as loose as
"issued by GitHub" or "any repo of the organisation" lets any workflow sign an image that
passes. What is pinned here:
- the flags the policy hands to cosign: the certificate identity is the platform publish
  workflow at a release tag of the major, as one anchored regular expression; the issuer, the
  calling repository, the ref and the trigger are exact values, and nothing else;
- the policy refuses what could widen that identity: an image that is not a digest, a
  repository that is not `cgf-dsi/<name>`, `cgf-studio/<name>` or the platform's one image
  repository, `cgf-platform/keycloak-platform` (wildcards included), a
  workflow that does not publish, a major whose publish workflows do not sign;
- the action runs `cosign verify` and `cosign verify-attestation --type spdxjson` with those
  flags, each flag its own argument, and a refused input stops it before cosign runs; what
  the policy writes to stderr is for the error message only and never becomes a cosign
  argument;
- with `sbom-output` set, the action writes the SPDX document of the verified attestation
  there, only once both verifications passed, and never logs the attestation (tests/test_sbom.py
  has the reader's own);
- cosign is installed from one pinned installer at one pinned version in the publish workflows
  and in the action, and the identity text lives in policy.py alone.
The cosign calls are faked: what runs for real is the policy, its command line and the action's
script. The certificate checks themselves are cosign's.

The action and the workflows are parsed with Ruby's standard YAML library, through
yaml_helpers.py. Without `ruby` the tests fail; they never skip.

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

import test_sbom as sbom_tests
from yaml_helpers import REPO_ROOT, WORKFLOWS, read_repo_text, read_repo_yaml

ACTION_DIR = REPO_ROOT / ".github/actions/verify-signature"
POLICY_PATH = ACTION_DIR / "policy.py"
ACTION = ".github/actions/verify-signature/action.yml"
_spec = importlib.util.spec_from_file_location("policy", POLICY_PATH)
policy = importlib.util.module_from_spec(_spec)
sys.modules["policy"] = policy
_spec.loader.exec_module(policy)

ISSUER = "https://token.actions.githubusercontent.com"
DIGEST = "sha256:" + "a" * 64
IMAGE = f"ghcr.io/cgf-dsi/batio-api@{DIGEST}"
REPOSITORY = "cgf-dsi/batio-api"
SERVICE_PUBLISH = "service-publish"
DOCKER_PUBLISH = "docker-publish"
PUBLISH_WORKFLOW_FILES = ("service-publish.yml", "docker-publish.yml")
SAN_PREFIX = "https://github.com/cgf-platform/shared-workflows/.github/workflows/"
EXPECTED_SAN = (
    r"^https://github\.com/cgf-platform/shared-workflows/\.github/workflows/"
    r"service-publish\.yml@refs/tags/v5\.[0-9]+\.[0-9]+$"
)
IDENTITY_FLAGS = {
    "--certificate-identity-regexp",
    "--certificate-oidc-issuer",
    "--certificate-github-workflow-repository",
    "--certificate-github-workflow-ref",
    "--certificate-github-workflow-trigger",
}
INSTALLER = re.compile(r"sigstore/cosign-installer@([0-9a-f]{40}) # (v\d+\.\d+\.\d+)")
COSIGN_RELEASE = re.compile(r"cosign-release:\s*(v\d+\.\d+\.\d+)\s*$", re.MULTILINE)
IDENTITY_TEXT = "@refs/tags/v"
# The line above each `cosign-release` value, for the Renovate rule that bumps it (the same
# pattern as the builder digest of service-publish).
COSIGN_RENOVATE_HINT = "# renovate: datasource=github-releases depName=sigstore/cosign"


def flags_of(arguments: list[str]) -> dict[str, str]:
    """`--flag=value` arguments as {flag: value}; a flag given twice or without a value fails."""
    found: dict[str, str] = {}
    for argument in arguments:
        flag, separator, value = argument.partition("=")
        assert separator and value, f"{argument!r} is not --flag=value"
        assert flag not in found, f"{flag} is given twice"
        found[flag] = value
    return found


def args(
    image: str = IMAGE,
    repository: str = REPOSITORY,
    workflow: str = SERVICE_PUBLISH,
    major: int = 5,
    branch: str = "main",
) -> list[str]:
    return policy.verify_args(image, repository, workflow, major, branch)


def san_regexp(**overrides: object) -> re.Pattern[str]:
    return re.compile(flags_of(args(**overrides))["--certificate-identity-regexp"])


class PolicyTest(unittest.TestCase):
    def test_policy_exact_san(self) -> None:
        for workflow in (SERVICE_PUBLISH, DOCKER_PUBLISH):
            with self.subTest(workflow):
                found = flags_of(args(workflow=workflow))["--certificate-identity-regexp"]

                self.assertEqual(EXPECTED_SAN.replace(SERVICE_PUBLISH, workflow), found)

    def test_the_identity_matches_the_release_tags_of_the_major_and_nothing_else(self) -> None:
        identity = san_regexp()
        accepted = (
            SAN_PREFIX + "service-publish.yml@refs/tags/v5.0.0",
            SAN_PREFIX + "service-publish.yml@refs/tags/v5.12.345",
        )
        refused = {
            "a v4 release": SAN_PREFIX + "service-publish.yml@refs/tags/v4.1.0",
            "a v6 release": SAN_PREFIX + "service-publish.yml@refs/tags/v6.0.0",
            "a major that only starts with 5": SAN_PREFIX + "service-publish.yml@refs/tags/v50.0.0",
            "the major alone": SAN_PREFIX + "service-publish.yml@refs/tags/v5",
            "no patch": SAN_PREFIX + "service-publish.yml@refs/tags/v5.1",
            "a pre-release": SAN_PREFIX + "service-publish.yml@refs/tags/v5.0.0-rc.1",
            "text after the patch": SAN_PREFIX + "service-publish.yml@refs/tags/v5.0.0/x",
            "a branch": SAN_PREFIX + "service-publish.yml@refs/heads/main",
            "a commit": SAN_PREFIX + "service-publish.yml@" + "a" * 40,
            "the other publish workflow": SAN_PREFIX + "docker-publish.yml@refs/tags/v5.0.0",
            "a release workflow": SAN_PREFIX + "service-release.yml@refs/tags/v5.0.0",
            "another repository": "https://github.com/cgf-dsi/shared-workflows/.github/workflows/"
            "service-publish.yml@refs/tags/v5.0.0",
            "another organisation, same names": "https://github.com/evil/shared-workflows/.github/workflows/"
            "service-publish.yml@refs/tags/v5.0.0",
            "text before": "x" + SAN_PREFIX + "service-publish.yml@refs/tags/v5.0.0",
            "a trailing newline": SAN_PREFIX + "service-publish.yml@refs/tags/v5.0.0\n",
        }
        # fullmatch: cosign's Go regexp has no `$` before a final newline, Python's does.
        for subject in accepted:
            with self.subTest(accepted=subject):
                self.assertIsNotNone(identity.fullmatch(subject))
        for case, subject in refused.items():
            with self.subTest(refused=case):
                self.assertIsNone(identity.fullmatch(subject))

    def test_policy_pins_issuer_repo_ref_trigger(self) -> None:
        found = flags_of(args())

        self.assertEqual(IDENTITY_FLAGS, set(found))
        self.assertEqual(ISSUER, found["--certificate-oidc-issuer"])
        self.assertEqual(REPOSITORY, found["--certificate-github-workflow-repository"])
        self.assertEqual("refs/heads/main", found["--certificate-github-workflow-ref"])
        self.assertEqual("push", found["--certificate-github-workflow-trigger"])

    def test_the_ref_is_the_default_branch_given_main_or_master_and_main_unless_told(self) -> None:
        # The golden paths publish from the repository's default branch, whatever its name: the
        # identity stays exact, one branch for one repository.
        self.assertEqual("refs/heads/master", flags_of(args(branch="master"))["--certificate-github-workflow-ref"])
        self.assertEqual("refs/heads/main", flags_of(args(branch="main"))["--certificate-github-workflow-ref"])
        unnamed = policy.verify_args(IMAGE, REPOSITORY, SERVICE_PUBLISH, 5)
        self.assertEqual("refs/heads/main", flags_of(unnamed)["--certificate-github-workflow-ref"])

    def test_policy_rejects_a_branch_that_is_not_a_plain_branch_name(self) -> None:
        for branch in ("", "-x", "../main", "a/../b", ".hidden", "main\n", "ma in", "*", "main*", "refs/heads/main=x"):
            with self.subTest(repr(branch)):
                with self.assertRaisesRegex(ValueError, "branch"):
                    args(branch=branch)

    def test_the_repository_follows_the_image_that_is_verified(self) -> None:
        for repository in ("cgf-dsi/batio-api", "cgf-studio/some.app_2", "cgf-dsi/a-b", "cgf-platform/keycloak-platform"):
            with self.subTest(repository):
                found = flags_of(args(repository=repository))

                self.assertEqual(repository, found["--certificate-github-workflow-repository"])

    def test_the_policy_accepts_both_publish_workflows(self) -> None:
        for workflow in (SERVICE_PUBLISH, DOCKER_PUBLISH):
            with self.subTest(workflow):
                self.assertRegex(
                    SAN_PREFIX + f"{workflow}.yml@refs/tags/v5.0.0", san_regexp(workflow=workflow)
                )

    def test_policy_rejects_tag_image(self) -> None:
        refused = {
            "a tag": "ghcr.io/cgf-dsi/batio-api:main",
            "latest": "ghcr.io/cgf-dsi/batio-api:latest",
            "neither tag nor digest": "ghcr.io/cgf-dsi/batio-api",
            "a tag beside the digest": f"ghcr.io/cgf-dsi/batio-api:main@{DIGEST}",
            "a digest one hex digit short": f"ghcr.io/cgf-dsi/batio-api@sha256:{'a' * 63}",
            "a digest one hex digit long": f"ghcr.io/cgf-dsi/batio-api@sha256:{'a' * 65}",
            "an upper-case digest": f"ghcr.io/cgf-dsi/batio-api@sha256:{'A' * 64}",
            "a digest that is not hex": f"ghcr.io/cgf-dsi/batio-api@sha256:{'g' * 64}",
            "another algorithm": f"ghcr.io/cgf-dsi/batio-api@sha512:{'a' * 64}",
            "no name": f"@{DIGEST}",
            "no registry": f"batio-api@{DIGEST}",
            "an empty reference": "",
            "a name that starts like a flag": f"--key=x/y@{DIGEST}",
            "a space": f"ghcr.io/cgf-dsi/batio api@{DIGEST}",
            "a trailing newline": IMAGE + "\n",
            "a second reference": f"{IMAGE} {IMAGE}",
        }
        for case, image in refused.items():
            with self.subTest(case):
                with self.assertRaisesRegex(ValueError, r"image"):
                    args(image=image)

    def test_policy_accepts_a_digest_reference_on_a_registry_with_a_port(self) -> None:
        self.assertTrue(args(image=f"localhost:5000/cgf-dsi/batio-api@{DIGEST}"))

    def test_policy_rejects_wildcard_repository(self) -> None:
        refused = {
            "a wildcard repository": "cgf-dsi/*",
            "a wildcard inside the name": "cgf-dsi/batio-*",
            "a wildcard organisation": "*/batio-api",
            "a regular expression": "cgf-dsi/.*",
            "an alternation": "cgf-dsi/(a|b)",
            "no repository": "cgf-dsi",
            "an empty repository": "cgf-dsi/",
            "an empty name": "",
            "a nested path": "cgf-dsi/a/b",
            "another organisation": "other-org/batio-api",
            "the platform organisation": "cgf-platform/shared-workflows",
            "a name that only starts like the platform's one": "cgf-platform/keycloak-platform-evil",
            "the platform's one name in another case": "cgf-platform/Keycloak-platform",
            "an organisation that only starts like one": "cgf-dsi-evil/batio-api",
            "a space": "cgf-dsi/batio api",
            "a trailing newline": "cgf-dsi/batio-api\n",
            "a leading space": " cgf-dsi/batio-api",
        }
        for case, repository in refused.items():
            with self.subTest(case):
                with self.assertRaisesRegex(ValueError, r"repository"):
                    args(repository=repository)

    def test_policy_rejects_other_workflow(self) -> None:
        refused = (
            "service-release",
            "docker-release",
            "service-promote",
            "library-publish",
            "service-validate",
            "service-publish.yml",
            "../service-publish",
            "service-publish ",
            "service-publish\n",
            "service-publish|service-release",
            "*",
            ".*",
            "",
        )
        for workflow in refused:
            with self.subTest(workflow):
                with self.assertRaisesRegex(ValueError, r"workflow"):
                    args(workflow=workflow)

    def test_policy_rejects_major_4_identity(self) -> None:
        # v4 publish workflows never signed: no signature can have their identity.
        for major in (4, 3, 0, -5):
            with self.subTest(major):
                with self.assertRaisesRegex(ValueError, r"major"):
                    args(major=major)

    def test_policy_rejects_a_major_that_is_not_a_whole_number(self) -> None:
        for major in ("5", 5.0, None, True, "v5", "5.1"):
            with self.subTest(repr(major)):
                with self.assertRaisesRegex(ValueError, r"major"):
                    args(major=major)

    def test_a_later_major_changes_the_identity_and_only_it(self) -> None:
        identity = san_regexp(major=6)

        self.assertRegex(SAN_PREFIX + "service-publish.yml@refs/tags/v6.1.2", identity)
        self.assertNotRegex(SAN_PREFIX + "service-publish.yml@refs/tags/v5.1.2", identity)
        self.assertEqual(
            {flag: value for flag, value in flags_of(args()).items() if "identity" not in flag},
            {flag: value for flag, value in flags_of(args(major=6)).items() if "identity" not in flag},
        )

    def test_a_non_text_input_is_refused_not_crashed_on(self) -> None:
        for kwargs in ({"image": None}, {"repository": None}, {"workflow": None}, {"image": 5}):
            with self.subTest(kwargs):
                with self.assertRaises(ValueError):
                    args(**kwargs)


class CommandLineTest(unittest.TestCase):
    """The command line the action calls: inputs from the environment, flags one per line."""

    def run_cli(self, **env: str) -> subprocess.CompletedProcess:
        full_env = {
            "PATH": os.environ["PATH"],
            "IMAGE": IMAGE,
            "REPOSITORY": REPOSITORY,
            "PUBLISH_WORKFLOW": SERVICE_PUBLISH,
            "MAJOR": "5",
            "BRANCH": "main",
            **env,
        }
        return subprocess.run(
            [sys.executable, "-I", str(POLICY_PATH)],
            env=full_env, capture_output=True, text=True, timeout=60, check=False,
        )

    def test_it_prints_the_flags_one_per_line_and_nothing_else(self) -> None:
        done = self.run_cli()

        self.assertEqual(0, done.returncode)
        self.assertEqual(args(), done.stdout.splitlines())
        self.assertTrue(done.stdout.endswith("\n"))
        self.assertEqual("", done.stderr)

    def test_a_refused_input_prints_no_flag_and_names_what_was_refused(self) -> None:
        cases = {
            "IMAGE": ("ghcr.io/cgf-dsi/batio-api:main", r"image"),
            "REPOSITORY": ("cgf-dsi/*", r"repository"),
            "PUBLISH_WORKFLOW": ("service-release", r"workflow"),
            "MAJOR": ("4", r"major"),
            "BRANCH": ("../main", r"branch"),
        }
        for variable, (value, cause) in cases.items():
            with self.subTest(variable):
                done = self.run_cli(**{variable: value})

                self.assertEqual(1, done.returncode)
                self.assertEqual("", done.stdout)
                self.assertRegex(done.stderr, cause)
                self.assertIn(value, done.stderr)

    def test_the_branch_reaches_the_ref_flag(self) -> None:
        done = self.run_cli(BRANCH="master")

        self.assertEqual(0, done.returncode, done.stderr)
        self.assertEqual(args(branch="master"), done.stdout.splitlines())

    def test_a_major_that_is_not_digits_is_refused(self) -> None:
        for major in ("", "v5", "5.1", " 5", "-5", "five", "５"):
            with self.subTest(repr(major)):
                done = self.run_cli(MAJOR=major)

                self.assertEqual(1, done.returncode)
                self.assertEqual("", done.stdout)
                self.assertRegex(done.stderr, r"major")

    def test_an_input_that_is_missing_is_refused(self) -> None:
        for variable in ("IMAGE", "REPOSITORY", "PUBLISH_WORKFLOW", "MAJOR", "BRANCH"):
            with self.subTest(variable):
                env = {
                    "PATH": os.environ["PATH"], "IMAGE": IMAGE, "REPOSITORY": REPOSITORY,
                    "PUBLISH_WORKFLOW": SERVICE_PUBLISH, "MAJOR": "5", "BRANCH": "main",
                }
                del env[variable]

                done = subprocess.run(
                    [sys.executable, "-I", str(POLICY_PATH)],
                    env=env, capture_output=True, text=True, timeout=60, check=False,
                )

                self.assertEqual(1, done.returncode)
                self.assertEqual("", done.stdout)


class ActionTest(unittest.TestCase):
    """The action's script, run for real with `cosign` faked, against the real policy."""

    def steps(self) -> list[dict]:
        return read_repo_yaml(ACTION)["runs"]["steps"]

    def verify_step(self) -> dict:
        found = [step for step in self.steps() if step.get("id") == "verify"]
        assert len(found) == 1, f"expected one step with id verify, found {len(found)}"
        return found[0]

    def run_verify(
        self,
        cosign: str = "exit 0\n",
        attestation_output: str = "SBOM-PAYLOAD-THAT-MUST-NOT-BE-LOGGED\n",
        action_path: Path = ACTION_DIR,
        **env: str,
    ) -> tuple[subprocess.CompletedProcess, list[list[str]]]:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            bin_dir = tmp_path / "bin"
            bin_dir.mkdir()
            calls = tmp_path / "calls"
            printed = tmp_path / "attestation-output"
            printed.write_text(attestation_output, encoding="utf-8")
            fake = bin_dir / "cosign"
            fake.write_text(
                "#!/bin/sh\n"
                f'for argument in "$@"; do printf "%s\\t" "$argument" >> {calls}; done\n'
                f'printf "\\n" >> {calls}\n'
                f'case "$1" in verify-attestation) cat {printed};; esac\n'
                + cosign
            )
            fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
            full_env = {
                "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                "ACTION_PATH": str(action_path),
                "IMAGE": IMAGE,
                "REPOSITORY": REPOSITORY,
                "PUBLISH_WORKFLOW": SERVICE_PUBLISH,
                "MAJOR": "5",
                "BRANCH": "main",
                "SBOM_OUTPUT": "",
                **env,
            }
            done = subprocess.run(
                ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", self.verify_step()["run"]],
                env=full_env, capture_output=True, text=True, timeout=60, check=False,
            )
            lines = calls.read_text().splitlines() if calls.exists() else []
        return done, [line.rstrip("\t").split("\t") for line in lines]

    def test_the_inputs_are_the_four_the_policy_takes_and_the_optional_sbom_output(self) -> None:
        inputs = read_repo_yaml(ACTION)["inputs"]

        self.assertEqual({"image", "repository", "publish-workflow", "major", "branch", "sbom-output"}, set(inputs))
        for required in ("image", "repository", "publish-workflow"):
            self.assertIs(True, inputs[required]["required"])
            self.assertNotIn("default", inputs[required])
        # Which major: the one of the release, pinned by test_release_refs, since a literal here
        # would only repeat it (and once held the 5 that v6.0.0 shipped by mistake).
        self.assertRegex(str(inputs["major"]["default"]), r"^[0-9]+$")
        self.assertIs(False, inputs["major"]["required"])
        self.assertIs(False, inputs["branch"]["required"])
        self.assertEqual("main", inputs["branch"]["default"])
        self.assertIs(False, inputs["sbom-output"]["required"])
        self.assertEqual("", inputs["sbom-output"]["default"])

    def test_the_step_takes_its_inputs_from_the_environment_not_from_the_script_text(self) -> None:
        step = self.verify_step()

        self.assertEqual("bash", step["shell"])
        self.assertEqual(
            {
                "IMAGE": "${{ inputs.image }}",
                "REPOSITORY": "${{ inputs.repository }}",
                "PUBLISH_WORKFLOW": "${{ inputs.publish-workflow }}",
                "MAJOR": "${{ inputs.major }}",
                "BRANCH": "${{ inputs.branch }}",
                "SBOM_OUTPUT": "${{ inputs.sbom-output }}",
                "ACTION_PATH": "${{ github.action_path }}",
            },
            step["env"],
        )
        self.assertNotIn("${{", step["run"])

    def test_it_verifies_the_signature_then_the_sbom_attestation_with_the_policys_flags(self) -> None:
        done, calls = self.run_verify()

        self.assertEqual(0, done.returncode, done.stderr)
        self.assertEqual(
            [
                ["verify", *args(), IMAGE],
                ["verify-attestation", "--type", "spdxjson", *args(), IMAGE],
            ],
            calls,
        )

    def test_the_policy_decides_the_flags_for_the_workflow_and_repository_asked(self) -> None:
        done, calls = self.run_verify(
            PUBLISH_WORKFLOW=DOCKER_PUBLISH, REPOSITORY="cgf-studio/some-app", MAJOR="6"
        )

        self.assertEqual(0, done.returncode, done.stderr)
        self.assertEqual(
            ["verify", *args(repository="cgf-studio/some-app", workflow=DOCKER_PUBLISH, major=6), IMAGE],
            calls[0],
        )

    def test_the_attestation_payload_is_not_written_to_the_log(self) -> None:
        # verify-attestation prints the whole SBOM, which is megabytes.
        done, _ = self.run_verify()

        self.assertNotIn("SBOM-PAYLOAD", done.stdout)

    def test_a_refused_input_stops_the_step_before_cosign_runs(self) -> None:
        cases = {
            "a tag": {"IMAGE": "ghcr.io/cgf-dsi/batio-api:main"},
            "a wildcard repository": {"REPOSITORY": "cgf-dsi/*"},
            "another workflow": {"PUBLISH_WORKFLOW": "service-release"},
            "major 4": {"MAJOR": "4"},
        }
        for case, env in cases.items():
            with self.subTest(case):
                done, calls = self.run_verify(**env)

                self.assertNotEqual(0, done.returncode)
                self.assertEqual([], calls)
                self.assertRegex(done.stdout, r"::error title=Signature policy::")

    def test_a_signature_that_does_not_verify_fails_the_step_and_skips_the_attestation(self) -> None:
        done, calls = self.run_verify(cosign='[ "$1" = verify ] && exit 1\nexit 0\n')

        self.assertNotEqual(0, done.returncode)
        self.assertEqual(["verify"], [call[0] for call in calls])

    def test_an_attestation_that_does_not_verify_fails_the_step(self) -> None:
        done, calls = self.run_verify(cosign='[ "$1" = verify-attestation ] && exit 1\nexit 0\n')

        self.assertNotEqual(0, done.returncode)
        self.assertEqual(["verify", "verify-attestation"], [call[0] for call in calls])

    def fake_action_dir(self, policy_source: str) -> Path:
        """A copy of the action whose policy.py is `policy_source`; removed with the test."""
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        action_dir = Path(directory.name)
        (action_dir / "policy.py").write_text(policy_source, encoding="utf-8")
        (action_dir / "sbom.py").write_text((ACTION_DIR / "sbom.py").read_text(encoding="utf-8"), encoding="utf-8")
        return action_dir

    def test_what_the_policy_writes_to_stderr_is_never_a_cosign_argument(self) -> None:
        # A policy that succeeds may still talk on stderr (a deprecation warning, a debug line).
        policy = (
            "import sys\n"
            "print('a warning that must not reach cosign', file=sys.stderr)\n"
            "print('--certificate-oidc-issuer=https://issuer.example')\n"
        )

        done, calls = self.run_verify(action_path=self.fake_action_dir(policy))

        self.assertEqual(0, done.returncode, done.stderr)
        self.assertEqual(
            [
                ["verify", "--certificate-oidc-issuer=https://issuer.example", IMAGE],
                ["verify-attestation", "--type", "spdxjson", "--certificate-oidc-issuer=https://issuer.example", IMAGE],
            ],
            calls,
        )
        self.assertNotIn("a warning that must not reach cosign", done.stdout)

    def test_a_refusal_is_reported_from_the_policys_stderr_alone(self) -> None:
        policy = (
            "import sys\n"
            "print('flags that must not be reported')\n"
            "print('the policy refused this input', file=sys.stderr)\n"
            "sys.exit(1)\n"
        )

        done, calls = self.run_verify(action_path=self.fake_action_dir(policy))

        self.assertNotEqual(0, done.returncode)
        self.assertEqual([], calls)
        self.assertRegex(done.stdout, r"::error title=Signature policy::the policy refused this input\s*$")
        self.assertNotIn("flags that must not be reported", done.stdout)

    def run_with_sbom(self, attestation_output: str, cosign: str = "exit 0\n", sbom_name: str = "sbom.spdx.json"):
        """Run the step with `sbom-output` set; return the result, the cosign calls and the file's text."""
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / sbom_name
            done, calls = self.run_verify(
                cosign=cosign, attestation_output=attestation_output, SBOM_OUTPUT=str(target)
            )
            written = target.read_text(encoding="utf-8") if target.exists() else None
        return done, calls, written

    def test_without_sbom_output_nothing_is_written_and_the_attestation_is_dropped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            done, _ = self.run_verify(attestation_output=sbom_tests.attestation() + "\n", TMPDIR=tmp)

            leftovers = sorted(path.name for path in Path(tmp).iterdir())

        self.assertEqual(0, done.returncode, done.stderr)
        self.assertEqual("", done.stdout)
        self.assertEqual([], leftovers)

    def test_with_sbom_output_the_spdx_document_of_the_verified_attestation_is_written(self) -> None:
        done, calls, written = self.run_with_sbom(sbom_tests.attestation() + "\n")

        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        self.assertEqual(["verify", "verify-attestation"], [call[0] for call in calls])
        self.assertEqual(sbom_tests.DOCUMENT, json.loads(written))

    def test_the_sbom_comes_from_the_attestation_the_policys_flags_verified(self) -> None:
        # One verify-attestation call, with the policy's flags, whose output is what is read.
        _, calls, _ = self.run_with_sbom(sbom_tests.attestation())

        self.assertEqual(
            [["verify", *args(), IMAGE], ["verify-attestation", "--type", "spdxjson", *args(), IMAGE]], calls
        )

    def test_the_attestation_is_not_logged_when_the_sbom_is_written(self) -> None:
        done, _, _ = self.run_with_sbom(sbom_tests.attestation() + "\n")

        self.assertNotIn(sbom_tests.DOCUMENT["name"], done.stdout + done.stderr)
        self.assertNotIn("payload", done.stdout + done.stderr)

    def test_the_sbom_is_not_written_when_the_signature_does_not_verify(self) -> None:
        done, calls, written = self.run_with_sbom(
            sbom_tests.attestation(), cosign='[ "$1" = verify ] && exit 1\nexit 0\n'
        )

        self.assertNotEqual(0, done.returncode)
        self.assertEqual(["verify"], [call[0] for call in calls])
        self.assertIsNone(written)

    def test_the_sbom_is_not_written_when_the_attestation_does_not_verify(self) -> None:
        # cosign prints nothing it verified and exits non-zero; whatever it did print is not used.
        done, _, written = self.run_with_sbom(
            sbom_tests.attestation(), cosign='[ "$1" = verify-attestation ] && exit 1\nexit 0\n'
        )

        self.assertNotEqual(0, done.returncode)
        self.assertIsNone(written)

    def test_an_attestation_without_an_spdx_document_fails_the_step_and_writes_nothing(self) -> None:
        done, _, written = self.run_with_sbom("verification passed, nothing to print\n")

        self.assertNotEqual(0, done.returncode)
        self.assertRegex(done.stdout, r"::error title=SBOM attestation::")
        self.assertIsNone(written)

    def test_a_sbom_output_that_cannot_be_written_fails_the_step(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            done, _ = self.run_verify(
                attestation_output=sbom_tests.attestation(),
                SBOM_OUTPUT=str(Path(tmp) / "missing" / "sbom.spdx.json"),
            )

        self.assertNotEqual(0, done.returncode)
        self.assertRegex(done.stdout, r"::error title=SBOM attestation::")

    def test_a_refused_input_writes_no_sbom(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "sbom.spdx.json"

            done, calls = self.run_verify(
                attestation_output=sbom_tests.attestation(), SBOM_OUTPUT=str(target), MAJOR="4"
            )

            self.assertNotEqual(0, done.returncode)
            self.assertEqual([], calls)
            self.assertFalse(target.exists())

    def test_the_flags_reach_cosign_as_an_array_never_as_a_word_split_string(self) -> None:
        script = self.verify_step()["run"]

        self.assertIn('"${flags[@]}"', script)
        self.assertNotRegex(script, r'(?<!")\$\{?flags\}?(?![\[\w])')
        self.assertIn("set -euo pipefail", script)


class PinsTest(unittest.TestCase):
    """One pinned installer, at one pinned cosign, wherever cosign is installed."""

    def sources(self) -> dict[str, str]:
        return {
            name: read_repo_text(f".github/workflows/{name}") for name in PUBLISH_WORKFLOW_FILES
        } | {ACTION: read_repo_text(ACTION)}

    def test_cosign_is_installed_by_the_installer_pinned_by_full_sha_with_its_version(self) -> None:
        pins = set()
        for name, text in self.sources().items():
            with self.subTest(name):
                self.assertEqual(1, text.count("sigstore/cosign-installer@"))
                found = INSTALLER.search(text)
                self.assertIsNotNone(found, "installer not pinned by a 40-hex SHA with a version comment")
                pins.add(found.groups())

        self.assertEqual(1, len(pins), f"the installer is pinned differently in different files: {pins}")

    def test_the_cosign_release_is_pinned_to_one_exact_version(self) -> None:
        releases = set()
        for name, text in self.sources().items():
            with self.subTest(name):
                found = COSIGN_RELEASE.findall(text)
                self.assertEqual(1, len(found), "expected one `cosign-release: vX.Y.Z` pin")
                releases.update(found)

        self.assertEqual(1, len(releases), f"cosign is pinned at different versions: {releases}")

    def test_each_cosign_release_carries_the_hint_renovate_reads(self) -> None:
        for name, text in self.sources().items():
            with self.subTest(name):
                lines = text.splitlines()
                pinned = [i for i, line in enumerate(lines) if line.strip().startswith("cosign-release:")]

                self.assertEqual(1, len(pinned))
                self.assertEqual(COSIGN_RENOVATE_HINT, lines[pinned[0] - 1].strip())

    def test_the_identity_text_lives_in_the_policy_alone(self) -> None:
        for name, text in self.sources().items():
            with self.subTest(name):
                self.assertNotIn(IDENTITY_TEXT, text)
        for path in sorted(WORKFLOWS.glob("*.yml")):
            with self.subTest(path.name):
                self.assertNotIn(IDENTITY_TEXT, path.read_text(encoding="utf-8"))
        self.assertIn("refs/tags/v", POLICY_PATH.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
