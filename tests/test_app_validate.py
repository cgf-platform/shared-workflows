"""Tests for app-validate: the pull-request stage of a Dockerfile app.

app-validate does what docker-publish does on `main`, without the push, so a vulnerable
image fails in the pull request and not after the merge. It has four jobs: `verify` (the
caller's verify command, plus a CycloneDX SBOM when a Node version is given), `changes`
(does the pull request touch what the image is built from), `image` (build, check, scan,
gate) and `workflow-audit`. What is pinned here, on the parsed workflow, is:
- the image job runs on every event but a pull request (the weekly schedule, a merge group,
  a manual run) whatever `changes` says, and without `image-paths` it always runs; only a
  pull request that touches no image path skips it;
- the image is built, recorded, checked, scanned and gated in that order, the scan and the
  gate carry no `if:`, and nothing writes to a registry: no push, no login, no
  `packages: write`;
- the image steps use the same pinned actions, and the same input names and defaults for
  the scan, as docker-publish;
- `verify` is skipped without a command, and the Node steps and the SBOM run only with a
  Node version;
- no input reaches a `run:` script by `${{ }}`: they go through `env:`;
- the `changes` script, run for real in a scratch git repository, matches the changed
  paths against one pattern per line and never skips the image by mistake (a blank line,
  an empty list or an invalid pattern).
No linter checks these: put an `if:` on the gate, or let a blank pattern line through, and
actionlint and zizmor stay green while an unscanned image merges.

Limits: the conditions are read by the small evaluator below, which knows the operators and
the status functions this workflow uses and refuses anything else; GitHub's own evaluator
is not run. The workflows are parsed with Ruby's standard YAML library, see yaml_helpers.py.

Run from the repo root:  python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import copy
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

from test_publish_order import writes_to_registry
from test_validate_paths import workflow_call_inputs
from yaml_helpers import read

APP_VALIDATE = "app-validate.yml"
DOCKER_PUBLISH = "docker-publish.yml"

SETUP_NODE = "actions/setup-node@"
BUILDX = "docker/setup-buildx-action@"
BUILD = "docker/build-push-action@"
SCAN = "anchore/scan-action@"
LOGIN = "docker/login-action@"
IMAGE_CHECK = "cgf-platform/shared-workflows/.github/actions/image-check@"
GATE = "cgf-platform/shared-workflows/.github/actions/vulnerability-gate@"
SCAN_REPORT_CHECK = "cgf-platform/shared-workflows/.github/actions/scan-report-check@"
UPLOAD_ARTIFACT = "actions/upload-artifact@"
CHECKOUT = "actions/checkout@"

EXPECTED_JOBS = {"verify", "changes", "image", "workflow-audit"}
SBOM_COMMAND = "npx @cyclonedx/cyclonedx-npm@4.2.1 --output-file sbom.json"


# -- the conditions ------------------------------------------------------------

_TOKEN = re.compile(r"\s*(?:(&&|\|\||==|!=|[()!])|'((?:[^']|'')*)'|([A-Za-z_][\w.-]*))")


def _tokens(text: str, condition: object) -> list[tuple[str, str]]:
    tokens: list[tuple[str, str]] = []
    position = 0
    while position < len(text):
        match = _TOKEN.match(text, position)
        if not match:
            raise ValueError(f"cannot read {text[position:]!r} in {condition!r}")
        if match[1] is not None:
            tokens.append(("op", match[1]))
        elif match[2] is not None:
            tokens.append(("string", match[2].replace("''", "'")))
        else:
            tokens.append(("name", match[3]))
        position = match.end()
    return tokens


def _text(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value).lower()


def evaluate(condition: object, context: dict, *, cancelled: bool = False) -> bool:
    """The value of a job's `if:` for a context: `&&`, `||`, `!`, `==`, `!=`, parentheses,
    string literals, dotted names (a missing one is the empty string, as in GitHub) and the
    status functions `cancelled()` and `always()`. Anything else raises."""
    text = str(condition).strip()
    if text.startswith("${{") and text.endswith("}}"):
        text = text[3:-2].strip()
    tokens = _tokens(text, condition)
    position = 0

    def peek() -> tuple[str | None, str | None]:
        return tokens[position] if position < len(tokens) else (None, None)

    def take() -> tuple[str | None, str | None]:
        nonlocal position
        token = peek()
        position += 1
        return token

    def accept(operator: str) -> bool:
        if peek() == ("op", operator):
            take()
            return True
        return False

    def expect(operator: str) -> None:
        if not accept(operator):
            raise ValueError(f"expected {operator!r} in {condition!r}")

    def lookup(name: str) -> object:
        value: object = context
        for part in name.split("."):
            value = value.get(part, "") if isinstance(value, dict) else ""
        return value

    def call(name: str) -> object:
        if name == "cancelled":
            return cancelled
        if name == "always":
            return True
        raise ValueError(f"unsupported function {name}() in {condition!r}")

    def primary() -> object:
        kind, value = take()
        if kind == "string":
            return value
        if kind == "op" and value == "(":
            inner = disjunction()
            expect(")")
            return inner
        if kind == "name":
            if accept("("):
                expect(")")
                return call(value)
            if value in ("true", "false"):
                return value == "true"
            return lookup(value)
        raise ValueError(f"unexpected {value!r} in {condition!r}")

    def negation() -> object:
        return (not negation()) if accept("!") else primary()

    def equality() -> object:
        left = negation()
        while peek() in (("op", "=="), ("op", "!=")):
            operator = take()[1]
            same = _text(left) == _text(negation())
            left = same if operator == "==" else not same
        return left

    def conjunction() -> object:
        value = equality()
        while accept("&&"):
            right = equality()
            value = right if value else value
        return value

    def disjunction() -> object:
        value = conjunction()
        while accept("||"):
            right = conjunction()
            value = value if value else right
        return value

    result = disjunction()
    if position != len(tokens):
        raise ValueError(f"unexpected {tokens[position][1]!r} in {condition!r}")
    return bool(result)


def context(
    event: str, *, verify_command: str = "", node_version: str = "", image_paths: str = "",
    changes_image: str = "",
) -> dict:
    """What a job's `if:` can read. `changes_image` is the `changes` job's output; empty
    when that job was skipped."""
    return {
        "github": {"event_name": event},
        "inputs": {
            "verify-command": verify_command,
            "node-version": node_version,
            "image-paths": image_paths,
            "image-check": "",
        },
        "needs": {"changes": {"outputs": {"image": changes_image}}},
    }


class ConditionEvaluatorTest(unittest.TestCase):
    """The evaluator is test code the other tests lean on: it must be right, and loud."""

    def test_it_reads_the_operators_the_workflow_uses(self) -> None:
        ctx = {"a": {"b": "x"}, "n": "", "flag": "true"}
        cases = {
            "${{ a.b == 'x' }}": True,
            "${{ a.b != 'x' }}": False,
            "${{ a.b == 'X' }}": True,
            "${{ n == '' }}": True,
            "${{ missing.name == '' }}": True,
            "${{ !cancelled() && (a.b == 'y' || flag == 'true') }}": True,
            "${{ !cancelled() && (a.b == 'y' || flag == 'false') }}": False,
            "${{ !(a.b == 'x') }}": False,
            "a.b == 'x'": True,
        }
        for condition, expected in cases.items():
            with self.subTest(condition=condition):
                self.assertIs(expected, evaluate(condition, ctx))

    def test_a_cancelled_run_is_not_not_cancelled(self) -> None:
        self.assertIs(False, evaluate("${{ !cancelled() }}", {}, cancelled=True))
        self.assertIs(True, evaluate("${{ !cancelled() }}", {}))

    def test_it_refuses_what_it_does_not_know(self) -> None:
        for condition in ("${{ success() }}", "${{ a ==  }}", "${{ a b }}", "${{ (a }}"):
            with self.subTest(condition=condition):
                with self.assertRaises(ValueError):
                    evaluate(condition, {})


# -- the workflow ----------------------------------------------------------------


def job(job_id: str) -> dict:
    return read(APP_VALIDATE)["jobs"][job_id]


def steps(job_id: str) -> list[dict]:
    return job(job_id)["steps"]


def uses(step: dict) -> str:
    return str(step.get("uses", ""))


def only(job_steps: list[dict], what: str, matches) -> dict:
    found = [step for step in job_steps if matches(step)]
    assert len(found) == 1, f"expected exactly one {what} step, found {len(found)}"
    return found[0]


def position(job_steps: list[dict], step: dict) -> int:
    return next(i for i, candidate in enumerate(job_steps) if candidate is step)


def uses_prefix(prefix: str):
    return lambda step: uses(step).startswith(prefix)


def step_with_id(step_id: str):
    return lambda step: step.get("id") == step_id


def code(script: str) -> str:
    """A shell script without its comment lines."""
    return "\n".join(
        line for line in script.splitlines() if not line.strip().startswith("#")
    )


class WorkflowShapeTest(unittest.TestCase):
    def test_the_jobs(self) -> None:
        self.assertEqual(EXPECTED_JOBS, set(read(APP_VALIDATE)["jobs"]))

    def test_the_inputs_default_to_nothing_to_run(self) -> None:
        inputs = workflow_call_inputs(read(APP_VALIDATE))

        for name in ("verify-command", "node-version", "image-check", "image-paths"):
            with self.subTest(name=name):
                self.assertEqual("string", inputs[name]["type"])
                self.assertIs(False, inputs[name]["required"])
                self.assertEqual("", inputs[name]["default"])

    def test_the_scan_inputs_are_docker_publishs(self) -> None:
        inputs = workflow_call_inputs(read(APP_VALIDATE))
        publish = workflow_call_inputs(read(DOCKER_PUBLISH))

        for name in ("severity-cutoff", "vulnerability-exceptions-file", "context"):
            with self.subTest(name=name):
                self.assertEqual(publish[name]["type"], inputs[name]["type"])
                self.assertEqual(publish[name]["default"], inputs[name]["default"])
        self.assertEqual("high", inputs["severity-cutoff"]["default"])
        self.assertEqual(
            ".github/vulnerability-exceptions.json",
            inputs["vulnerability-exceptions-file"]["default"],
        )

    def test_nothing_is_granted_beyond_reading_the_repo(self) -> None:
        workflow = read(APP_VALIDATE)

        self.assertEqual({}, workflow["permissions"])
        for job_id, one in workflow["jobs"].items():
            with self.subTest(job=job_id):
                self.assertEqual({"contents": "read"}, one["permissions"])

    def test_every_job_that_runs_on_a_runner_has_a_timeout(self) -> None:
        for job_id, one in read(APP_VALIDATE)["jobs"].items():
            if "runs-on" in one:
                with self.subTest(job=job_id):
                    self.assertIsInstance(one["timeout-minutes"], int)

    def test_every_checkout_keeps_the_token_out_of_git(self) -> None:
        for job_id in ("verify", "changes", "image"):
            checkouts = [s for s in steps(job_id) if uses(s).startswith(CHECKOUT)]
            with self.subTest(job=job_id):
                self.assertEqual(1, len(checkouts))
                self.assertIs(False, checkouts[0]["with"]["persist-credentials"])

    def test_no_input_reaches_a_script_by_interpolation(self) -> None:
        for job_id, one in read(APP_VALIDATE)["jobs"].items():
            for step in one.get("steps", []):
                if "run" in step:
                    with self.subTest(job=job_id, step=step.get("name") or step.get("id")):
                        self.assertNotIn("${{", step["run"])

    def test_the_audit_job_gets_the_policy_file_and_only_what_it_needs(self) -> None:
        workflow = read(APP_VALIDATE)
        audit = workflow["jobs"]["workflow-audit"]

        self.assertRegex(
            audit["uses"],
            r"^cgf-platform/shared-workflows/\.github/workflows/workflow-audit\.yml"
            r"@v\d+\.\d+\.\d+$",
        )
        self.assertEqual(
            {
                "zizmor-config": "${{ inputs.zizmor-config }}",
                "secret-scan": "${{ inputs.secret-scan }}",
            },
            audit["with"],
        )
        self.assertNotIn("secrets", audit)
        zizmor_config = workflow_call_inputs(workflow)["zizmor-config"]
        self.assertEqual("", zizmor_config["default"])
        self.assertIs(False, zizmor_config["required"])

    def test_the_secret_scan_input_is_optional_and_on_by_default(self) -> None:
        secret_scan = workflow_call_inputs(read(APP_VALIDATE))["secret-scan"]

        self.assertEqual("boolean", secret_scan["type"])
        self.assertIs(False, secret_scan["required"])
        self.assertIs(True, secret_scan["default"])


class ImageJobTest(unittest.TestCase):
    def condition(self) -> str:
        return job("image")["if"]

    def test_image_job_runs_on_schedule(self) -> None:
        # The weekly run has no pull request, so `changes` is skipped and says nothing:
        # path-based skipping must never skip the scan of unchanged code.
        for image_paths in ("", "^Dockerfile$\n^src/"):
            for changes_image in ("", "true", "false"):
                with self.subTest(image_paths=image_paths, changes=changes_image):
                    ctx = context(
                        "schedule", image_paths=image_paths, changes_image=changes_image
                    )

                    self.assertIs(True, evaluate(self.condition(), ctx))

    def test_image_job_runs_on_a_merge_group_and_on_a_manual_run(self) -> None:
        # `changes` runs on a pull request only, so on these events it is skipped and says
        # nothing: skipping the scan then would be a green check for a scan that never ran.
        for event in ("merge_group", "workflow_dispatch", "push"):
            for image_paths in ("", "^Dockerfile$\n^src/"):
                for changes_image in ("", "true", "false"):
                    with self.subTest(event=event, image_paths=image_paths, changes=changes_image):
                        ctx = context(event, image_paths=image_paths, changes_image=changes_image)

                        self.assertIs(True, evaluate(self.condition(), ctx))

    def test_a_cancelled_merge_group_or_manual_run_does_not_start_the_image_job(self) -> None:
        for event in ("merge_group", "workflow_dispatch"):
            with self.subTest(event):
                self.assertIs(False, evaluate(self.condition(), context(event), cancelled=True))

    def test_only_a_pull_request_can_skip_the_image_job(self) -> None:
        skipped = [
            event
            for event in ("pull_request", "merge_group", "workflow_dispatch", "push", "schedule")
            if evaluate(
                self.condition(), context(event, image_paths="^Dockerfile$", changes_image="false")
            ) is False
        ]

        self.assertEqual(["pull_request"], skipped)

    def test_image_job_always_runs_without_image_paths(self) -> None:
        ctx = context("pull_request", image_paths="")

        self.assertIs(True, evaluate(self.condition(), ctx))

    def test_image_job_follows_changes_when_image_paths_are_given(self) -> None:
        paths = "^Dockerfile$"
        cases = {"true": True, "false": False, "": False}  # "" is a skipped or failed job
        for changes_image, expected in cases.items():
            with self.subTest(changes=changes_image):
                ctx = context("pull_request", image_paths=paths, changes_image=changes_image)

                self.assertIs(expected, evaluate(self.condition(), ctx))

    def test_a_cancelled_run_does_not_start_the_image_job(self) -> None:
        ctx = context("schedule")

        self.assertIs(False, evaluate(self.condition(), ctx, cancelled=True))

    def test_image_job_waits_for_changes_without_being_skipped_with_it(self) -> None:
        self.assertEqual(["changes"], job("image")["needs"])
        self.assertIn("!cancelled()", self.condition())

    def test_image_scan_order(self) -> None:
        image = steps("image")
        build = only(image, "build", uses_prefix(BUILD))
        record = only(image, "image ID record", step_with_id("image-id"))
        check = only(image, "image check", uses_prefix(IMAGE_CHECK))
        scan = only(image, "scan", uses_prefix(SCAN))
        gate = only(image, "vulnerability gate", uses_prefix(GATE))

        order = [position(image, s) for s in (build, record, check, scan, gate)]

        self.assertEqual(sorted(order), order)
        self.assertNotIn("if", scan)
        self.assertNotIn("if", gate)
        for step in (build, record, check, scan, gate):
            with self.subTest(step=step.get("name")):
                self.assertNotIn("continue-on-error", step)

    def test_the_gate_stands_alone_after_the_scan(self) -> None:
        image = steps("image")
        gate = only(image, "vulnerability gate", uses_prefix(GATE))

        self.assertEqual(
            {
                "sarif-file": "${{ steps.scan.outputs.sarif }}",
                "severity-cutoff": "${{ inputs.severity-cutoff }}",
                "exceptions-file": "${{ inputs.vulnerability-exceptions-file }}",
            },
            gate["with"],
        )
        self.assertEqual([], [s for s in image if uses(s).startswith(SCAN_REPORT_CHECK)])

    def test_the_scan_reads_only_fixed_findings_and_leaves_the_decision_to_the_gate(self) -> None:
        scan = only(steps("image"), "scan", uses_prefix(SCAN))

        self.assertEqual("scan", scan["id"])
        self.assertEqual("${{ env.IMAGE }}:${{ env.TAG }}", scan["with"]["image"])
        self.assertIs(False, scan["with"]["fail-build"])
        self.assertIs(True, scan["with"]["only-fixed"])
        self.assertEqual("${{ inputs.severity-cutoff }}", scan["with"]["severity-cutoff"])
        self.assertEqual("sarif", scan["with"]["output-format"])

    def test_the_image_check_runs_only_when_the_caller_names_one(self) -> None:
        check = only(steps("image"), "image check", uses_prefix(IMAGE_CHECK))

        self.assertEqual(
            {
                "script": "${{ inputs.image-check }}",
                "image-ref": "${{ env.IMAGE }}:${{ env.TAG }}",
            },
            check["with"],
        )
        for named, expected in (("", False), ("scripts/verify-image.sh", True)):
            ctx = {"inputs": {"image-check": named}}
            with self.subTest(image_check=named):
                self.assertIs(expected, evaluate(check["if"], ctx))

    def test_the_image_id_is_recorded_from_the_tag_that_is_scanned(self) -> None:
        record = only(steps("image"), "image ID record", step_with_id("image-id"))

        self.assertIn("docker image inspect --format '{{.Id}}' \"$IMAGE:$TAG\"", record["run"])
        self.assertIn('echo "id=$image_id" >> "$GITHUB_OUTPUT"', record["run"])

    def test_image_never_pushed(self) -> None:
        workflow = read(APP_VALIDATE)

        for job_id, one in workflow["jobs"].items():
            for step in one.get("steps", []):
                with self.subTest(job=job_id, step=step.get("name") or step.get("id")):
                    self.assertFalse(writes_to_registry(step))
                    self.assertFalse(uses(step).startswith(LOGIN))
        build = only(steps("image"), "build", uses_prefix(BUILD))
        self.assertIs(True, build["with"]["load"])
        self.assertIs(False, build["with"]["push"])
        text = repr(workflow)
        self.assertNotIn("docker push", text)
        self.assertNotIn("secrets.", text)

    def test_the_build_reads_the_layer_cache_and_never_writes_it(self) -> None:
        build = only(steps("image"), "build", uses_prefix(BUILD))

        self.assertEqual("type=gha", build["with"]["cache-from"])
        self.assertNotIn("cache-to", build["with"])

    def test_the_build_record_is_kept_a_week(self) -> None:
        # build-push-action uploads a build record on every run; without this variable it
        # is kept for the repository's default retention.
        build = only(steps("image"), "build", uses_prefix(BUILD))

        self.assertEqual({"DOCKER_BUILD_RECORD_RETENTION_DAYS": "7"}, build["env"])

    def test_the_push_detector_sees_a_push_in_this_workflow(self) -> None:
        workflow = copy.deepcopy(read(APP_VALIDATE))
        build = only(workflow["jobs"]["image"]["steps"], "build", uses_prefix(BUILD))
        build["with"]["push"] = True

        self.assertTrue(writes_to_registry(build))

    def test_the_image_is_built_with_the_same_actions_as_docker_publish(self) -> None:
        published_steps = [
            step for one in read(DOCKER_PUBLISH)["jobs"].values() for step in one["steps"]
        ]
        published = {
            prefix: only(published_steps, prefix, uses_prefix(prefix))
            for prefix in (BUILDX, BUILD, SCAN, IMAGE_CHECK, GATE)
        }
        validated = steps("image")

        for prefix, step in published.items():
            with self.subTest(action=prefix):
                self.assertEqual(uses(step), uses(only(validated, prefix, uses_prefix(prefix))))

    def test_the_build_is_the_one_docker_publish_makes(self) -> None:
        image = steps("image")
        buildx = only(image, "buildx", uses_prefix(BUILDX))
        build = only(image, "build", uses_prefix(BUILD))

        self.assertEqual("${{ inputs.context }}", build["with"]["context"])
        self.assertEqual("${{ env.IMAGE }}:${{ env.TAG }}", build["with"]["tags"])
        self.assertLess(position(image, buildx), position(image, build))


class VerifyJobTest(unittest.TestCase):
    def test_verify_skipped_when_command_empty(self) -> None:
        condition = job("verify")["if"]

        self.assertIs(False, evaluate(condition, context("pull_request", verify_command="")))
        self.assertIs(
            True, evaluate(condition, context("pull_request", verify_command="npm run verify"))
        )

    def test_the_verify_command_is_the_callers_and_runs_through_the_environment(self) -> None:
        verify = only(steps("verify"), "verify command", step_with_id("verify"))

        self.assertEqual({"VERIFY_COMMAND": "${{ inputs.verify-command }}"}, verify["env"])
        self.assertIn('bash -eo pipefail -c "$VERIFY_COMMAND"', verify["run"])
        self.assertNotIn("if", verify)

    def test_node_steps_and_the_sbom_run_only_with_a_node_version(self) -> None:
        verify_steps = steps("verify")
        node_steps = [
            only(verify_steps, "setup-node", uses_prefix(SETUP_NODE)),
            only(verify_steps, "npm ci", lambda s: s.get("run") == "npm ci"),
            only(verify_steps, "SBOM", lambda s: s.get("run") == SBOM_COMMAND),
            only(verify_steps, "SBOM upload", uses_prefix(UPLOAD_ARTIFACT)),
        ]

        for step in node_steps:
            for version, expected in (("", False), ("24", True)):
                with self.subTest(step=step.get("name"), node_version=version):
                    ctx = context("pull_request", node_version=version)

                    self.assertIs(expected, evaluate(step["if"], ctx))

    def test_the_steps_run_in_the_order_of_a_node_project(self) -> None:
        verify_steps = steps("verify")
        wanted = [
            uses_prefix(CHECKOUT),
            uses_prefix(SETUP_NODE),
            lambda s: s.get("run") == "npm ci",
            step_with_id("verify"),
            lambda s: s.get("run") == SBOM_COMMAND,
            uses_prefix(UPLOAD_ARTIFACT),
        ]

        order = [position(verify_steps, only(verify_steps, "a step", m)) for m in wanted]

        self.assertEqual(list(range(len(wanted))), order)

    def test_node_is_set_up_as_batio_app_does(self) -> None:
        setup = only(steps("verify"), "setup-node", uses_prefix(SETUP_NODE))

        self.assertEqual(
            {
                "node-version": "${{ inputs.node-version }}",
                "cache": "npm",
                "cache-dependency-path": "package-lock.json",
            },
            setup["with"],
        )

    def test_the_sbom_artifact_is_kept_a_week_and_must_exist_and_its_name_carries_the_attempt(self) -> None:
        # A re-run of the job uploads again in the same run, and a name that exists already
        # fails the upload.
        upload = only(steps("verify"), "SBOM upload", uses_prefix(UPLOAD_ARTIFACT))

        self.assertEqual(
            {
                "name": "sbom-client-${{ github.run_id }}-${{ github.run_attempt }}",
                "path": "sbom.json",
                "retention-days": 7,
                "if-no-files-found": "error",
            },
            upload["with"],
        )


class ChangesJobTest(unittest.TestCase):
    def test_changes_runs_only_on_a_pull_request_with_image_paths(self) -> None:
        condition = job("changes")["if"]
        cases = (
            ("pull_request", "^Dockerfile$", True),
            ("pull_request", "", False),
            ("schedule", "^Dockerfile$", False),
            ("schedule", "", False),
        )
        for event, image_paths, expected in cases:
            with self.subTest(event=event, image_paths=image_paths):
                ctx = context(event, image_paths=image_paths)

                self.assertIs(expected, evaluate(condition, ctx))

    def test_changes_reads_the_whole_history_and_exposes_one_output(self) -> None:
        checkout = only(steps("changes"), "checkout", uses_prefix(CHECKOUT))

        self.assertEqual(0, checkout["with"]["fetch-depth"])
        self.assertEqual({"image": "${{ steps.filter.outputs.image }}"}, job("changes")["outputs"])

    def test_the_paths_and_the_base_reach_the_script_through_the_environment(self) -> None:
        filter_step = only(steps("changes"), "filter", step_with_id("filter"))

        self.assertEqual(
            {
                "BASE_SHA": "${{ github.event.pull_request.base.sha }}",
                "IMAGE_PATHS": "${{ inputs.image-paths }}",
            },
            filter_step["env"],
        )

    def test_the_patterns_are_matched_from_a_file_without_grep_q(self) -> None:
        script = code(only(steps("changes"), "filter", step_with_id("filter"))["run"])

        self.assertIn('git -c core.quotepath=off diff --no-renames --name-only "$BASE_SHA" HEAD', script)
        self.assertRegex(script, r"grep -E -f \"\$patterns\"")
        # With pipefail, an early exit of grep could fail the pipeline on a match.
        self.assertNotRegex(script, r"grep\s+(?:-\w*q|--quiet)")


class ChangesScriptTest(unittest.TestCase):
    """The `changes` script, run for real in a scratch repository: base commit, then a
    commit changing `changed`."""

    def run_script(
        self, image_paths: str, changed: list[str], moved: dict[str, str] | None = None
    ) -> tuple[int, str, str]:
        """`moved` maps a path of the base commit to the path it is renamed to by the change."""
        script = only(steps("changes"), "filter", step_with_id("filter"))["run"]
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            repo, runner_temp, output = root / "repo", root / "runner-temp", root / "output"
            repo.mkdir()
            runner_temp.mkdir()
            output.touch()
            env = {
                "PATH": os.environ["PATH"],
                "HOME": scratch,
                "RUNNER_TEMP": str(runner_temp),
                "GITHUB_OUTPUT": str(output),
                "IMAGE_PATHS": image_paths,
            }

            def git(*args: str) -> str:
                return subprocess.run(
                    ["git", "-c", "user.name=t", "-c", "user.email=t@example.test",
                     "-c", "commit.gpgsign=false", *args],
                    cwd=repo, env=env, capture_output=True, text=True, check=True,
                ).stdout.strip()

            git("init", "--quiet")
            (repo / "base.txt").write_text("base\n")
            for name in moved or {}:
                (repo / name).parent.mkdir(parents=True, exist_ok=True)
                (repo / name).write_text("a file that is long enough to be recognised as moved\n" * 5)
            git("add", "-A")
            git("commit", "--quiet", "-m", "base")
            env["BASE_SHA"] = git("rev-parse", "HEAD")
            for name, new_name in (moved or {}).items():
                (repo / new_name).parent.mkdir(parents=True, exist_ok=True)
                (repo / name).rename(repo / new_name)
            for name in changed:
                (repo / name).parent.mkdir(parents=True, exist_ok=True)
                (repo / name).write_text("changed\n")
            git("add", "-A")
            git("commit", "--quiet", "-m", "change")

            completed = subprocess.run(
                ["bash", "-e", "-c", script], cwd=repo, env=env, capture_output=True,
                text=True, timeout=60, check=False,
            )
            return completed.returncode, output.read_text().strip(), completed.stdout

    def test_a_changed_path_matching_any_pattern_builds_the_image(self) -> None:
        patterns = "^Dockerfile$\n^src/\n^package[^/]*\\.json$"
        for changed in (["Dockerfile"], ["src/app/main.ts"], ["docs/a.md", "package-lock.json"]):
            with self.subTest(changed=changed):
                status, output, _ = self.run_script(patterns, changed)

                self.assertEqual((0, "image=true"), (status, output))

    def test_no_changed_path_matching_skips_the_image(self) -> None:
        status, output, _ = self.run_script("^Dockerfile$\n^src/", ["README.md", "docs/a.md"])

        self.assertEqual((0, "image=false"), (status, output))

    def test_a_file_moved_out_of_an_image_path_still_builds_the_image(self) -> None:
        # Git reports a rename by its new path alone, unless told not to detect renames, and
        # the old path is the one that was part of the image.
        status, output, _ = self.run_script("^src/", [], moved={"src/app.ts": "docs/app.ts"})

        self.assertEqual((0, "image=true"), (status, output))

    def test_a_file_moved_into_an_image_path_builds_the_image(self) -> None:
        status, output, _ = self.run_script("^src/", [], moved={"docs/app.ts": "src/app.ts"})

        self.assertEqual((0, "image=true"), (status, output))

    def test_a_file_moved_between_two_paths_the_image_ignores_skips_it(self) -> None:
        status, output, _ = self.run_script("^src/", [], moved={"docs/a.md": "notes/a.md"})

        self.assertEqual((0, "image=false"), (status, output))

    def test_a_path_with_non_ascii_characters_is_matched_as_written(self) -> None:
        # By default git prints such a path quoted and escaped (`"src/\303\251.ts"`), which an
        # anchored pattern like `^src/` does not match: the image would be skipped.
        status, output, _ = self.run_script("^src/", ["src/\u00e9t\u00e9.ts"])

        self.assertEqual((0, "image=true"), (status, output))

    def test_a_pattern_can_name_a_non_ascii_path(self) -> None:
        status, output, _ = self.run_script("^docs/\u00e9t\u00e9\\.md$", ["docs/\u00e9t\u00e9.md"])

        self.assertEqual((0, "image=true"), (status, output))

    def test_patterns_are_anchored_by_their_author_not_by_the_workflow(self) -> None:
        status, output, _ = self.run_script("Dockerfile", ["docs/Dockerfile.md"])

        self.assertEqual((0, "image=true"), (status, output))

    def test_a_blank_line_between_patterns_does_not_match_every_path(self) -> None:
        # An empty pattern matches every line: one stray blank line would build the image
        # for every pull request, and a trailing one is easy to leave behind.
        status, output, _ = self.run_script("^Dockerfile$\n\n   \n^src/\n", ["README.md"])

        self.assertEqual((0, "image=false"), (status, output))

    def test_a_list_with_no_pattern_in_it_builds_the_image(self) -> None:
        # Whitespace is not empty to the `if:` of the jobs, so `changes` runs; with no
        # pattern left, "nothing matches" would skip the scan for good.
        for image_paths in (" ", "\n", "  \n \n"):
            with self.subTest(image_paths=image_paths):
                status, output, _ = self.run_script(image_paths, ["README.md"])

                self.assertEqual((0, "image=true"), (status, output))

    def test_an_invalid_pattern_fails_the_job_and_does_not_skip_the_image(self) -> None:
        status, output, _ = self.run_script("^Dockerfile$\n^(src/", ["README.md"])

        self.assertNotEqual(0, status)
        self.assertNotIn("image=", output)


if __name__ == "__main__":
    unittest.main()
