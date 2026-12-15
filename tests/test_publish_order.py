"""Order tests for the publish workflows: their own steps scan before they push.

service-publish and docker-publish build an image, record its ID, scan it, check that
the scan left a readable report (the gate alone passes on a missing one), gate, and only
then push. The gate, the report check and the image check have their own tests. What is
pinned here, on the parsed workflows, is:
- the ID record, the scan, the report check, the gate, the login, the push and the
  `main` alias each exist once, in that order;
- the scan, the check and the gate carry no `if:`, and no step from the scan to the
  alias has `continue-on-error`; the push and the alias run only on success;
- the push step re-reads the image ID and refuses one that differs from the recorded ID;
- among the workflow's own steps, only the push and then the alias write to the
  registry, in the forms listed at RUN_REGISTRY_WRITE.
No linter checks these: swap two steps, or put an `if:` on the gate, and actionlint,
zizmor and the helpers' own tests all stay green while an unscanned image is pushed.

Limits: the test reads workflow files, not what runs. A script from the caller's repo
(the image check, the build script) can write to a registry in ways no workflow text
shows, and a registry write in a form not listed goes unseen; the late registry login
is the only, partial, defence there.

The workflows are parsed with Ruby's standard YAML library (Psych, on libyaml). Python's
standard library has no YAML parser, CI runs these tests on the runner's bare Python,
and the GitHub runner image ships Ruby. Without `ruby` the tests fail; they never skip.

Run from the repo root:  python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import copy
import functools
import json
import re
import subprocess
import unittest
from pathlib import Path
from typing import Callable
from unittest import mock

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github/workflows"
SERVICE_PUBLISH = "service-publish.yml"
DOCKER_PUBLISH = "docker-publish.yml"
PUBLISH_WORKFLOWS = (SERVICE_PUBLISH, DOCKER_PUBLISH)

SCAN_ACTION = "anchore/scan-action@"
REPORT_CHECK_ACTION = "cgf-platform/shared-workflows/.github/actions/scan-report-check@"
GATE_ACTION = "cgf-platform/shared-workflows/.github/actions/vulnerability-gate@"
LOGIN_ACTION = "docker/login-action@"
IMAGE_ID = "image-id"
PUSH_ID = "push"
MAIN_ALIAS_ID = "tag-main"
IMAGE_CHECK_ID = "image-check"

# The registry writes this test recognises, and only these:
# - in a `run:` script (continuation lines joined, comment lines dropped): `docker push`,
#   `docker image push`, `docker manifest push`; `docker build` or `docker buildx build`
#   with `--push`, `push=true` or `type=registry` in the same command; `imagetools create`;
#   bootBuildImage's `--publishImage`; and any use of `crane`, `skopeo` or `oras`, tools
#   whose purpose is moving images, counted as writes even when they only read;
# - in a step's `with:`, a `push` input that is not literally false (`true`, or an
#   expression), or an `outputs` input with `push=true` or `type=registry`.
# A script from the caller's repo, or a build script that publishes by itself, is out of
# its sight; there the late registry login is the remaining defence.
RUN_REGISTRY_WRITE = re.compile(
    r"\bdocker\s+(?:image\s+|manifest\s+)?push\b"
    r"|\bdocker\s+(?:buildx\s+)?build\b.*(?:--push\b|push=true|type=registry)"
    r"|\bimagetools\s+create\b"
    r"|--publishImage\b"
    r"|\b(?:crane|skopeo|oras)\b"
)
OUTPUTS_THAT_PUSH = re.compile(r"push=true|type=registry")
# The push step's image-ID guard: SCANNED_ID comes from the record step, and before the
# step's first registry write the script re-reads the tag's image ID, compares it with
# SCANNED_ID (refusing an empty one) and exits 1 on a mismatch.
SCANNED_ID_FROM_RECORD = re.compile(r"\$\{\{\s*steps\.image-id\.outputs\.id\s*\}\}")
GUARD_PARTS = (
    re.compile(r"docker\s+image\s+inspect\s+--format\s+'\{\{\.Id\}\}'\s+\"\$IMAGE:\$TAG\""),
    re.compile(r"-z\s+\"\$SCANNED_ID\""),
    re.compile(r"!=\s*\"\$SCANNED_ID\""),
    re.compile(r"\bexit\s+1\b"),
)
# A status function in `if:` lets a step run after an earlier step has failed.
RUNS_AFTER_FAILURE = re.compile(r"\b(?:always|failure|cancelled)\s*\(")
YAML_TO_JSON = "print JSON.generate(YAML.safe_load(STDIN.read, aliases: true))"


def parse_yaml(text: str) -> object:
    try:
        completed = subprocess.run(
            ["ruby", "-ryaml", "-rjson", "-e", YAML_TO_JSON],
            input=text,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except FileNotFoundError:
        raise RuntimeError(
            "These tests need Ruby on PATH: they parse the workflows with Ruby's standard "
            "YAML library (Psych), because Python's standard library has no YAML parser and "
            "CI runs them on the runner's bare Python. The GitHub runner image ships Ruby; "
            "install it locally to run them. They fail rather than skip without it."
        ) from None
    if completed.returncode != 0:
        raise ValueError(f"not valid YAML: {completed.stderr.strip()}")
    return json.loads(completed.stdout)


def read_text(name: str) -> str:
    return (WORKFLOWS / name).read_text(encoding="utf-8")


@functools.cache
def _parsed(name: str) -> str:
    return json.dumps(parse_yaml(read_text(name)))


def read(name: str) -> dict:
    """The parsed workflow; a fresh copy each time, so a test can edit it freely."""
    return json.loads(_parsed(name))


def steps_of(workflow: object) -> list[dict]:
    jobs = workflow.get("jobs") if isinstance(workflow, dict) else None
    if not isinstance(jobs, dict) or len(jobs) != 1:
        raise ValueError("expected a workflow with exactly one job")
    job = next(iter(jobs.values()))
    steps = job.get("steps") if isinstance(job, dict) else None
    if not isinstance(steps, list) or not all(isinstance(s, dict) for s in steps):
        raise ValueError("expected the job to have a list of steps")
    return steps


def label(step: dict) -> str:
    return str(step.get("name") or step.get("id") or step.get("uses") or "?")


def uses(step: dict) -> str:
    return str(step.get("uses", ""))


def is_image_id(step: dict) -> bool:
    return step.get("id") == IMAGE_ID


def is_scan(step: dict) -> bool:
    return uses(step).startswith(SCAN_ACTION)


def is_report_check(step: dict) -> bool:
    return uses(step).startswith(REPORT_CHECK_ACTION)


def is_gate(step: dict) -> bool:
    return uses(step).startswith(GATE_ACTION)


def is_login(step: dict) -> bool:
    return uses(step).startswith(LOGIN_ACTION)


def is_push(step: dict) -> bool:
    return step.get("id") == PUSH_ID


def is_main_alias(step: dict) -> bool:
    return step.get("id") == MAIN_ALIAS_ID


def is_set(value: object) -> bool:
    return value is not None and str(value).strip().lower() != "false"


def shell_code(script: str) -> str:
    joined = script.replace("\\\n", " ")
    return "\n".join(line for line in joined.splitlines() if not line.strip().startswith("#"))


def writes_to_registry(step: dict) -> bool:
    script = step.get("run")
    if isinstance(script, str) and RUN_REGISTRY_WRITE.search(shell_code(script)):
        return True
    inputs = step.get("with")
    if isinstance(inputs, dict):
        if "push" in inputs and is_set(inputs["push"]):
            return True
        if OUTPUTS_THAT_PUSH.search(str(inputs.get("outputs", ""))):
            return True
    return False


def guards_the_scanned_id(step: dict) -> bool:
    env = step.get("env")
    if not isinstance(env, dict):
        return False
    if not SCANNED_ID_FROM_RECORD.fullmatch(str(env.get("SCANNED_ID", "")).strip()):
        return False
    script = shell_code(str(step.get("run", "")))
    first_write = RUN_REGISTRY_WRITE.search(script)
    before_write = script[: first_write.start()] if first_write else script
    return all(part.search(before_write) for part in GUARD_PARTS)


def single_index(
    steps: list[dict], what: str, predicate: Callable[[dict], bool], problems: list[str]
) -> int | None:
    matches = [i for i, step in enumerate(steps) if predicate(step)]
    if len(matches) != 1:
        problems.append(f"expected exactly one {what} step, found {len(matches)}")
        return None
    return matches[0]


def order_violations(workflow: dict) -> list[str]:
    """The mistakes below, in this workflow's steps, that would let an unscanned image out.

    Checked: the steps that must exist once each; which steps write to the registry
    (see RUN_REGISTRY_WRITE); their order; `if:` on the scan, the check and the gate;
    `continue-on-error` from the scan to the main alias; the push step's image-ID guard
    (see GUARD_PARTS); and status functions in the `if:` of the push and the alias. An
    empty list means none of these was found.
    """
    steps = steps_of(workflow)
    problems: list[str] = []
    record = single_index(steps, f"`id: {IMAGE_ID}`", is_image_id, problems)
    scan = single_index(steps, "scan", is_scan, problems)
    check = single_index(steps, "scan report check", is_report_check, problems)
    gate = single_index(steps, "vulnerability gate", is_gate, problems)
    login = single_index(steps, "registry login", is_login, problems)
    push = single_index(steps, f"`id: {PUSH_ID}`", is_push, problems)
    alias = single_index(steps, f"`id: {MAIN_ALIAS_ID}`", is_main_alias, problems)
    if record is None or scan is None or check is None or gate is None:
        return problems
    if login is None or push is None or alias is None:
        return problems

    writers = [i for i, step in enumerate(steps) if writes_to_registry(step)]
    if writers != [push, alias]:
        problems.append(
            "only the push, then the main alias, may write to the registry; writes found in "
            + ", ".join(f"'{label(steps[i])}'" for i in writers)
        )

    for earlier, later, why in (
        (record, scan, "the push compares the image ID recorded before the scan"),
        (scan, check, "the check reads the scan's report"),
        (check, gate, "the gate passes on a missing report, so the check must fail first"),
        (check, push, "nothing is pushed unless the scan left a readable report"),
        (gate, login, "the registry credential is written only after the gate"),
        (gate, push, "nothing is pushed before the gate has passed"),
        (push, alias, "`main` only moves to a digest that is already pushed"),
    ):
        if earlier > later:
            problems.append(
                f"'{label(steps[earlier])}' must come before '{label(steps[later])}': {why}"
            )

    # A skipped step does not fail the job: a condition on any of these lets the push run
    # on an image nothing examined.
    for index in (scan, check, gate):
        if "if" in steps[index]:
            problems.append(
                f"'{label(steps[index])}' has an `if:`; skipping it would let the push through"
            )

    # A failed scan leaves no report, and the gate passes on a missing report, so every
    # step from the scan on must stop the job when it fails.
    for index in (scan, check, gate, push, alias):
        if is_set(steps[index].get("continue-on-error")):
            problems.append(
                f"'{label(steps[index])}' has continue-on-error; its failure must stop the job"
            )

    if not guards_the_scanned_id(steps[push]):
        problems.append(
            f"'{label(steps[push])}' lacks the image-ID guard: SCANNED_ID from "
            f"`steps.{IMAGE_ID}.outputs.id`, compared with the tag's image ID before the push"
        )

    for index in (push, alias):
        condition = str(steps[index].get("if", ""))
        if RUNS_AFTER_FAILURE.search(condition):
            problems.append(
                f"'{label(steps[index])}' can run after a failed step (if: {condition})"
            )
    return problems


# -- edits a careless change could make --------------------------------------


def edited(workflow: dict, change: Callable[[list[dict]], None]) -> dict:
    result = copy.deepcopy(workflow)
    change(steps_of(result))
    return result


def index_of(steps: list[dict], predicate: Callable[[dict], bool]) -> int:
    matches = [i for i, step in enumerate(steps) if predicate(step)]
    assert len(matches) == 1, f"expected one matching step, found {len(matches)}"
    return matches[0]


def swapped(workflow: dict, first: Callable[[dict], bool], second: Callable[[dict], bool]) -> dict:
    def change(steps: list[dict]) -> None:
        a, b = index_of(steps, first), index_of(steps, second)
        steps[a], steps[b] = steps[b], steps[a]

    return edited(workflow, change)


def with_key(workflow: dict, target: Callable[[dict], bool], key: str, value: object) -> dict:
    return edited(workflow, lambda steps: steps[index_of(steps, target)].__setitem__(key, value))


def without(workflow: dict, target: Callable[[dict], bool]) -> dict:
    return edited(workflow, lambda steps: steps.pop(index_of(steps, target)))


def with_step_before(workflow: dict, target: Callable[[dict], bool], step: dict) -> dict:
    return edited(workflow, lambda steps: steps.insert(index_of(steps, target), step))


def with_condition_text(text: str, step_name: str, condition: list[str]) -> str:
    """The workflow TEXT with `condition` lines added under the step's `- name:` line."""
    marker = f"- name: {step_name}\n"
    assert text.count(marker) == 1, f"expected one step named {step_name!r}"
    position = text.index(marker)
    indent = " " * (position - (text.rfind("\n", 0, position) + 1) + 2)
    end = position + len(marker)
    return text[:end] + "".join(f"{indent}{line}\n" for line in condition) + text[end:]


class YamlParserTest(unittest.TestCase):
    def test_missing_ruby_fails_with_a_message_saying_why_it_is_needed(self) -> None:
        with mock.patch.object(subprocess, "run", side_effect=FileNotFoundError("ruby")):
            with self.assertRaisesRegex(RuntimeError, r"need Ruby.*Psych.*no YAML parser"):
                parse_yaml("a: 1\n")


class PublishOrderTest(unittest.TestCase):
    def test_service_publish_pushes_nothing_unscanned(self) -> None:
        self.assertEqual([], order_violations(read(SERVICE_PUBLISH)))

    def test_docker_publish_pushes_nothing_unscanned(self) -> None:
        self.assertEqual([], order_violations(read(DOCKER_PUBLISH)))

    def test_docker_publish_runs_the_image_check_before_recording_and_scanning(self) -> None:
        steps = steps_of(read(DOCKER_PUBLISH))
        check = index_of(steps, lambda s: s.get("id") == IMAGE_CHECK_ID)

        self.assertLess(check, index_of(steps, is_image_id))
        self.assertLess(check, index_of(steps, is_scan))
        self.assertFalse(is_set(steps[check].get("continue-on-error")))


class OrderCheckCatchesMistakesTest(unittest.TestCase):
    """The red path: each edit below would publish an unscanned image, and must be caught."""

    def assert_caught(self, workflow: dict, cause: str) -> None:
        problems = order_violations(workflow)
        self.assertTrue(any(cause in p for p in problems), f"{cause!r} not in {problems}")

    def test_gate_swapped_with_push_is_caught(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            with self.subTest(name):
                self.assert_caught(
                    swapped(read(name), is_gate, is_push), "nothing is pushed before the gate"
                )

    def test_login_before_the_gate_is_caught(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            with self.subTest(name):
                self.assert_caught(
                    swapped(read(name), is_gate, is_login), "credential is written only after"
                )

    def test_main_alias_moved_before_the_push_is_caught(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            with self.subTest(name):
                self.assert_caught(
                    swapped(read(name), is_push, is_main_alias), "`main` only moves"
                )

    def test_image_id_recorded_after_the_scan_is_caught(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            with self.subTest(name):
                self.assert_caught(
                    swapped(read(name), is_image_id, is_scan), "recorded before the scan"
                )

    def test_push_without_the_image_id_guard_is_caught(self) -> None:
        def drop_env(steps: list[dict]) -> None:
            del steps[index_of(steps, is_push)]["env"]["SCANNED_ID"]

        def read_another_id(steps: list[dict]) -> None:
            steps[index_of(steps, is_push)]["env"]["SCANNED_ID"] = "${{ steps.scan.outputs.id }}"

        def drop_guard(steps: list[dict]) -> None:
            push = steps[index_of(steps, is_push)]
            push["run"] = "set -euo pipefail\n" + push["run"][push["run"].index("docker push") :]

        cases = {
            "SCANNED_ID env removed": drop_env,
            "SCANNED_ID from another step": read_another_id,
            "guard removed from the script": drop_guard,
        }
        for name in PUBLISH_WORKFLOWS:
            for case, change in cases.items():
                with self.subTest(workflow=name, case=case):
                    self.assert_caught(edited(read(name), change), "image-ID guard")

    def test_report_check_out_of_place_is_caught(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            for other, cause in ((is_scan, "the check reads"), (is_gate, "must fail first")):
                with self.subTest(workflow=name, cause=cause):
                    self.assert_caught(swapped(read(name), is_report_check, other), cause)

    def test_missing_report_check_is_caught(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            with self.subTest(name):
                self.assertIn(
                    "expected exactly one scan report check step, found 0",
                    order_violations(without(read(name), is_report_check)),
                )

    def test_condition_on_the_scan_the_check_or_the_gate_is_caught(self) -> None:
        cases = {
            "gate, if false": ("Gate on vulnerabilities", ["if: ${{ false }}"]),
            "check, if on an input": (
                "Check the scan produced a report",
                ["if: ${{ inputs.severity-cutoff != 'none' }}"],
            ),
            "scan, if false": ("Scan image for vulnerabilities", ["if: ${{ false }}"]),
            "gate, multi-line if": ("Gate on vulnerabilities", ["if: >-", "  ${{ false }}"]),
        }
        for name in PUBLISH_WORKFLOWS:
            for case, (step_name, condition) in cases.items():
                with self.subTest(workflow=name, case=case):
                    text = with_condition_text(read_text(name), step_name, condition)

                    self.assert_caught(parse_yaml(text), "has an `if:`")

    def test_continue_on_error_from_the_scan_to_main_is_caught(self) -> None:
        targets = {
            "scan": is_scan,
            "report check": is_report_check,
            "gate": is_gate,
            "push": is_push,
            "main alias": is_main_alias,
        }
        for name in PUBLISH_WORKFLOWS:
            for target, predicate in targets.items():
                with self.subTest(workflow=name, step=target):
                    self.assert_caught(
                        with_key(read(name), predicate, "continue-on-error", True),
                        "continue-on-error",
                    )

    def test_push_or_alias_that_runs_after_a_failure_is_caught(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            for target, predicate in (("push", is_push), ("main alias", is_main_alias)):
                for condition in ("${{ always() }}", "${{ !cancelled() }}"):
                    with self.subTest(workflow=name, step=target, condition=condition):
                        self.assert_caught(
                            with_key(read(name), predicate, "if", condition),
                            "after a failed step",
                        )

    def test_build_step_that_pushes_is_caught(self) -> None:
        def is_docker_build(step: dict) -> bool:
            return uses(step).startswith("docker/build-push-action@")

        def is_gradle_build(step: dict) -> bool:
            return "bootBuildImage" in str(step.get("run", ""))

        def set_input(key: str, value: object) -> Callable[[list[dict]], None]:
            return lambda steps: steps[index_of(steps, is_docker_build)]["with"].__setitem__(
                key, value
            )

        def publish_image(steps: list[dict]) -> None:
            steps[index_of(steps, is_gradle_build)]["run"] += " --publishImage"

        cases = {
            "push: true": (DOCKER_PUBLISH, set_input("push", True)),
            "push by expression": (DOCKER_PUBLISH, set_input("push", "${{ true }}")),
            "outputs type=registry": (DOCKER_PUBLISH, set_input("outputs", "type=registry")),
            "--publishImage": (SERVICE_PUBLISH, publish_image),
        }
        for case, (name, change) in cases.items():
            with self.subTest(case):
                self.assert_caught(edited(read(name), change), "only the push")

    def test_registry_write_before_the_gate_is_caught(self) -> None:
        commands = {
            "docker push": 'docker push "$IMAGE:$TAG"',
            "docker image push": 'docker image push "$IMAGE:$TAG"',
            "docker manifest push": 'docker manifest push "$IMAGE:$TAG"',
            "buildx build --push": "docker buildx build --push -t x .",
            "buildx build --push, continued": "docker buildx build \\\n  -t x \\\n  --push .",
            "build to a registry output": "docker buildx build -o type=registry -t x .",
            "imagetools create": "docker buildx imagetools create -t a b",
            "crane": "crane copy a b",
            "skopeo": "skopeo copy docker://a docker://b",
            "oras": "oras push x file",
        }
        for name in PUBLISH_WORKFLOWS:
            for case, command in commands.items():
                with self.subTest(workflow=name, case=case):
                    sneaky = {"name": "Sneaky", "run": command}

                    self.assert_caught(
                        with_step_before(read(name), is_gate, sneaky), "only the push"
                    )


if __name__ == "__main__":
    unittest.main()
