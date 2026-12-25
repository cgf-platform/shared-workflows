"""Tests for the validate path: what a pull request reaches holds no write scope.

A product repo calls `service-validate` from `pull_request`, granting `contents: read`,
`packages: read` and `actions: read`. On a fork pull request that is all there is, so a
nested job that asks for more fails at startup, and a job that asks for a write scope is
a hole in the path meant to have none. What is pinned here, on the parsed workflows, is:
- `service-validate` keeps its build job and also runs the workflow audit, passing the
  policy file through;
- every workflow in VALIDATE_PATH_WORKFLOWS, at workflow level and in every job, uses
  only the scopes `contents`, `packages` and `actions`, only at `read` or `none`;
- a reusable workflow called from that path is itself in the list, and asks for no more
  than the calling job grants.
No linter checks these: add `packages: write` to the audit job and actionlint and zizmor
stay green while every fork pull request starts failing.

The workflows are parsed with Ruby's standard YAML library, see yaml_helpers.py.

Run from the repo root:  python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import copy
import re
import unittest

from yaml_helpers import read

SERVICE_VALIDATE = "service-validate.yml"
APP_VALIDATE = "app-validate.yml"
WORKFLOW_AUDIT = "workflow-audit.yml"
# The workflows a pull request reaches. A new validate-path workflow is added here.
VALIDATE_PATH_WORKFLOWS = (SERVICE_VALIDATE, APP_VALIDATE, WORKFLOW_AUDIT)

ALLOWED_SCOPES = {"contents", "packages", "actions"}
ALLOWED_LEVELS = {"read", "none"}
LEVEL_RANK = {"none": 0, "read": 1, "write": 2}

OWN_WORKFLOW_BY_TAG = re.compile(
    r"^cgf-platform/shared-workflows/\.github/workflows/(?P<name>[a-z-]+\.yml)"
    r"@v\d+\.\d+\.\d+$"
)


def workflow_call_inputs(workflow: dict) -> dict:
    # Ruby's YAML reads the bare key `on` as the boolean true, which JSON spells "true".
    return (workflow.get("on") or workflow["true"])["workflow_call"]["inputs"]


def called_workflow_name(job: dict) -> str | None:
    """The file name of the reusable workflow of this repo that the job calls, if any."""
    match = OWN_WORKFLOW_BY_TAG.match(job.get("uses", ""))
    return match["name"] if match else None


def permission_problems(workflow: dict) -> list[str]:
    problems: list[str] = []

    def check(where: str, permissions: object) -> None:
        if not isinstance(permissions, dict):
            problems.append(f"{where}: permissions must list scopes, found {permissions!r}")
            return
        for scope, level in permissions.items():
            if scope not in ALLOWED_SCOPES:
                problems.append(f"{where}: scope {scope!r} is not allowed on a validate path")
            elif level not in ALLOWED_LEVELS:
                problems.append(f"{where}: {scope}: {level!r} is more than read")

    if "permissions" not in workflow:
        problems.append("workflow: no top-level permissions; state `permissions: {}`")
    else:
        check("workflow", workflow["permissions"])
    for job_id, job in workflow["jobs"].items():
        if "permissions" in job:
            check(f"job {job_id}", job["permissions"])
    return problems


def requested_permissions(workflow: dict) -> dict[str, str]:
    """The highest level each scope is asked at by any job of the workflow."""
    requested: dict[str, str] = {}
    for job in workflow["jobs"].values():
        for scope, level in job.get("permissions", {}).items():
            if LEVEL_RANK[level] >= LEVEL_RANK[requested.get(scope, "none")]:
                requested[scope] = level
    return requested


class ServiceValidateAuditTest(unittest.TestCase):
    def audit_jobs(self) -> dict[str, dict]:
        return {
            job_id: job
            for job_id, job in read(SERVICE_VALIDATE)["jobs"].items()
            if called_workflow_name(job) == WORKFLOW_AUDIT
        }

    def test_service_validate_calls_workflow_audit(self) -> None:
        jobs = self.audit_jobs()

        self.assertEqual(["workflow-audit"], list(jobs))

    def test_service_validate_keeps_its_build_job_beside_the_audit(self) -> None:
        jobs = read(SERVICE_VALIDATE)["jobs"]

        self.assertEqual({"validate", "workflow-audit"}, set(jobs))
        self.assertIn("steps", jobs["validate"])

    def test_the_policy_file_input_is_optional_and_empty_by_default(self) -> None:
        zizmor_config = workflow_call_inputs(read(SERVICE_VALIDATE))["zizmor-config"]

        self.assertEqual("string", zizmor_config["type"])
        self.assertIs(False, zizmor_config["required"])
        self.assertEqual("", zizmor_config["default"])

    def test_the_secret_scan_input_is_optional_and_on_by_default(self) -> None:
        secret_scan = workflow_call_inputs(read(SERVICE_VALIDATE))["secret-scan"]

        self.assertEqual("boolean", secret_scan["type"])
        self.assertIs(False, secret_scan["required"])
        self.assertIs(True, secret_scan["default"])

    def test_the_audit_job_gets_the_policy_file_and_only_what_it_needs(self) -> None:
        job = self.audit_jobs()["workflow-audit"]

        self.assertEqual(
            {
                "zizmor-config": "${{ inputs.zizmor-config }}",
                "secret-scan": "${{ inputs.secret-scan }}",
            },
            job["with"],
        )
        self.assertEqual({"contents": "read"}, job.get("permissions"))
        self.assertNotIn("secrets", job)


class ValidatePermissionsTest(unittest.TestCase):
    def test_validate_permissions_are_read_only(self) -> None:
        for name in VALIDATE_PATH_WORKFLOWS:
            with self.subTest(workflow=name):
                self.assertEqual([], permission_problems(read(name)))

    def test_a_workflow_called_from_the_validate_path_is_on_the_validate_path(self) -> None:
        for name in VALIDATE_PATH_WORKFLOWS:
            for job_id, job in read(name)["jobs"].items():
                called = called_workflow_name(job)
                if called is not None:
                    with self.subTest(workflow=name, job=job_id, calls=called):
                        self.assertIn(called, VALIDATE_PATH_WORKFLOWS)

    def test_a_called_workflow_asks_for_no_more_than_the_calling_job_grants(self) -> None:
        for name in VALIDATE_PATH_WORKFLOWS:
            for job_id, job in read(name)["jobs"].items():
                called = called_workflow_name(job)
                if called is None:
                    continue
                granted = job.get("permissions", {})
                for scope, level in requested_permissions(read(called)).items():
                    with self.subTest(workflow=name, job=job_id, calls=called, scope=scope):
                        self.assertGreaterEqual(
                            LEVEL_RANK[granted.get(scope, "none")], LEVEL_RANK[level]
                        )

    def test_the_check_rejects_what_it_exists_to_reject(self) -> None:
        def with_workflow_permissions(workflow: dict) -> None:
            workflow["permissions"] = {"contents": "read", "id-token": "write"}

        def with_job_write(workflow: dict) -> None:
            workflow["jobs"]["validate"]["permissions"]["packages"] = "write"

        def with_unlisted_scope(workflow: dict) -> None:
            workflow["jobs"]["validate"]["permissions"]["statuses"] = "read"

        def with_nested_write(workflow: dict) -> None:
            workflow["jobs"]["workflow-audit"]["permissions"]["contents"] = "write"

        def with_write_all(workflow: dict) -> None:
            workflow["permissions"] = "write-all"

        def without_default_deny(workflow: dict) -> None:
            del workflow["permissions"]

        for mutate in (
            with_workflow_permissions,
            with_job_write,
            with_unlisted_scope,
            with_nested_write,
            with_write_all,
            without_default_deny,
        ):
            workflow = copy.deepcopy(read(SERVICE_VALIDATE))
            mutate(workflow)
            with self.subTest(case=mutate.__name__):
                self.assertNotEqual([], permission_problems(workflow))

    def test_the_check_accepts_none_as_a_level(self) -> None:
        workflow = copy.deepcopy(read(SERVICE_VALIDATE))
        workflow["jobs"]["validate"]["permissions"]["actions"] = "none"

        self.assertEqual([], permission_problems(workflow))


if __name__ == "__main__":
    unittest.main()
