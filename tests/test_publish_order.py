"""Order tests for the publish workflows: nothing reaches the registry before the gate.

service-publish and docker-publish build an image, scan it, check that the scan left a
readable report (the gate alone passes on a missing one), and only then push it. The
gate and the report check have their own tests. What is pinned here is the
order of the steps around it, which no linter checks: swap two steps and actionlint,
zizmor and the gate's own tests all stay green while an unscanned image is pushed.

The workflows are read as text rather than through a YAML library, because CI runs
these tests on the runner's bare Python. Each publish workflow has one job with one
list of steps, and the reader refuses anything else rather than guess.

Run from the repo root:  python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import re
import unittest
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github/workflows"
SERVICE_PUBLISH = "service-publish.yml"
DOCKER_PUBLISH = "docker-publish.yml"
PUBLISH_WORKFLOWS = (SERVICE_PUBLISH, DOCKER_PUBLISH)

SCAN_ACTION = "anchore/scan-action@"
REPORT_CHECK_ACTION = "cgf-platform/shared-workflows/.github/actions/scan-report-check@"
GATE_ACTION = "cgf-platform/shared-workflows/.github/actions/vulnerability-gate@"
LOGIN_ACTION = "docker/login-action@"
PUSH_ID = "push"
MAIN_ALIAS_ID = "tag-main"
IMAGE_CHECK_ID = "image-check"

# Every way these workflows can write to a registry: a docker push, a build told to
# push (build-push-action `push: true`, bootBuildImage --publishImage), a registry-side
# retag.
REGISTRY_WRITE = re.compile(
    r"\bdocker\s+push\b|--publishImage\b|^\s*push:\s*true\b|\bimagetools\s+create\b",
    re.MULTILINE,
)
# A status function in `if:` lets a step run after an earlier step has failed.
RUNS_AFTER_FAILURE = re.compile(r"\b(?:always|failure|cancelled)\s*\(")
KEY_VALUE = re.compile(r"([A-Za-z0-9_-]+):\s*(.*)")


@dataclass(frozen=True)
class Step:
    first_line: int  # index of the `- ` line in the workflow
    end_line: int  # exclusive
    fields: dict[str, str]  # the step's own keys: name, id, uses, if, continue-on-error
    code: str  # the step's lines, comments removed

    @property
    def id(self) -> str:
        return self.fields.get("id", "")

    @property
    def uses(self) -> str:
        return self.fields.get("uses", "")

    @property
    def label(self) -> str:
        return self.fields.get("name") or self.id or self.uses or "?"


def indent_of(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def is_code(line: str) -> bool:
    stripped = line.strip()
    return bool(stripped) and not stripped.startswith("#")


def scalar(raw: str) -> str:
    return raw.split(" #", 1)[0].strip().strip("'\"")


def job_steps(workflow: str) -> list[Step]:
    lines = workflow.splitlines()
    starts = [i for i, line in enumerate(lines) if line.strip() == "steps:"]
    if len(starts) != 1:
        raise ValueError(f"expected one job with one `steps:` list, found {len(starts)}")
    body = [i for i in range(starts[0] + 1, len(lines)) if is_code(lines[i])]
    if not body or not lines[body[0]].lstrip().startswith("- "):
        raise ValueError("`steps:` is not followed by a list of steps")
    item_indent = indent_of(lines[body[0]])

    items: list[int] = []
    end = len(lines)
    for i in body:
        if indent_of(lines[i]) < item_indent:
            end = i
            break
        if indent_of(lines[i]) == item_indent and lines[i].lstrip().startswith("- "):
            items.append(i)
    bounds = zip(items, items[1:] + [end])
    return [parse_step(lines, start, stop, item_indent + 2) for start, stop in bounds]


def parse_step(lines: list[str], start: int, stop: int, key_indent: int) -> Step:
    fields: dict[str, str] = {}
    code: list[str] = []
    for i in range(start, stop):
        line = lines[i]
        if not is_code(line):
            continue
        code.append(line)
        if i == start:
            text = line.lstrip()[2:]  # drop the list marker
        elif indent_of(line) == key_indent:
            text = line.lstrip()
        else:
            continue
        match = KEY_VALUE.fullmatch(text)
        if match:
            fields[match.group(1)] = scalar(match.group(2))
    return Step(start, stop, fields, "\n".join(code))


def single(
    steps: list[Step], what: str, predicate: Callable[[Step], bool], problems: list[str]
) -> Step | None:
    matches = [s for s in steps if predicate(s)]
    if len(matches) != 1:
        problems.append(f"expected exactly one {what} step, found {len(matches)}")
        return None
    return matches[0]


def order_violations(workflow: str) -> list[str]:
    """Every way this workflow could put an image in the registry before the gate passed."""
    steps = job_steps(workflow)
    problems: list[str] = []
    scan = single(steps, "scan", is_scan, problems)
    check = single(steps, "scan report check", is_report_check, problems)
    gate = single(steps, "vulnerability gate", is_gate, problems)
    login = single(steps, "registry login", is_login, problems)
    push = single(steps, f"`id: {PUSH_ID}`", is_push, problems)
    alias = single(steps, f"`id: {MAIN_ALIAS_ID}`", is_main_alias, problems)
    if any(step is None for step in (scan, check, gate, login, push, alias)):
        return problems

    writers = [s for s in steps if REGISTRY_WRITE.search(s.code)]
    if [s.first_line for s in writers] != [push.first_line, alias.first_line]:
        problems.append(
            "only the push, then the main alias, may write to the registry; writes found in "
            + ", ".join(f"'{s.label}'" for s in writers)
        )

    for earlier, later, why in (
        (scan, check, "the check reads the scan's report"),
        (check, gate, "the gate passes on a missing report, so the check must fail first"),
        (check, push, "nothing is pushed unless the scan left a readable report"),
        (scan, gate, "the gate reads the scan's report"),
        (gate, login, "no registry credential exists before the gate has passed"),
        (gate, push, "nothing is pushed before the gate has passed"),
        (push, alias, "`main` only moves to a digest that is already pushed"),
    ):
        if earlier.first_line > later.first_line:
            problems.append(f"'{earlier.label}' must come before '{later.label}': {why}")

    # A failed scan leaves no report, and the gate passes on a missing report, so the
    # scan and the report check must stop the job as surely as the gate does.
    for step in (scan, check, gate, push):
        if step.fields.get("continue-on-error", "false") != "false":
            problems.append(f"'{step.label}' has continue-on-error; its failure must stop the push")

    for step in (push, alias):
        condition = step.fields.get("if", "")
        if RUNS_AFTER_FAILURE.search(condition):
            problems.append(f"'{step.label}' can run after a failed step (if: {condition})")
    return problems


def read(name: str) -> str:
    return (WORKFLOWS / name).read_text(encoding="utf-8")


def find(workflow: str, predicate: Callable[[Step], bool]) -> Step:
    matches = [s for s in job_steps(workflow) if predicate(s)]
    assert len(matches) == 1, f"expected one matching step, found {len(matches)}"
    return matches[0]


def is_scan(step: Step) -> bool:
    return step.uses.startswith(SCAN_ACTION)


def is_report_check(step: Step) -> bool:
    return step.uses.startswith(REPORT_CHECK_ACTION)


def is_gate(step: Step) -> bool:
    return step.uses.startswith(GATE_ACTION)


def is_login(step: Step) -> bool:
    return step.uses.startswith(LOGIN_ACTION)


def is_push(step: Step) -> bool:
    return step.id == PUSH_ID


def is_main_alias(step: Step) -> bool:
    return step.id == MAIN_ALIAS_ID


def swapped(workflow: str, first: Step, second: Step) -> str:
    """The workflow with two steps exchanged, as a careless edit would leave it."""
    if first.first_line > second.first_line:
        first, second = second, first
    lines = workflow.splitlines()
    edited = (
        lines[: first.first_line]
        + lines[second.first_line : second.end_line]
        + lines[first.end_line : second.first_line]
        + lines[first.first_line : first.end_line]
        + lines[second.end_line :]
    )
    return "\n".join(edited) + "\n"


def without(workflow: str, step: Step) -> str:
    """The workflow with one step deleted."""
    lines = workflow.splitlines()
    del lines[step.first_line : step.end_line]
    return "\n".join(lines) + "\n"


def with_key(workflow: str, step: Step, key_and_value: str) -> str:
    """The workflow with one more key on `step`, e.g. `continue-on-error: true`."""
    lines = workflow.splitlines()
    key_indent = indent_of(lines[step.first_line]) + 2
    lines.insert(step.first_line + 1, " " * key_indent + key_and_value)
    return "\n".join(lines) + "\n"


class PublishOrderTest(unittest.TestCase):
    def test_service_publish_pushes_nothing_before_the_gate(self) -> None:
        self.assertEqual([], order_violations(read(SERVICE_PUBLISH)))

    def test_docker_publish_pushes_nothing_before_the_gate(self) -> None:
        self.assertEqual([], order_violations(read(DOCKER_PUBLISH)))

    def test_docker_publish_runs_the_image_check_before_the_scan(self) -> None:
        workflow = read(DOCKER_PUBLISH)
        check = find(workflow, lambda s: s.id == IMAGE_CHECK_ID)
        scan = find(workflow, is_scan)

        self.assertLess(check.first_line, scan.first_line)
        self.assertEqual("false", check.fields.get("continue-on-error", "false"))


class OrderCheckCatchesMistakesTest(unittest.TestCase):
    """The red path: each edit below would publish an unscanned image, and must be caught."""

    def test_gate_swapped_with_push_is_caught(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            with self.subTest(name):
                workflow = read(name)

                inverted = swapped(workflow, find(workflow, is_gate), find(workflow, is_push))

                self.assertTrue(
                    any("nothing is pushed before the gate" in p for p in order_violations(inverted))
                )

    def test_login_before_the_gate_is_caught(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            with self.subTest(name):
                workflow = read(name)

                inverted = swapped(workflow, find(workflow, is_gate), find(workflow, is_login))

                self.assertTrue(
                    any("no registry credential" in p for p in order_violations(inverted))
                )

    def test_main_alias_moved_before_the_push_is_caught(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            with self.subTest(name):
                workflow = read(name)

                inverted = swapped(
                    workflow, find(workflow, is_push), find(workflow, is_main_alias)
                )

                self.assertNotEqual([], order_violations(inverted))

    def test_report_check_out_of_place_is_caught(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            for other, cause in ((is_scan, "the check reads"), (is_gate, "must fail first")):
                with self.subTest(workflow=name, cause=cause):
                    workflow = read(name)

                    inverted = swapped(workflow, find(workflow, is_report_check), find(workflow, other))

                    self.assertTrue(any(cause in p for p in order_violations(inverted)))

    def test_missing_report_check_is_caught(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            with self.subTest(name):
                workflow = read(name)

                edited = without(workflow, find(workflow, is_report_check))

                self.assertIn(
                    "expected exactly one scan report check step, found 0",
                    order_violations(edited),
                )

    def test_continue_on_error_on_the_scan_the_check_the_gate_or_the_push_is_caught(
        self,
    ) -> None:
        targets = {
            "scan": is_scan,
            "report check": is_report_check,
            "gate": is_gate,
            "push": is_push,
        }
        for name in PUBLISH_WORKFLOWS:
            for target, predicate in targets.items():
                with self.subTest(workflow=name, step=target):
                    workflow = read(name)

                    edited = with_key(
                        workflow, find(workflow, predicate), "continue-on-error: true"
                    )

                    self.assertTrue(
                        any("continue-on-error" in p for p in order_violations(edited))
                    )

    def test_push_that_runs_after_a_failed_gate_is_caught(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            for condition in ("${{ always() }}", "${{ !cancelled() }}"):
                with self.subTest(workflow=name, condition=condition):
                    workflow = read(name)

                    edited = with_key(workflow, find(workflow, is_push), f"if: {condition}")

                    self.assertTrue(
                        any("after a failed step" in p for p in order_violations(edited))
                    )

    def test_build_step_that_pushes_is_caught(self) -> None:
        edits = {
            DOCKER_PUBLISH: ("push: false", "push: true"),
            SERVICE_PUBLISH: (
                "./gradlew build bootBuildImage",
                "./gradlew build bootBuildImage --publishImage",
            ),
        }
        for name, (before, after) in edits.items():
            with self.subTest(name):
                workflow = read(name)
                self.assertEqual(1, workflow.count(before))

                edited = workflow.replace(before, after)

                self.assertTrue(any("only the push" in p for p in order_violations(edited)))


if __name__ == "__main__":
    unittest.main()
