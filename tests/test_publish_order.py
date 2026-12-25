"""Order and scope tests for the publish workflows: they scan before they push.

service-publish and docker-publish have two jobs. `build` builds the image, records its ID,
scans it, gates, and only then hands the image over as a run artifact; it holds no write
scope. `push` needs `build`, loads the artifact, checks that the loaded image has the ID
recorded before the scan, and only then logs in and pushes; it is the only job that can
write to the registry. The gate fails when the scan left no usable report, so a scan that
wrote nothing cannot let an image through. The gate and the image check have their own
tests. What is pinned here, on the parsed workflows, is:
- the jobs are `build` and `push`, `push` needs only `build` and cannot run after a failed
  build, and the build job has the read-only permissions and no registry credential;
- in `build`, the ID record, the scan, the gate and the hand-over each exist once, in that
  order; the scan and the gate carry no `if:`, and nothing from the scan to the hand-over
  has `continue-on-error`; nothing in `build` writes to the registry;
- in `push`, the download, the load that checks the image ID, the cosign installer, the
  login, the push, the signature, the SBOM attestation and the `main` alias each exist
  once, in that order; only the push and then the alias write to the registry, in the forms
  listed at RUN_REGISTRY_WRITE; the push re-reads the image ID and refuses one that differs
  from the recorded ID; the signature and the attestation are of the digest the push
  reported, come after the push and before the alias (the image updater deploys what `main`
  names, so `main` only ever names a signed digest), stop the job when they fail, and
  cannot be skipped; the hand-over artifact is deleted last, so that "Re-run failed jobs"
  of the push job still finds it; the job's timeout covers the worst case of the retries;
- the push job is the only job of the repository that can mint an OIDC token (`id-token:
  write`), which is what keyless signing needs;
- `main` moves only forward: the main-alias action decides, after the signature and the
  attestation and right before the alias, and the alias runs only when it says `move` (the
  action's own behaviour is in test_main_alias.py);
- the SBOM that is attested is the one the build job generated for the scanned image: it is
  kept as an artifact for 7 days, never deleted by the push job, and fetched there by ID.
- the hand-over artifact is named for the run and its attempt, kept one day, and found by
  the push job through the ID the build job reported, not through its name (the attempt
  number in the name changes on a re-run of the push job alone).
No linter checks these: swap two steps, drop the `needs:`, or put an `if:` on the gate, and
actionlint, zizmor and the helpers' own tests all stay green while an unscanned image is
pushed.

Limits: the test reads workflow files, not what runs. A script from the caller's repo
(the image check, the build script) can write to a registry in ways no workflow text
shows, and a registry write in a form not listed goes unseen; the build job holding no
registry credential and no write scope is the defence there, and the push job runs none
of the caller's code.

The workflows are parsed with Ruby's standard YAML library (Psych, on libyaml), through
yaml_helpers.py. Without `ruby` the tests fail; they never skip.

Run from the repo root:  python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import copy
import gzip
import json
import os
import re
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Callable
from unittest import mock

from yaml_helpers import WORKFLOWS, parse_yaml, read, read_text

SERVICE_PUBLISH = "service-publish.yml"
DOCKER_PUBLISH = "docker-publish.yml"
PUBLISH_WORKFLOWS = (SERVICE_PUBLISH, DOCKER_PUBLISH)

BRANCH_JOB = "branch"
BUILD_JOB = "build"
PUSH_JOB = "push"
SCAN_ACTION = "anchore/scan-action@"
GATE_ACTION = "cgf-platform/shared-workflows/.github/actions/vulnerability-gate@"
LOGIN_ACTION = "docker/login-action@"
UPLOAD_ACTION = "actions/upload-artifact@"
DOWNLOAD_ACTION = "actions/download-artifact@"
CHECKOUT_ACTION = "actions/checkout@"
BUILD_ACTION = "docker/build-push-action@"
SBOM_ACTION = "anchore/sbom-action@"
COSIGN_INSTALLER = "sigstore/cosign-installer@"
IMAGE_ID = "image-id"
SAVE_ID = "save"
HANDOVER_ID = "handover"
LOAD_ID = "load-image"
PUSH_ID = "push"
MAIN_ALIAS_ID = "tag-main"
MAIN_DECISION_ID = "main-decision"
MAIN_ALIAS_ACTION = "cgf-platform/shared-workflows/.github/actions/main-alias@"
DELETE_ID = "delete-handover"
IMAGE_CHECK_ID = "image-check"
SBOM_ID = "sbom"
SIGN_ID = "sign"
ATTEST_ID = "attest"
SBOM_FILE = "${{ runner.temp }}/sbom.spdx.json"
HANDOVER_NAME = "image-${{ github.run_id }}-${{ github.run_attempt }}"
# A re-run of the build job (after a transient failure of the hand-over) uploads again in the same
# run, and an artifact name that already exists in the run fails the upload: the name carries the
# attempt. Nothing reads it by name: the push job reads by the ID the build job reported.
SBOM_NAME = "sbom-${{ inputs.image-name }}.spdx.json-${{ github.run_id }}-${{ github.run_attempt }}"
RECORDED_IMAGE_ID = "${{ needs.build.outputs.image-id }}"
RECORDED_ARTIFACT_ID = "${{ needs.build.outputs.artifact-id }}"
RECORDED_SBOM_ARTIFACT_ID = "${{ needs.build.outputs.sbom-artifact-id }}"
PUSHED_DIGEST = "${{ steps.push.outputs.digest }}"
ALIAS_MOVES_WHEN = "${{ steps.main-decision.outputs.move == 'true' }}"
BUILDER_DEFAULT = re.compile(
    r"paketobuildpacks/builder-noble-java-tiny(?::[A-Za-z0-9._-]+)?@sha256:[0-9a-f]{64}"
)
BUILDER_RENOVATE_HINT = (
    "# renovate: datasource=docker depName=paketobuildpacks/builder-noble-java-tiny"
)

# The registry writes this test recognises, and only these:
# - in a `run:` script (continuation lines joined, comment lines dropped): `docker push`,
#   `docker image push`, `docker manifest push`; `docker build` or `docker buildx build`
#   with `--push`, `push=true` or `type=registry` in the same command; `imagetools create`;
#   bootBuildImage's `--publishImage`; and any use of `crane`, `skopeo` or `oras`, tools
#   whose purpose is moving images, counted as writes even when they only read;
# - in a step's `with:`, a `push` input that is not literally false (`true`, or an
#   expression), or an `outputs` input with `push=true` or `type=registry`.
# A script from the caller's repo, or a build script that publishes by itself, is out of
# its sight; there the build job's lack of any registry credential is the remaining defence.
RUN_REGISTRY_WRITE = re.compile(
    r"\bdocker\s+(?:image\s+|manifest\s+)?push\b"
    r"|\bdocker\s+(?:buildx\s+)?build\b.*(?:--push\b|push=true|type=registry)"
    r"|\bimagetools\s+create\b"
    r"|--publishImage\b"
    r"|\b(?:crane|skopeo|oras)\b"
)
OUTPUTS_THAT_PUSH = re.compile(r"push=true|type=registry")
SECRET_REFERENCE = re.compile(r"\bsecrets\.([A-Za-z_][\w-]*)")
READ_ONLY_PACKAGE_SECRETS = {"GPR_USER", "GPR_KEY"}
# The push step's image-ID guard: SCANNED_ID comes from the build job's record of the ID, and
# before the step's first registry write the script re-reads the tag's image ID, compares it
# with SCANNED_ID (refusing an empty one) and exits 1 on a mismatch.
SCANNED_ID_FROM_RECORD = re.compile(r"\$\{\{\s*needs\.build\.outputs\.image-id\s*\}\}")
GUARD_PARTS = (
    re.compile(r"docker\s+image\s+inspect\s+--format\s+'\{\{\.Id\}\}'\s+\"\$IMAGE:\$TAG\""),
    re.compile(r"-z\s+\"\$SCANNED_ID\""),
    re.compile(r"!=\s*\"\$SCANNED_ID\""),
    re.compile(r"\bexit\s+1\b"),
)
# The load step's guard, in this order: the archive is loaded, the tag's image ID is read,
# an empty expected ID or a different one is refused with an error naming both IDs, exit 1.
LOAD_GUARD_PARTS = (
    re.compile(r"\bgunzip\b[^\n]*\|\s*docker\s+load\b"),
    re.compile(r"docker\s+image\s+inspect\s+--format\s+'\{\{\.Id\}\}'\s+\"\$IMAGE:\$TAG\""),
    re.compile(r"-z\s+\"\$EXPECTED_ID\""),
    re.compile(r"!=\s*\"\$EXPECTED_ID\""),
    re.compile(r"::error\b[^\n]*\$\{?loaded_id\b[^\n]*\$\{?EXPECTED_ID\b"),
    re.compile(r"\bexit\s+1\b"),
)
# A status function in `if:` lets a step or a job run after an earlier one has failed.
RUNS_AFTER_FAILURE = re.compile(r"\b(?:always|failure|cancelled)\s*\(")
EXPRESSION = re.compile(r"\$\{\{")


def job_of(workflow: object, job_id: str) -> dict:
    jobs = workflow.get("jobs") if isinstance(workflow, dict) else None
    job = jobs.get(job_id) if isinstance(jobs, dict) else None
    if not isinstance(job, dict):
        raise ValueError(f"expected a workflow with a job {job_id!r}")
    return job


def steps_of(workflow: object, job_id: str) -> list[dict]:
    steps = job_of(workflow, job_id).get("steps")
    if not isinstance(steps, list) or not all(isinstance(s, dict) for s in steps):
        raise ValueError(f"expected job {job_id!r} to have a list of steps")
    return steps


def all_steps(workflow: object) -> list[dict]:
    """Every step of the workflow, the build job's first, as the same objects."""
    return [step for job_id in (BUILD_JOB, PUSH_JOB) for step in steps_of(workflow, job_id)]


def needs_of(job: dict) -> list:
    needs = job.get("needs")
    return needs if isinstance(needs, list) else [needs]


def workflow_call(workflow: dict) -> dict:
    # Ruby's YAML reads the bare key `on` as the boolean true, which JSON spells "true".
    return (workflow.get("on") or workflow["true"])["workflow_call"]


def grants_id_token(permissions: object) -> bool:
    """Whether a `permissions:` value lets the job mint an OIDC token."""
    if isinstance(permissions, dict):
        return str(permissions.get("id-token")) == "write"
    return permissions == "write-all"


def label(step: dict) -> str:
    return str(step.get("name") or step.get("id") or step.get("uses") or "?")


def uses(step: dict) -> str:
    return str(step.get("uses", ""))


def is_image_id(step: dict) -> bool:
    return step.get("id") == IMAGE_ID


def is_scan(step: dict) -> bool:
    return uses(step).startswith(SCAN_ACTION)


def is_gate(step: dict) -> bool:
    return uses(step).startswith(GATE_ACTION)


def is_handover(step: dict) -> bool:
    return step.get("id") == HANDOVER_ID and uses(step).startswith(UPLOAD_ACTION)


def is_save(step: dict) -> bool:
    return step.get("id") == SAVE_ID


def is_download(step: dict) -> bool:
    return uses(step).startswith(DOWNLOAD_ACTION)


def is_load(step: dict) -> bool:
    return step.get("id") == LOAD_ID


def is_login(step: dict) -> bool:
    return uses(step).startswith(LOGIN_ACTION)


def is_push(step: dict) -> bool:
    return step.get("id") == PUSH_ID


def is_main_alias(step: dict) -> bool:
    return step.get("id") == MAIN_ALIAS_ID


def is_main_decision(step: dict) -> bool:
    return step.get("id") == MAIN_DECISION_ID and uses(step).startswith(MAIN_ALIAS_ACTION)


def is_delete(step: dict) -> bool:
    return step.get("id") == DELETE_ID


def is_cosign_install(step: dict) -> bool:
    return uses(step).startswith(COSIGN_INSTALLER)


def is_sign(step: dict) -> bool:
    return step.get("id") == SIGN_ID


def is_attest(step: dict) -> bool:
    return step.get("id") == ATTEST_ID


def is_sbom_generation(step: dict) -> bool:
    return uses(step).startswith(SBOM_ACTION)


def is_sbom_upload(step: dict) -> bool:
    return step.get("id") == SBOM_ID and uses(step).startswith(UPLOAD_ACTION)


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


def loads_and_checks_the_image_id(step: dict) -> bool:
    env = step.get("env")
    if not isinstance(env, dict) or env.get("EXPECTED_ID") != RECORDED_IMAGE_ID:
        return False
    script = shell_code(str(step.get("run", "")))
    position = 0
    for part in LOAD_GUARD_PARTS:
        found = part.search(script, position)
        if found is None:
            return False
        position = found.end()
    return True


def single_index(
    steps: list[dict], what: str, predicate: Callable[[dict], bool], problems: list[str]
) -> int | None:
    matches = [i for i, step in enumerate(steps) if predicate(step)]
    if len(matches) != 1:
        problems.append(f"expected exactly one {what} step, found {len(matches)}")
        return None
    return matches[0]


def writers_in(steps: list[dict]) -> list[int]:
    return [i for i, step in enumerate(steps) if writes_to_registry(step)]


def listed(steps: list[dict], indexes: list[int]) -> str:
    return ", ".join(f"'{label(steps[i])}'" for i in indexes)


def misordered(steps: list[dict], pairs: tuple[tuple[int, int, str], ...]) -> list[str]:
    return [
        f"'{label(steps[earlier])}' must come before '{label(steps[later])}': {why}"
        for earlier, later, why in pairs
        if earlier > later
    ]


def not_stopping(steps: list[dict], indexes: tuple[int, ...]) -> list[str]:
    return [
        f"'{label(steps[i])}' has continue-on-error; its failure must stop the job"
        for i in indexes
        if is_set(steps[i].get("continue-on-error"))
    ]


def push_job_problems(job: dict) -> list[str]:
    problems: list[str] = []
    if needs_of(job) != [BUILD_JOB]:
        problems.append(
            f"the push job must need exactly the {BUILD_JOB} job, which scans and gates "
            f"(needs: {job.get('needs')!r})"
        )
    condition = str(job.get("if", ""))
    if RUNS_AFTER_FAILURE.search(condition):
        problems.append(f"the push job can run after a failed build (if: {condition})")
    return problems


def build_job_problems(steps: list[dict]) -> list[str]:
    """What, in the build job's steps, would let an unscanned image leave it."""
    problems: list[str] = []
    record = single_index(steps, f"`id: {IMAGE_ID}`", is_image_id, problems)
    scan = single_index(steps, "scan", is_scan, problems)
    gate = single_index(steps, "vulnerability gate", is_gate, problems)
    handover = single_index(steps, f"hand-over `id: {HANDOVER_ID}`", is_handover, problems)
    if record is None or scan is None or gate is None or handover is None:
        return problems

    if any(is_login(step) for step in steps):
        problems.append(
            "the registry login belongs to the push job: the build job holds no registry credential"
        )
    writers = writers_in(steps)
    if writers:
        problems.append(
            "the build job must not write to the registry; writes found in "
            + listed(steps, writers)
        )
    problems += misordered(
        steps,
        (
            (record, scan, "the push compares the image ID recorded before the scan"),
            (scan, gate, "the gate reads the scan's report, and fails without one"),
            (gate, handover, "nothing leaves the build job before the gate has passed"),
        ),
    )
    # A skipped step does not fail the job: a condition on either of these lets the image
    # be handed over, and pushed, though nothing examined it.
    for index in (scan, gate):
        if "if" in steps[index]:
            problems.append(
                f"'{label(steps[index])}' has an `if:`; skipping it would let the push through"
            )
    problems += not_stopping(steps, (scan, gate, handover))
    return problems


def push_steps_problems(steps: list[dict]) -> list[str]:
    """What, in the push job's steps, would push an image that was not scanned."""
    problems: list[str] = []
    download = single_index(steps, "download", is_download, problems)
    load = single_index(steps, f"`id: {LOAD_ID}`", is_load, problems)
    install = single_index(steps, "cosign installer", is_cosign_install, problems)
    login = single_index(steps, "registry login", is_login, problems)
    push = single_index(steps, f"`id: {PUSH_ID}`", is_push, problems)
    alias = single_index(steps, f"`id: {MAIN_ALIAS_ID}`", is_main_alias, problems)
    decision = single_index(steps, f"main-alias decision `id: {MAIN_DECISION_ID}`", is_main_decision, problems)
    sign = single_index(steps, f"`id: {SIGN_ID}`", is_sign, problems)
    attest = single_index(steps, f"`id: {ATTEST_ID}`", is_attest, problems)
    delete = single_index(steps, f"`id: {DELETE_ID}`", is_delete, problems)
    if None in (download, load, install, login, push, alias, decision, sign, attest, delete):
        return problems

    writers = writers_in(steps)
    if writers != [push, alias]:
        problems.append(
            "only the push, then the main alias, may write to the registry; writes found in "
            + listed(steps, writers)
        )
    problems += misordered(
        steps,
        (
            (download, load, "the image is loaded from what was downloaded"),
            (load, login, "the registry credential is written only after the loaded ID is checked"),
            (install, login, "a tool that cannot be installed must stop the job before the registry is touched"),
            (login, push, "the push needs the registry credential"),
            (push, sign, "the signature is of a digest that is pushed"),
            (push, attest, "the attestation is of a digest that is pushed"),
            (sign, alias, "`main` only names a digest that is signed: the image updater deploys it"),
            (attest, alias, "`main` only names a digest whose SBOM is attested: the image updater deploys it"),
            (sign, decision, "the decision is taken once the digest is signed, as late as it can be"),
            (attest, decision, "the decision is taken once the SBOM is attested, as late as it can be"),
            (decision, alias, "the alias moves only on the decision's word"),
            (push, alias, "`main` only moves to a digest that is already pushed"),
            (alias, delete, "the hand-over is deleted only once the image is published"),
        ),
    )
    if delete != len(steps) - 1:
        problems.append(
            f"'{label(steps[delete])}' must be the last step: a re-run of the push job after "
            "a failure needs the hand-over artifact until everything has succeeded"
        )
    problems += not_stopping(steps, (download, load, install, login, push, decision, alias, sign, attest))
    # A skipped decision leaves the alias with no word to wait for: it must always run and
    # always stop the job when it fails, and the alias must wait for it.
    if "if" in steps[decision]:
        problems.append(
            f"'{label(steps[decision])}' has an `if:`; the alias must never move without its decision"
        )
    if str(steps[alias].get("if", "")).strip() != ALIAS_MOVES_WHEN:
        problems.append(
            f"'{label(steps[alias])}' must run only when the decision says so: "
            f"`if: {ALIAS_MOVES_WHEN}`, so that `main` never moves behind a newer publication "
            f"(if: {steps[alias].get('if')!r})"
        )
    # A skipped step does not fail the job: a condition on either of these publishes an
    # image that nothing signed, and the release would only find out later.
    for index in (sign, attest):
        if "if" in steps[index]:
            problems.append(
                f"'{label(steps[index])}' has an `if:`; skipping it would leave a published image unsigned"
            )

    if not loads_and_checks_the_image_id(steps[load]):
        problems.append(
            f"'{label(steps[load])}' lacks the loaded-image guard: EXPECTED_ID from "
            f"`needs.build.outputs.{IMAGE_ID}`, compared with the loaded tag's image ID, an "
            "error naming both IDs and exit 1 on a mismatch"
        )
    if not guards_the_scanned_id(steps[push]):
        problems.append(
            f"'{label(steps[push])}' lacks the image-ID guard: SCANNED_ID from "
            f"`needs.build.outputs.{IMAGE_ID}`, compared with the tag's image ID before the push"
        )
    for index in (push, alias):
        condition = str(steps[index].get("if", ""))
        if RUNS_AFTER_FAILURE.search(condition):
            problems.append(
                f"'{label(steps[index])}' can run after a failed step (if: {condition})"
            )
    return problems


def order_violations(workflow: dict) -> list[str]:
    """The mistakes below, in this workflow, that would let an unscanned image out.

    Checked: the three jobs (the branch job's own rule is tested apart, in
    test_publication_from_anything_but_the_default_branch_is_refused_before_any_code_of_the_caller);
    that the push job needs only the build job and cannot run after a
    failed one; in the build job, the steps that must exist once each, their order, the
    registry writes (see RUN_REGISTRY_WRITE), the login, `if:` on the scan and the gate and
    `continue-on-error` from the scan to the hand-over; in the push job, the steps that must
    exist once each, their order, the registry writes, `continue-on-error`, the loaded-image
    guard (see LOAD_GUARD_PARTS), the push's image-ID guard (see GUARD_PARTS), status
    functions in the `if:` of the push and the alias, any `if:` on the signature, the
    attestation and the main-alias decision, and the alias waiting for that decision. An
    empty list means none was found.
    """
    jobs = workflow.get("jobs") if isinstance(workflow, dict) else None
    if not isinstance(jobs, dict) or set(jobs) != {BRANCH_JOB, BUILD_JOB, PUSH_JOB}:
        return [f"expected exactly the jobs {BRANCH_JOB}, {BUILD_JOB} and {PUSH_JOB}"]
    return (
        push_job_problems(job_of(workflow, PUSH_JOB))
        + build_job_problems(steps_of(workflow, BUILD_JOB))
        + push_steps_problems(steps_of(workflow, PUSH_JOB))
    )


# -- edits a careless change could make --------------------------------------


def locate(workflow: dict, predicate: Callable[[dict], bool]) -> tuple[str, int]:
    found = [
        (job_id, i)
        for job_id in (BUILD_JOB, PUSH_JOB)
        for i, step in enumerate(steps_of(workflow, job_id))
        if predicate(step)
    ]
    assert len(found) == 1, f"expected one matching step, found {len(found)}"
    return found[0]


def edited(workflow: dict, change: Callable[[list[dict]], None]) -> dict:
    """The workflow after `change` edits the fields of its steps (all steps, build job first)."""
    result = copy.deepcopy(workflow)
    change(all_steps(result))
    return result


def index_of(steps: list[dict], predicate: Callable[[dict], bool]) -> int:
    matches = [i for i, step in enumerate(steps) if predicate(step)]
    assert len(matches) == 1, f"expected one matching step, found {len(matches)}"
    return matches[0]


def swapped(workflow: dict, first: Callable[[dict], bool], second: Callable[[dict], bool]) -> dict:
    result = copy.deepcopy(workflow)
    (job_a, a), (job_b, b) = locate(result, first), locate(result, second)
    assert job_a == job_b, "steps of two jobs cannot trade places"
    steps = steps_of(result, job_a)
    steps[a], steps[b] = steps[b], steps[a]
    return result


def with_key(workflow: dict, target: Callable[[dict], bool], key: str, value: object) -> dict:
    result = copy.deepcopy(workflow)
    job_id, i = locate(result, target)
    steps_of(result, job_id)[i][key] = value
    return result


def without(workflow: dict, target: Callable[[dict], bool]) -> dict:
    result = copy.deepcopy(workflow)
    job_id, i = locate(result, target)
    steps_of(result, job_id).pop(i)
    return result


def with_step_before(workflow: dict, target: Callable[[dict], bool], step: dict) -> dict:
    result = copy.deepcopy(workflow)
    job_id, i = locate(result, target)
    steps_of(result, job_id).insert(i, step)
    return result


def moved_before(
    workflow: dict, step: Callable[[dict], bool], target: Callable[[dict], bool]
) -> dict:
    """The step taken out of its job and put in front of `target`, in the target's job."""
    result = copy.deepcopy(workflow)
    job_id, i = locate(result, step)
    moved = steps_of(result, job_id).pop(i)
    target_job, j = locate(result, target)
    steps_of(result, target_job).insert(j, moved)
    return result


def with_job_key(workflow: dict, job_id: str, key: str, value: object) -> dict:
    result = copy.deepcopy(workflow)
    job_of(result, job_id)[key] = value
    return result


def with_condition_text(text: str, step_name: str, condition: list[str]) -> str:
    """The workflow TEXT with `condition` lines added under the step's `- name:` line."""
    marker = f"- name: {step_name}\n"
    assert text.count(marker) == 1, f"expected one step named {step_name!r}"
    position = text.index(marker)
    indent = " " * (position - (text.rfind("\n", 0, position) + 1) + 2)
    end = position + len(marker)
    return text[:end] + "".join(f"{indent}{line}\n" for line in condition) + text[end:]


def comment_above(name: str, step_name: str) -> str:
    """The comment lines right above the step called `step_name`, joined into one text."""
    lines = read_text(name).splitlines()
    marker = f"- name: {step_name}"
    found = [i for i, line in enumerate(lines) if line.strip() == marker]
    assert len(found) == 1, f"expected one step named {step_name!r} in {name}, found {len(found)}"
    comment: list[str] = []
    for line in reversed(lines[: found[0]]):
        if not line.strip().startswith("#"):
            break
        comment.append(line.strip().lstrip("#").strip())
    return " ".join(reversed(comment))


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
        steps = steps_of(read(DOCKER_PUBLISH), BUILD_JOB)
        check = index_of(steps, lambda s: s.get("id") == IMAGE_CHECK_ID)

        self.assertLess(check, index_of(steps, is_image_id))
        self.assertLess(check, index_of(steps, is_scan))
        self.assertFalse(is_set(steps[check].get("continue-on-error")))

    def test_publication_from_anything_but_the_default_branch_is_refused_before_any_code_of_the_caller(self) -> None:
        # main or master, whatever the repository's default branch is (default-branch). Its own
        # job, which the build job needs: reading the branch takes the token, and the build job,
        # which runs the caller's code, never holds one.
        for name in PUBLISH_WORKFLOWS:
            with self.subTest(name):
                workflow = read(name)
                branch = job_of(workflow, BRANCH_JOB)
                only = branch["steps"]

                self.assertEqual({"contents": "read"}, branch["permissions"])
                self.assertEqual(1, len(only))
                self.assertTrue(
                    str(only[0].get("uses", "")).startswith("cgf-platform/shared-workflows/.github/actions/default-branch@")
                )
                self.assertEqual({"github-token": "${{ github.token }}"}, only[0]["with"])
                for job in (branch, only[0]):
                    self.assertNotIn("if", job)
                    self.assertNotIn("continue-on-error", job)
                self.assertEqual(BRANCH_JOB, job_of(workflow, BUILD_JOB).get("needs"))
                self.assertNotIn("if", job_of(workflow, BUILD_JOB))
                self.assertNotIn("refs/heads/main", read_text(name))


class PublishJobsTest(unittest.TestCase):
    """The two jobs: what each holds, and how the image gets from one to the other."""

    def test_the_workflow_grants_nothing_and_has_the_three_jobs(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            with self.subTest(name):
                workflow = read(name)

                self.assertEqual({}, workflow["permissions"])
                self.assertEqual({BRANCH_JOB, BUILD_JOB, PUSH_JOB}, set(workflow["jobs"]))

    def test_build_job_has_no_write_scope(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            with self.subTest(name):
                build = job_of(read(name), BUILD_JOB)

                self.assertEqual({"contents": "read", "packages": "read"}, build["permissions"])
                self.assertFalse(any(is_login(step) for step in build["steps"]))
                self.assertFalse(any(writes_to_registry(step) for step in build["steps"]))
                self.assertLessEqual(
                    set(SECRET_REFERENCE.findall(json.dumps(build))), READ_ONLY_PACKAGE_SECRETS
                )
                self.assertNotIn("github.token", json.dumps(build))

    def test_push_job_holds_the_write_scope_and_no_caller_secret(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            with self.subTest(name):
                push = job_of(read(name), PUSH_JOB)

                self.assertEqual(
                    {
                        "contents": "read",
                        "packages": "write",
                        "id-token": "write",
                        "actions": "write",
                    },
                    push["permissions"],
                )
                # The job's own token logs in and deletes the artifact; no caller secret.
                self.assertLessEqual(set(SECRET_REFERENCE.findall(json.dumps(push))), {"GITHUB_TOKEN"})

    def test_push_job_runs_none_of_the_callers_code(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            with self.subTest(name):
                steps = steps_of(read(name), PUSH_JOB)

                self.assertFalse(any(uses(step).startswith(CHECKOUT_ACTION) for step in steps))
                self.assertFalse(any("./gradlew" in str(step.get("run", "")) for step in steps))

    def test_push_job_waits_for_the_build_and_takes_its_outputs(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            with self.subTest(name):
                workflow = read(name)
                outputs = job_of(workflow, BUILD_JOB)["outputs"]

                self.assertEqual([BUILD_JOB], needs_of(job_of(workflow, PUSH_JOB)))
                self.assertEqual("${{ steps.image-id.outputs.id }}", outputs["image-id"])
                self.assertEqual(
                    "${{ steps.handover.outputs.artifact-id }}", outputs["artifact-id"]
                )

    def test_the_workflow_outputs_are_the_push_jobs(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            with self.subTest(name):
                workflow = read(name)
                outputs = workflow_call(workflow)["outputs"]

                self.assertEqual({"image", "digest"}, set(outputs))
                for output in ("image", "digest"):
                    self.assertEqual(
                        "${{ jobs.push.outputs.%s }}" % output, outputs[output]["value"]
                    )
                    self.assertEqual(
                        "${{ steps.push.outputs.%s }}" % output,
                        job_of(workflow, PUSH_JOB)["outputs"][output],
                    )

    def test_push_job_loads_and_checks_image_id(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            with self.subTest(name):
                steps = steps_of(read(name), PUSH_JOB)
                load = steps[index_of(steps, is_load)]

                self.assertTrue(loads_and_checks_the_image_id(load))
                self.assertLess(index_of(steps, is_download), index_of(steps, is_load))
                self.assertLess(index_of(steps, is_load), index_of(steps, is_login))
                self.assertEqual(
                    RECORDED_IMAGE_ID, steps[index_of(steps, is_push)]["env"]["SCANNED_ID"]
                )

    def test_artifact_name_is_run_unique(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            with self.subTest(name):
                upload = steps_of(read(name), BUILD_JOB)
                upload = upload[index_of(upload, is_handover)]

                self.assertEqual(HANDOVER_NAME, upload["with"]["name"])
                self.assertEqual("1", str(upload["with"]["retention-days"]))
                self.assertEqual("error", upload["with"]["if-no-files-found"])

    def test_push_job_downloads_the_artifact_by_the_id_the_build_reported(self) -> None:
        # By name would break "Re-run failed jobs": the name carries run_attempt, which
        # that re-run increments although the build job, and its upload, is not re-run.
        for name in PUBLISH_WORKFLOWS:
            with self.subTest(name):
                steps = steps_of(read(name), PUSH_JOB)
                download = steps[index_of(steps, is_download)]
                delete = steps[index_of(steps, is_delete)]

                # The image's artifact and the SBOM's, one directory (merge-multiple).
                self.assertEqual(
                    f"{RECORDED_ARTIFACT_ID},{RECORDED_SBOM_ARTIFACT_ID}",
                    download["with"]["artifact-ids"],
                )
                self.assertTrue(is_set(download["with"]["merge-multiple"]))
                self.assertNotIn("name", download["with"])
                self.assertEqual(RECORDED_ARTIFACT_ID, delete["env"]["ARTIFACT_ID"])

    def test_the_handover_is_deleted_last_so_a_rerun_of_the_push_job_finds_it(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            with self.subTest(name):
                steps = steps_of(read(name), PUSH_JOB)

                self.assertEqual(len(steps) - 1, index_of(steps, is_delete))

    def test_the_image_is_saved_as_a_gzip_archive_before_it_is_handed_over(self) -> None:
        save_command = r'docker save "\$IMAGE:\$TAG" \| gzip > "\$RUNNER_TEMP/image\.tar\.gz"'
        for name in PUBLISH_WORKFLOWS:
            with self.subTest(name):
                steps = steps_of(read(name), BUILD_JOB)
                script = shell_code(steps[index_of(steps, is_save)]["run"])
                upload = steps[index_of(steps, is_handover)]

                self.assertIn("set -euo pipefail", script)
                self.assertRegex(script, save_command)
                self.assertEqual("${{ runner.temp }}/image.tar.gz", upload["with"]["path"])
                self.assertLess(index_of(steps, is_gate), index_of(steps, is_save))
                self.assertLess(index_of(steps, is_save), index_of(steps, is_handover))

    def test_push_job_deletes_handover_artifact(self) -> None:
        delete_command = r'gh api -X DELETE "repos/\$GITHUB_REPOSITORY/actions/artifacts/\$ARTIFACT_ID"'
        for name in PUBLISH_WORKFLOWS:
            with self.subTest(name):
                steps = steps_of(read(name), PUSH_JOB)
                delete = steps[index_of(steps, is_delete)]
                script = shell_code(delete["run"])

                self.assertGreater(index_of(steps, is_delete), index_of(steps, is_main_alias))
                self.assertEqual(RECORDED_ARTIFACT_ID, delete["env"]["ARTIFACT_ID"])
                self.assertEqual("${{ github.token }}", delete["env"]["GH_TOKEN"])
                self.assertRegex(script, delete_command)
                # A failed delete is a warning: the artifact expires after one day anyway.
                self.assertIn("::warning", script)
                self.assertFalse(is_set(delete.get("continue-on-error")))
                self.assertNotRegex(script, r"\bexit\s+1\b")

    def test_no_expression_is_written_into_a_script(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            for job_id in (BUILD_JOB, PUSH_JOB):
                for step in steps_of(read(name), job_id):
                    with self.subTest(workflow=name, step=label(step)):
                        self.assertNotRegex(str(step.get("run", "")), EXPRESSION)

    def test_build_record_retention_7_days(self) -> None:
        steps = steps_of(read(DOCKER_PUBLISH), BUILD_JOB)
        build = steps[index_of(steps, lambda s: uses(s).startswith(BUILD_ACTION))]

        self.assertEqual("7", build["env"]["DOCKER_BUILD_RECORD_RETENTION_DAYS"])


class SigningTest(unittest.TestCase):
    """Keyless signing and the SBOM attestation: where they sit, what they hold, what they use."""

    def test_sign_after_push_and_before_alias(self) -> None:
        # The image updater deploys what `main` names: `main` moves only to a signed digest.
        for name in PUBLISH_WORKFLOWS:
            with self.subTest(name):
                steps = steps_of(read(name), PUSH_JOB)
                push = index_of(steps, is_push)
                sign = index_of(steps, is_sign)
                attest = index_of(steps, is_attest)
                alias = index_of(steps, is_main_alias)
                delete = index_of(steps, is_delete)

                self.assertLess(push, sign)
                self.assertLess(sign, attest)
                self.assertLess(attest, alias)
                self.assertLess(alias, delete)
                self.assertEqual(len(steps) - 1, delete)

    def test_the_push_job_timeout_covers_the_worst_case_of_the_retries(self) -> None:
        # cosign's own timeout is 3 minutes per call (`--timeout`, default 3m0s). Each of the
        # two steps makes up to 3 calls and sleeps 10 s then 20 s between them: 9.5 minutes,
        # so 19 minutes for both, before the push itself.
        worst_case_minutes = 2 * (3 * 3 + 30 / 60)
        for name in PUBLISH_WORKFLOWS:
            with self.subTest(name):
                self.assertGreaterEqual(
                    job_of(read(name), PUSH_JOB)["timeout-minutes"], worst_case_minutes
                )

    def test_the_push_job_timeout_leaves_room_for_the_transfer_of_a_large_image_as_well(self) -> None:
        # The 19 minutes of cosign's worst case leave nothing for the download, `docker load` and
        # `docker push` of a 100 to 250 MB image: a timeout there would kill a healthy publication.
        for name in PUBLISH_WORKFLOWS:
            with self.subTest(name):
                self.assertEqual(30, job_of(read(name), PUSH_JOB)["timeout-minutes"])

    def test_only_push_job_has_id_token(self) -> None:
        holders = []
        for path in sorted(WORKFLOWS.glob("*.yml")):
            workflow = read(path.name)
            if grants_id_token(workflow.get("permissions")):
                holders.append((path.name, "<workflow>"))
            for job_id, job in (workflow.get("jobs") or {}).items():
                if grants_id_token(job.get("permissions")):
                    holders.append((path.name, job_id))

        self.assertEqual([(DOCKER_PUBLISH, PUSH_JOB), (SERVICE_PUBLISH, PUSH_JOB)], holders)

    def test_the_build_job_cannot_mint_an_oidc_token_and_the_workflow_grants_nothing(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            with self.subTest(name):
                workflow = read(name)

                self.assertEqual({}, workflow["permissions"])
                self.assertFalse(grants_id_token(job_of(workflow, BUILD_JOB)["permissions"]))
                self.assertEqual("write", job_of(workflow, PUSH_JOB)["permissions"]["id-token"])

    def test_the_signature_and_the_attestation_are_of_the_digest_the_push_reported(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            for step_id in (SIGN_ID, ATTEST_ID):
                with self.subTest(workflow=name, step=step_id):
                    steps = steps_of(read(name), PUSH_JOB)
                    step = steps[index_of(steps, lambda s: s.get("id") == step_id)]

                    self.assertEqual(PUSHED_DIGEST, step["env"]["DIGEST"])
                    self.assertIn('"$IMAGE@$DIGEST"', shell_code(step["run"]))

    def test_cosign_is_installed_before_the_registry_login(self) -> None:
        # So that a cosign that cannot be installed stops the job before anything is published.
        for name in PUBLISH_WORKFLOWS:
            with self.subTest(name):
                steps = steps_of(read(name), PUSH_JOB)

                self.assertLess(index_of(steps, is_load), index_of(steps, is_cosign_install))
                self.assertLess(index_of(steps, is_cosign_install), index_of(steps, is_login))

    def test_the_build_job_installs_no_cosign_and_signs_nothing(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            with self.subTest(name):
                for step in steps_of(read(name), BUILD_JOB):
                    self.assertFalse(is_cosign_install(step))
                    self.assertNotRegex(str(step.get("run", "")), r"\bcosign\b")

    def test_the_sbom_of_the_scanned_image_is_kept_seven_days_and_reported_by_id(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            with self.subTest(name):
                workflow = read(name)
                steps = steps_of(workflow, BUILD_JOB)
                generation = steps[index_of(steps, is_sbom_generation)]
                upload = steps[index_of(steps, is_sbom_upload)]

                self.assertEqual("spdx-json", generation["with"]["format"])
                self.assertEqual("${{ env.IMAGE }}:${{ env.TAG }}", generation["with"]["image"])
                self.assertEqual(SBOM_FILE, generation["with"]["output-file"])
                self.assertFalse(is_set(generation["with"]["upload-artifact"]))
                self.assertEqual(SBOM_FILE, upload["with"]["path"])
                self.assertEqual(SBOM_NAME, upload["with"]["name"])
                self.assertEqual("7", str(upload["with"]["retention-days"]))
                self.assertEqual("error", upload["with"]["if-no-files-found"])
                self.assertEqual(
                    "${{ steps.sbom.outputs.artifact-id }}",
                    job_of(workflow, BUILD_JOB)["outputs"]["sbom-artifact-id"],
                )
                self.assertLess(steps.index(generation), steps.index(upload))
                self.assertLess(index_of(steps, is_scan), steps.index(generation))

    def test_the_sbom_artifact_name_carries_the_run_and_its_attempt_and_nothing_reads_it_by_name(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            with self.subTest(name):
                steps = steps_of(read(name), BUILD_JOB)
                upload = steps[index_of(steps, is_sbom_upload)]

                self.assertTrue(upload["with"]["name"].endswith("-${{ github.run_id }}-${{ github.run_attempt }}"))
                self.assertNotIn("sbom-${{", json.dumps(job_of(read(name), PUSH_JOB)))

    def test_the_sbom_is_attested_so_it_is_not_optional_and_a_failure_to_make_it_stops_the_build(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            with self.subTest(name):
                steps = steps_of(read(name), BUILD_JOB)

                for step in (steps[index_of(steps, is_sbom_generation)], steps[index_of(steps, is_sbom_upload)]):
                    self.assertFalse(is_set(step.get("continue-on-error")), label(step))

    def test_the_push_job_attests_the_sbom_it_downloaded_and_leaves_its_artifact_alone(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            with self.subTest(name):
                steps = steps_of(read(name), PUSH_JOB)
                attest = shell_code(steps[index_of(steps, is_attest)]["run"])
                delete = shell_code(steps[index_of(steps, is_delete)]["run"])

                self.assertIn('--predicate "$RUNNER_TEMP/handover/sbom.spdx.json"', attest)
                self.assertNotIn("sbom", delete.lower())
                self.assertNotIn("sbom", json.dumps(steps[index_of(steps, is_delete)]["env"]).lower())


class MainAliasTest(unittest.TestCase):
    """`main` never moves behind a newer publication: the decision of the main-alias action."""

    OWN_ACTION_REF = re.compile(
        r"^cgf-platform/shared-workflows/\.github/actions/main-alias@v\d+\.\d+\.\d+$"
    )

    def test_the_alias_moves_only_when_the_decision_says_so(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            with self.subTest(name):
                steps = steps_of(read(name), PUSH_JOB)
                decision = steps[index_of(steps, is_main_decision)]
                alias = steps[index_of(steps, is_main_alias)]

                self.assertRegex(uses(decision), self.OWN_ACTION_REF)
                self.assertEqual(
                    {"image": "${{ env.IMAGE }}", "github-token": "${{ github.token }}"},
                    decision["with"],
                )
                self.assertEqual(ALIAS_MOVES_WHEN, alias["if"].strip())
                self.assertNotIn("if", decision)
                self.assertFalse(is_set(decision.get("continue-on-error")))

    def test_the_decision_is_taken_after_the_signature_and_the_attestation_and_right_before_the_alias(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            with self.subTest(name):
                steps = steps_of(read(name), PUSH_JOB)
                decision = index_of(steps, is_main_decision)

                self.assertLess(index_of(steps, is_sign), decision)
                self.assertLess(index_of(steps, is_attest), decision)
                self.assertEqual(decision + 1, index_of(steps, is_main_alias))

    def test_a_skipped_alias_still_lets_the_handover_be_deleted_last(self) -> None:
        # A skipped step counts as a success for the steps after it, so the job ends green and
        # the artifact is deleted, when main stays on a newer commit.
        for name in PUBLISH_WORKFLOWS:
            with self.subTest(name):
                steps = steps_of(read(name), PUSH_JOB)

                self.assertNotIn("if", steps[index_of(steps, is_delete)])
                self.assertEqual(len(steps) - 1, index_of(steps, is_delete))

    def test_the_alias_step_itself_still_checks_what_main_resolves_to(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            with self.subTest(name):
                steps = steps_of(read(name), PUSH_JOB)
                alias = steps[index_of(steps, is_main_alias)]
                script = shell_code(alias["run"])

                self.assertEqual(PUSHED_DIGEST, alias["env"]["DIGEST"])
                self.assertIn('docker tag "$IMAGE:$TAG" "$IMAGE:main"', script)
                self.assertIn('docker push "$IMAGE:main"', script)
                self.assertRegex(script, r'"\$moved" != "\$DIGEST"')

    def test_the_failure_messages_say_a_rerun_never_moves_main_behind_a_newer_publication(self) -> None:
        # The annotation tells the reader to re-run the failed jobs; it must not suggest that
        # the re-run puts `main` back on an older commit. No backtick: the text is a shell string.
        for name in PUBLISH_WORKFLOWS:
            for step_id in (SIGN_ID, ATTEST_ID):
                with self.subTest(workflow=name, step=step_id):
                    steps = steps_of(read(name), PUSH_JOB)
                    script = steps[index_of(steps, lambda s: s.get("id") == step_id)]["run"]
                    error = next(line for line in script.splitlines() if "::error" in line)

                    self.assertRegex(error, r"Re-run the failed jobs")
                    self.assertRegex(error, r"a re-run never moves main behind a newer publication")
                    self.assertNotIn("`", error)


class PushJobScriptsTest(unittest.TestCase):
    """The push job's load, sign, attest and delete scripts, run for real with `docker`, `cosign`,
    `sleep` and `gh` faked."""

    SCANNED = "sha256:" + "a" * 64
    OTHER = "sha256:" + "b" * 64

    def run_script(
        self, step_id: str, fakes: dict[str, str], env: dict[str, str], name: str = SERVICE_PUBLISH
    ) -> subprocess.CompletedProcess:
        steps = steps_of(read(name), PUSH_JOB)
        script = steps[index_of(steps, lambda s: s.get("id") == step_id)]["run"]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            bin_dir = tmp_path / "bin"
            bin_dir.mkdir()
            for command, body in fakes.items():
                fake = bin_dir / command
                fake.write_text("#!/bin/sh\n" + body)
                fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
            handover = tmp_path / "handover"
            handover.mkdir()
            (handover / "image.tar.gz").write_bytes(gzip.compress(b"an image archive"))
            full_env = {
                "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                "RUNNER_TEMP": tmp,
                "IMAGE": "ghcr.io/o/app",
                "TAG": "main-abc",
                "GITHUB_REPOSITORY": "o/caller",
                **env,
            }
            return subprocess.run(
                ["bash", "-e", "-c", script], env=full_env, capture_output=True, text=True,
                timeout=60, check=False,
            )

    def load(self, loaded_id: str, expected_id: str, name: str = SERVICE_PUBLISH):
        fake_docker = (
            'case "$1" in\n'
            "  load) cat > /dev/null ;;\n"
            f"  image) echo '{loaded_id}' ;;\n"
            "esac\n"
        )
        return self.run_script("load-image", {"docker": fake_docker}, {"EXPECTED_ID": expected_id}, name)

    def test_the_scanned_image_loads_and_the_job_goes_on(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            with self.subTest(name):
                self.assertEqual(0, self.load(self.SCANNED, self.SCANNED, name).returncode)

    def test_a_loaded_image_with_another_id_stops_the_job_and_names_both_ids(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            with self.subTest(name):
                done = self.load(self.OTHER, self.SCANNED, name)

                self.assertEqual(1, done.returncode)
                self.assertRegex(done.stdout, r"::error[^\n]*" + self.OTHER + r"[^\n]*" + self.SCANNED)

    def test_an_unrecorded_scanned_id_stops_the_job(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            with self.subTest(name):
                self.assertEqual(1, self.load(self.OTHER, "", name).returncode)

    def test_an_archive_that_cannot_be_decompressed_stops_the_job(self) -> None:
        steps = steps_of(read(SERVICE_PUBLISH), PUSH_JOB)
        script = steps[index_of(steps, is_load)]["run"]
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "handover").mkdir()
            (Path(tmp) / "handover" / "image.tar.gz").write_bytes(b"not gzip")
            bin_dir = Path(tmp) / "bin"
            bin_dir.mkdir()
            fake = bin_dir / "docker"
            fake.write_text("#!/bin/sh\ncat > /dev/null\necho sha256:x\n")
            fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
            env = {
                "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "RUNNER_TEMP": tmp,
                "IMAGE": "i", "TAG": "t", "EXPECTED_ID": "sha256:x",
            }

            done = subprocess.run(["bash", "-e", "-c", script], env=env, capture_output=True, text=True)

        self.assertNotEqual(0, done.returncode)

    def delete(self, gh_body: str, artifact_id: str = "42", name: str = SERVICE_PUBLISH):
        calls = tempfile.NamedTemporaryFile("r", suffix=".calls")
        self.addCleanup(calls.close)
        fake_gh = f'echo "$@" >> {calls.name}\n{gh_body}\n'
        done = self.run_script(
            "delete-handover", {"gh": fake_gh}, {"ARTIFACT_ID": artifact_id, "GH_TOKEN": "x"}, name
        )
        return done, calls.read()

    def test_the_artifact_is_deleted_by_its_id_in_the_callers_repository(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            with self.subTest(name):
                done, calls = self.delete("exit 0", name=name)

                self.assertEqual(0, done.returncode)
                self.assertEqual("api -X DELETE repos/o/caller/actions/artifacts/42\n", calls)
                self.assertNotIn("::warning", done.stdout)

    def test_a_failed_delete_is_a_warning_not_a_failure(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            with self.subTest(name):
                done, _ = self.delete("exit 1", name=name)

                self.assertEqual(0, done.returncode)
                self.assertRegex(done.stdout, r"::warning[^\n]*42")

    def test_no_artifact_id_is_a_warning_and_nothing_is_called(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            with self.subTest(name):
                done, calls = self.delete("exit 0", artifact_id="", name=name)

                self.assertEqual(0, done.returncode)
                self.assertIn("::warning", done.stdout)
                self.assertEqual("", calls)

    SIGN_STEPS = (
        (SIGN_ID, r"^sign --yes ghcr\.io/o/app@sha256:a{64}$"),
        (
            ATTEST_ID,
            r"^attest --yes --type spdxjson --predicate \S+/handover/sbom\.spdx\.json "
            r"ghcr\.io/o/app@sha256:a{64}$",
        ),
    )

    def cosign(self, step_id: str, succeeds_on_call: int | None, name: str = SERVICE_PUBLISH):
        """Run a signing step against a cosign that fails until call number `succeeds_on_call`
        (always, when None). Returns the result, the cosign calls and the sleeps."""
        calls = tempfile.NamedTemporaryFile("r", suffix=".calls")
        sleeps = tempfile.NamedTemporaryFile("r", suffix=".sleeps")
        self.addCleanup(calls.close)
        self.addCleanup(sleeps.close)
        verdict = (
            "exit 1"
            if succeeds_on_call is None
            else f'n=$(wc -l < {calls.name}); [ "$((n))" -ge {succeeds_on_call} ]'
        )
        fakes = {
            "cosign": f'echo "$@" >> {calls.name}\n{verdict}\n',
            "sleep": f'echo "$@" >> {sleeps.name}\n',
        }
        done = self.run_script(step_id, fakes, {"DIGEST": self.SCANNED}, name)
        return done, calls.read().splitlines(), sleeps.read().splitlines()

    def test_the_digest_is_signed_and_its_sbom_attested_keyless_with_no_prompt(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            for step_id, expected in self.SIGN_STEPS:
                with self.subTest(workflow=name, step=step_id):
                    done, calls, sleeps = self.cosign(step_id, 1, name)

                    self.assertEqual(0, done.returncode, done.stderr)
                    self.assertEqual(1, len(calls), calls)
                    self.assertRegex(calls[0], expected)
                    self.assertEqual([], sleeps)

    def test_a_transient_failure_is_retried_after_a_pause_and_the_job_goes_on(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            for step_id, expected in self.SIGN_STEPS:
                with self.subTest(workflow=name, step=step_id):
                    done, calls, sleeps = self.cosign(step_id, 3, name)

                    self.assertEqual(0, done.returncode, done.stderr)
                    self.assertEqual(3, len(calls), calls)
                    self.assertEqual(2, len(sleeps), sleeps)
                    self.assertTrue(all(1 <= int(seconds) <= 60 for seconds in sleeps), sleeps)
                    for call in calls:
                        self.assertRegex(call, expected)

    def test_a_failure_that_persists_fails_the_job_after_three_attempts_and_names_the_digest(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            for step_id, _ in self.SIGN_STEPS:
                with self.subTest(workflow=name, step=step_id):
                    done, calls, sleeps = self.cosign(step_id, None, name)

                    self.assertEqual(1, done.returncode)
                    self.assertEqual(3, len(calls), calls)
                    self.assertEqual(2, len(sleeps), sleeps)
                    self.assertRegex(done.stdout, r"::error[^\n]*" + self.SCANNED)
                    # The message says `main` has not moved; a backtick in it would run a command.
                    self.assertRegex(done.stdout, r"::error[^\n]*main alias has not moved")
                    self.assertEqual("", done.stderr)


class CommentsTellTheTruthTest(unittest.TestCase):
    """A comment that overclaims is read as a guarantee: these pin what the code does."""

    def test_the_sbom_is_generated_and_kept_before_the_gate_and_the_comment_says_so(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            with self.subTest(name):
                steps = steps_of(read(name), BUILD_JOB)
                comment = comment_above(name, "Generate SBOM")

                self.assertLess(index_of(steps, is_sbom_generation), index_of(steps, is_sbom_upload))
                self.assertLess(index_of(steps, is_sbom_upload), index_of(steps, is_gate))
                self.assertIn("before the gate", comment)
                self.assertNotIn("even when the gate fails", comment)

    def test_the_builder_comment_says_what_is_pinned_and_what_is_not(self) -> None:
        comment = comment_above(SERVICE_PUBLISH, "Build, test and package image")

        self.assertIn("builder and its buildpacks are pinned", comment)
        self.assertRegex(comment, r"run image[^.]*(?:not pinned|resolved)")
        self.assertRegex(comment, r"`--builder` names the pinned builder and overrides any builder the service's build script sets")


class BuilderTest(unittest.TestCase):
    def test_builder_pinned_by_digest(self) -> None:
        workflow = read(SERVICE_PUBLISH)
        builder = workflow_call(workflow)["inputs"]["builder"]
        steps = steps_of(workflow, BUILD_JOB)
        gradle = steps[index_of(steps, lambda s: "bootBuildImage" in str(s.get("run", "")))]

        self.assertEqual("string", builder["type"])
        self.assertFalse(builder["required"])
        self.assertRegex(builder["default"], BUILDER_DEFAULT)
        self.assertEqual("${{ inputs.builder }}", gradle["env"]["BUILDER"])
        self.assertIn('--builder "$BUILDER"', shell_code(gradle["run"]))

    def test_builder_default_carries_the_hint_renovate_reads(self) -> None:
        lines = read_text(SERVICE_PUBLISH).splitlines()
        default = next(
            i for i, line in enumerate(lines) if line.strip().startswith("default: paketobuildpacks/")
        )

        self.assertEqual(BUILDER_RENOVATE_HINT, lines[default - 1].strip())

    def test_docker_publish_takes_no_builder(self) -> None:
        self.assertNotIn("builder", workflow_call(read(DOCKER_PUBLISH))["inputs"])


class OrderCheckCatchesMistakesTest(unittest.TestCase):
    """The red path: each edit below would publish an unscanned image, and must be caught."""

    def assert_caught(self, workflow: dict, cause: str) -> None:
        problems = order_violations(workflow)
        self.assertTrue(any(cause in p for p in problems), f"{cause!r} not in {problems}")

    def test_push_job_that_does_not_wait_for_the_build_is_caught(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            for case, needs in (("no needs", None), ("another job", "other"), ("two", ["build", "x"])):
                with self.subTest(workflow=name, case=case):
                    workflow = read(name)
                    if needs is None:
                        del job_of(workflow, PUSH_JOB)["needs"]
                    else:
                        job_of(workflow, PUSH_JOB)["needs"] = needs

                    self.assert_caught(workflow, "must need exactly the build job")

    def test_push_job_that_runs_after_a_failed_build_is_caught(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            for condition in ("${{ always() }}", "${{ !cancelled() }}", "${{ failure() }}"):
                with self.subTest(workflow=name, condition=condition):
                    self.assert_caught(
                        with_job_key(read(name), PUSH_JOB, "if", condition),
                        "can run after a failed build",
                    )

    def test_gate_swapped_with_the_handover_is_caught(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            with self.subTest(name):
                self.assert_caught(
                    swapped(read(name), is_gate, is_handover), "nothing leaves the build job"
                )

    def test_login_in_the_build_job_is_caught(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            with self.subTest(name):
                self.assert_caught(
                    moved_before(read(name), is_login, is_gate),
                    "the build job holds no registry credential",
                )

    def test_login_before_the_loaded_image_is_checked_is_caught(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            with self.subTest(name):
                self.assert_caught(
                    swapped(read(name), is_load, is_login), "written only after the loaded ID"
                )

    def test_main_alias_moved_before_the_push_is_caught(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            with self.subTest(name):
                self.assert_caught(
                    swapped(read(name), is_push, is_main_alias), "`main` only moves"
                )

    def test_delete_before_the_alias_is_caught(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            with self.subTest(name):
                self.assert_caught(
                    swapped(read(name), is_main_alias, is_delete),
                    "deleted only once the image is published",
                )

    def test_a_step_after_the_delete_is_caught(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            with self.subTest(name):
                workflow = read(name)
                steps_of(workflow, PUSH_JOB).append({"name": "Sign", "run": "echo sign"})

                self.assert_caught(workflow, "must be the last step")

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

    def test_load_without_the_loaded_image_guard_is_caught(self) -> None:
        def drop_env(steps: list[dict]) -> None:
            del steps[index_of(steps, is_load)]["env"]["EXPECTED_ID"]

        def read_another_id(steps: list[dict]) -> None:
            steps[index_of(steps, is_load)]["env"]["EXPECTED_ID"] = "${{ steps.scan.outputs.id }}"

        def edit_script(old: str, new: str) -> Callable[[list[dict]], None]:
            def change(steps: list[dict]) -> None:
                load = steps[index_of(steps, is_load)]
                assert old in load["run"], f"{old!r} not in the load script"
                load["run"] = load["run"].replace(old, new)

            return change

        cases = {
            "EXPECTED_ID env removed": drop_env,
            "EXPECTED_ID from another step": read_another_id,
            "comparison removed": edit_script('!= "$EXPECTED_ID"', "!= x"),
            "error no longer reported": edit_script("::error", "::warning"),
            "archive not loaded": edit_script("docker load", "cat"),
        }
        for name in PUBLISH_WORKFLOWS:
            for case, change in cases.items():
                with self.subTest(workflow=name, case=case):
                    self.assert_caught(edited(read(name), change), "loaded-image guard")

    def test_gate_before_the_scan_is_caught(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            with self.subTest(name):
                self.assert_caught(
                    swapped(read(name), is_scan, is_gate), "the gate reads the scan's report"
                )

    def test_missing_gate_is_caught(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            with self.subTest(name):
                self.assertIn(
                    "expected exactly one vulnerability gate step, found 0",
                    order_violations(without(read(name), is_gate)),
                )

    def test_missing_handover_or_download_is_caught(self) -> None:
        cases = (
            ("handover", is_handover, "expected exactly one hand-over `id: handover` step, found 0"),
            ("download", is_download, "expected exactly one download step, found 0"),
        )
        for name in PUBLISH_WORKFLOWS:
            for case, predicate, expected in cases:
                with self.subTest(workflow=name, case=case):
                    self.assertIn(expected, order_violations(without(read(name), predicate)))

    def test_condition_on_the_scan_or_the_gate_is_caught(self) -> None:
        cases = {
            "gate, if false": ("Gate on vulnerabilities", ["if: ${{ false }}"]),
            "gate, if on an input": (
                "Gate on vulnerabilities",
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

    def test_continue_on_error_from_the_scan_to_the_alias_is_caught(self) -> None:
        targets = {
            "scan": is_scan,
            "gate": is_gate,
            "handover": is_handover,
            "download": is_download,
            "load": is_load,
            "login": is_login,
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
            return uses(step).startswith(BUILD_ACTION)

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
                self.assert_caught(
                    edited(read(name), change), "the build job must not write to the registry"
                )

    def test_registry_write_in_the_build_job_is_caught(self) -> None:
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
                        with_step_before(read(name), is_gate, sneaky),
                        "the build job must not write to the registry",
                    )

    def test_registry_write_in_the_push_job_besides_the_push_is_caught(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            with self.subTest(name):
                sneaky = {"name": "Sneaky", "run": 'docker push "$IMAGE:other"'}

                self.assert_caught(
                    with_step_before(read(name), is_push, sneaky),
                    "only the push, then the main alias",
                )

    def test_alias_that_moves_without_its_decision_is_caught(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            for case, condition in (
                ("no condition", None),
                ("another condition", "${{ steps.main-decision.outputs.move != 'false' }}"),
                ("always", "${{ always() }}"),
                ("the wrong step", "${{ steps.push.outputs.move == 'true' }}"),
            ):
                with self.subTest(workflow=name, case=case):
                    workflow = read(name)
                    alias = steps_of(workflow, PUSH_JOB)[index_of(steps_of(workflow, PUSH_JOB), is_main_alias)]
                    if condition is None:
                        alias.pop("if", None)
                    else:
                        alias["if"] = condition

                    self.assert_caught(workflow, "must run only when the decision says so")

    def test_a_decision_that_is_missing_or_after_the_alias_is_caught(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            with self.subTest(workflow=name, case="missing"):
                self.assert_caught(
                    without(read(name), is_main_decision), "expected exactly one main-alias decision"
                )
            with self.subTest(workflow=name, case="after the alias"):
                self.assert_caught(
                    swapped(read(name), is_main_decision, is_main_alias), "the alias moves only on the decision's word"
                )

    def test_a_decision_taken_before_the_signature_or_the_attestation_is_caught(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            for target, predicate in (("sign", is_sign), ("attest", is_attest)):
                with self.subTest(workflow=name, step=target):
                    self.assert_caught(
                        swapped(read(name), is_main_decision, predicate), "the decision is taken once"
                    )

    def test_a_decision_that_can_be_skipped_or_whose_failure_is_ignored_is_caught(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            with self.subTest(workflow=name, case="if"):
                self.assert_caught(
                    with_key(read(name), is_main_decision, "if", "${{ github.event_name == 'push' }}"),
                    "the alias must never move without its decision",
                )
            with self.subTest(workflow=name, case="continue-on-error"):
                self.assert_caught(
                    with_key(read(name), is_main_decision, "continue-on-error", True),
                    "its failure must stop the job",
                )

    def test_alias_moved_before_the_signature_or_the_attestation_is_caught(self) -> None:
        cases = (
            ("sign", is_sign, "`main` only names a digest that is signed"),
            ("attest", is_attest, "`main` only names a digest whose SBOM is attested"),
        )
        for name in PUBLISH_WORKFLOWS:
            for step, predicate, expected in cases:
                with self.subTest(workflow=name, step=step):
                    self.assert_caught(swapped(read(name), is_main_alias, predicate), expected)

    def test_signature_or_attestation_after_the_delete_is_caught(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            for step, predicate in (("sign", is_sign), ("attest", is_attest)):
                with self.subTest(workflow=name, step=step):
                    problems = order_violations(swapped(read(name), predicate, is_delete))

                    self.assertTrue(any("must be the last step" in p for p in problems), problems)
                    self.assertTrue(any("`main` only names a digest" in p for p in problems), problems)

    def test_missing_installer_signature_or_attestation_is_caught(self) -> None:
        cases = (
            ("installer", is_cosign_install, "expected exactly one cosign installer step, found 0"),
            ("signature", is_sign, "expected exactly one `id: sign` step, found 0"),
            ("attestation", is_attest, "expected exactly one `id: attest` step, found 0"),
        )
        for name in PUBLISH_WORKFLOWS:
            for case, predicate, expected in cases:
                with self.subTest(workflow=name, case=case):
                    self.assertIn(expected, order_violations(without(read(name), predicate)))

    def test_signature_or_attestation_before_the_push_is_caught(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            for step, predicate in (("sign", is_sign), ("attest", is_attest)):
                with self.subTest(workflow=name, step=step):
                    self.assert_caught(
                        swapped(read(name), is_push, predicate), "is of a digest that is pushed"
                    )

    def test_installer_after_the_login_is_caught(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            with self.subTest(name):
                self.assert_caught(
                    swapped(read(name), is_cosign_install, is_login),
                    "must stop the job before the registry is touched",
                )

    def test_continue_on_error_on_the_installer_signature_or_attestation_is_caught(self) -> None:
        targets = {"installer": is_cosign_install, "signature": is_sign, "attestation": is_attest}
        for name in PUBLISH_WORKFLOWS:
            for target, predicate in targets.items():
                with self.subTest(workflow=name, step=target):
                    self.assert_caught(
                        with_key(read(name), predicate, "continue-on-error", True),
                        "continue-on-error",
                    )

    def test_condition_on_the_signature_or_the_attestation_is_caught(self) -> None:
        for name in PUBLISH_WORKFLOWS:
            for target, predicate in (("signature", is_sign), ("attestation", is_attest)):
                for condition in ("${{ false }}", "${{ inputs.image-name != 'x' }}", "${{ always() }}"):
                    with self.subTest(workflow=name, step=target, condition=condition):
                        self.assert_caught(
                            with_key(read(name), predicate, "if", condition),
                            "would leave a published image unsigned",
                        )

    def test_an_id_token_in_any_form_is_recognised(self) -> None:
        self.assertTrue(grants_id_token({"contents": "read", "id-token": "write"}))
        self.assertTrue(grants_id_token("write-all"))
        self.assertFalse(grants_id_token({"contents": "read", "id-token": "none"}))
        self.assertFalse(grants_id_token({"contents": "read"}))
        self.assertFalse(grants_id_token("read-all"))
        self.assertFalse(grants_id_token(None))


if __name__ == "__main__":
    unittest.main()
