"""Tests for the workflow audit: the composite action, the reusable workflow, the policy.

`workflow-audit` runs actionlint (pinned by image digest) and zizmor (the action pinned by
commit SHA) over a repo's workflows and actions. It exists once here so that no product
repo keeps its own copy of the job. What is pinned, on the parsed files, is:
- both tools are pinned and each pin lives in one place, so a bump is one edit;
- an empty `zizmor-config` falls back to the policy that ships beside the action, and
  that policy hash-pins third-party actions;
- the reusable workflow holds no write scope, runs one job and hands the audit its inputs;
- this repo's own CI audits with the local copy of the action, not a released tag.
No test runs the tools: actionlint and zizmor run in CI on the files these tests describe.

The files are parsed with Ruby's standard YAML library, see yaml_helpers.py.

Run from the repo root:  python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import re
import unittest

from yaml_helpers import REPO_ROOT, read, read_repo_text, read_repo_yaml

ACTION_DIR = ".github/actions/workflow-audit"
ACTION = f"{ACTION_DIR}/action.yml"
POLICY = f"{ACTION_DIR}/zizmor.yml"
OLD_POLICY = ".github/zizmor.yml"
WORKFLOW = "workflow-audit.yml"
CI = "ci.yml"

ACTIONLINT_IMAGE = re.compile(r"rhysd/actionlint@sha256:[0-9a-f]{64}")
ZIZMOR_ACTION = re.compile(r"zizmorcore/zizmor-action@[0-9a-f]{40}")
ZIZMOR_ACTION_WITH_VERSION_COMMENT = re.compile(
    r"zizmorcore/zizmor-action@[0-9a-f]{40} # v\d+\.\d+\.\d+"
)
FULL_SHA_PIN = re.compile(r"@[0-9a-f]{40}$")
OWN_ACTION_BY_TAG = re.compile(
    r"^cgf-platform/shared-workflows/\.github/actions/workflow-audit@v\d+\.\d+\.\d+$"
)
LOCAL_ACTION = "./.github/actions/workflow-audit"
# An empty `zizmor-config` is falsy, so the policy beside the action is the fallback.
DEFAULT_POLICY_EXPRESSION = re.compile(
    r"^\$\{\{\s*inputs\.zizmor-config\s*\|\|\s*"
    r"format\('\{0\}/zizmor\.yml',\s*github\.action_path\)\s*\}\}$"
)


def steps(job: dict) -> list[dict]:
    return job["steps"]


def trigger(workflow: dict) -> dict:
    # Ruby's YAML reads the bare key `on` as the boolean true, which JSON spells "true".
    return workflow.get("on") or workflow["true"]


def only_job(workflow: dict) -> dict:
    jobs = workflow["jobs"]
    assert len(jobs) == 1, f"expected one job, found {sorted(jobs)}"
    return next(iter(jobs.values()))


def step_running(action: dict, tool: str) -> dict:
    matching = [s for s in steps(action["runs"]) if tool in s.get("run", "")]
    assert len(matching) == 1, f"expected one step running {tool}, found {len(matching)}"
    return matching[0]


def zizmor_step() -> dict:
    matching = [
        s for s in steps(read_repo_yaml(ACTION)["runs"]) if "zizmor-action" in s.get("uses", "")
    ]
    assert len(matching) == 1, f"expected one zizmor step, found {len(matching)}"
    return matching[0]


def repo_yaml_files() -> list[str]:
    return sorted(
        str(path.relative_to(REPO_ROOT))
        for path in (REPO_ROOT / ".github").rglob("*.yml")
    )


class ActionTest(unittest.TestCase):
    def test_actionlint_pinned_by_digest(self) -> None:
        command = step_running(read_repo_yaml(ACTION), "actionlint")["run"]

        self.assertRegex(command, ACTIONLINT_IMAGE)

    def test_actionlint_runs_over_the_callers_checkout(self) -> None:
        command = step_running(read_repo_yaml(ACTION), "actionlint")["run"]

        self.assertIn('-v "$PWD:/repo" -w /repo', command)

    def test_zizmor_action_pinned_by_sha(self) -> None:
        text = read_repo_text(ACTION)

        self.assertEqual(1, len(ZIZMOR_ACTION.findall(text)))
        self.assertRegex(text, ZIZMOR_ACTION_WITH_VERSION_COMMENT)
        self.assertRegex(zizmor_step()["uses"], ZIZMOR_ACTION)

    def test_every_third_party_action_is_pinned_by_full_sha(self) -> None:
        for step in steps(read_repo_yaml(ACTION)["runs"]):
            if "uses" in step:
                with self.subTest(uses=step["uses"]):
                    self.assertRegex(step["uses"], FULL_SHA_PIN)

    def test_zizmor_runs_offline_a_fixed_version_and_annotates(self) -> None:
        with_ = zizmor_step()["with"]

        self.assertEqual("1.31.1", with_["version"])
        self.assertIs(False, with_["online-audits"])
        self.assertIs(False, with_["advanced-security"])
        self.assertIs(True, with_["annotations"])

    def test_zizmor_collects_what_the_caller_asked_for(self) -> None:
        action = read_repo_yaml(ACTION)

        self.assertEqual("${{ inputs.collect }}", zizmor_step()["with"]["collect"])
        self.assertEqual("default", action["inputs"]["collect"]["default"])

    def test_zizmor_still_runs_when_actionlint_failed_so_one_run_reports_both(self) -> None:
        step = zizmor_step()

        self.assertEqual("${{ !cancelled() }}", step.get("if"))
        self.assertNotIn("continue-on-error", step)

    def test_each_tool_is_pinned_in_one_place(self) -> None:
        for pattern in (ACTIONLINT_IMAGE, ZIZMOR_ACTION):
            holders = [
                path for path in repo_yaml_files() if pattern.search(read_repo_text(path))
            ]
            with self.subTest(tool=pattern.pattern):
                self.assertEqual([ACTION], holders)

    def test_default_policy_used_when_input_empty(self) -> None:
        action = read_repo_yaml(ACTION)

        self.assertEqual("", action["inputs"]["zizmor-config"]["default"])
        self.assertRegex(zizmor_step()["with"]["config"], DEFAULT_POLICY_EXPRESSION)
        self.assertTrue((REPO_ROOT / ACTION_DIR / "zizmor.yml").is_file())


class DefaultPolicyTest(unittest.TestCase):
    def test_default_policy_hash_pins_third_party(self) -> None:
        policies = read_repo_yaml(POLICY)["rules"]["unpinned-uses"]["config"]["policies"]

        self.assertEqual(
            {"*": "hash-pin", "cgf-platform/shared-workflows/*": "ref-pin"}, policies
        )

    def test_policy_moved_with_the_action(self) -> None:
        self.assertFalse((REPO_ROOT / OLD_POLICY).exists())


class WorkflowTest(unittest.TestCase):
    def test_workflow_has_no_write_permission(self) -> None:
        workflow = read(WORKFLOW)

        self.assertEqual({}, workflow["permissions"])
        self.assertEqual({"contents": "read"}, only_job(workflow)["permissions"])

    def test_workflow_is_reusable_and_only_reusable(self) -> None:
        self.assertEqual(["workflow_call"], list(trigger(read(WORKFLOW))))

    def test_inputs_are_optional_strings_with_the_documented_defaults(self) -> None:
        inputs = trigger(read(WORKFLOW))["workflow_call"]["inputs"]

        self.assertEqual({"zizmor-config", "collect"}, set(inputs))
        for name, default in (("zizmor-config", ""), ("collect", "default")):
            with self.subTest(input=name):
                self.assertEqual("string", inputs[name]["type"])
                self.assertIs(False, inputs[name]["required"])
                self.assertEqual(default, inputs[name]["default"])

    def test_one_bounded_job_checks_out_then_audits_with_the_action_by_tag(self) -> None:
        job = only_job(read(WORKFLOW))
        checkout, audit = steps(job)

        self.assertEqual(10, job["timeout-minutes"])
        self.assertRegex(checkout["uses"], r"^actions/checkout@[0-9a-f]{40}$")
        self.assertIs(False, checkout["with"]["persist-credentials"])
        self.assertRegex(audit["uses"], OWN_ACTION_BY_TAG)

    def test_inputs_reach_the_action_unchanged(self) -> None:
        audit = steps(only_job(read(WORKFLOW)))[-1]

        self.assertEqual(
            {
                "zizmor-config": "${{ inputs.zizmor-config }}",
                "collect": "${{ inputs.collect }}",
            },
            audit["with"],
        )


class CiDogfoodTest(unittest.TestCase):
    def audit_job(self) -> dict:
        jobs = [
            job
            for job in read(CI)["jobs"].values()
            if any(step.get("uses") == LOCAL_ACTION for step in steps(job))
        ]
        self.assertEqual(1, len(jobs), "expected one job that uses the local action")
        return jobs[0]

    def test_ci_audits_with_the_local_action_after_its_own_checkout(self) -> None:
        job = self.audit_job()
        checkout, audit = steps(job)

        self.assertRegex(checkout["uses"], r"^actions/checkout@[0-9a-f]{40}$")
        self.assertIs(False, checkout["with"]["persist-credentials"])
        self.assertEqual({"collect": "all"}, audit["with"])
        self.assertEqual({"contents": "read"}, job["permissions"])

    def test_ci_keeps_no_copy_of_the_tools_or_the_old_policy_path(self) -> None:
        text = read_repo_text(".github/workflows/ci.yml")

        for needle in ("rhysd/actionlint", "zizmorcore/zizmor-action", OLD_POLICY):
            with self.subTest(needle=needle):
                self.assertNotIn(needle, text)


if __name__ == "__main__":
    unittest.main()
