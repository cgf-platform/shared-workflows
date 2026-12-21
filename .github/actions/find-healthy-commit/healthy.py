#!/usr/bin/env python3
"""Find the commit of `main` that already ran healthy in development.

A product publishes every push to `main` as `main-<sha>`, and the cluster reports the commit
status `dev/healthy` on the commit once that image runs healthy. A release promotes the image
of such a commit to a version without rebuilding it, so the commit it promotes is the newest
one carrying `dev/healthy` in state `success`, or the commit the person asked for, and only if
that one carries it.

A commit's status of one context is the LATEST one: GitHub's combined status keeps one status
per context, and a `failure` reported after a `success` means the commit no longer runs
healthy. `latest_status` applies that rule itself, so that a list of statuses that keeps the
history gives the same answer as the combined status.

`find` is pure. `main` is the command line that the action calls: it reads what the action
fetched, writes the commit it found to `$GITHUB_OUTPUT`, and refuses with an error annotation.

Inputs (environment):
  COMMITS_FILE    the SHAs of the commits searched, one per line, newest first
  STATUSES_DIR    for each commit fetched, `<sha>.json`: GitHub's combined status of the commit
                  (a commit with no file has no statuses)
  WANTED_COMMIT   the full SHA to release; empty takes the newest healthy commit
  GITHUB_OUTPUT   file receiving the `commit` output
"""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

HEALTHY_CONTEXT = "dev/healthy"
HEALTHY_STATE = "success"
FULL_SHA = re.compile(r"[0-9a-f]{40}")


def find(commits: Sequence[str], statuses: Mapping[str, Sequence[dict]], wanted: str | None) -> str:
    """The commit to release: `wanted` if it carries dev/healthy, else the newest of `commits` that does.

    `commits` are the commits searched, newest first; `statuses` maps a commit to its statuses.
    A commit with no entry has none. Raises ValueError when `wanted` is not a full 40-digit SHA,
    and LookupError, in a message that names the commit, when `wanted` is not among `commits` or
    does not carry dev/healthy in state success, or when none of `commits` does.
    """
    if wanted:
        return check_wanted(commits, statuses, wanted)
    for commit in commits:
        if is_healthy(statuses.get(commit, [])):
            return commit
    raise LookupError(
        f"none of the last {len(commits)} commits of main carries the commit status "
        f"{HEALTHY_CONTEXT} in state {HEALTHY_STATE}: the cluster has not reported any of them "
        f"healthy. Release a commit once it runs healthy in development."
    )


def check_wanted(commits: Sequence[str], statuses: Mapping[str, Sequence[dict]], wanted: str) -> str:
    if not FULL_SHA.fullmatch(wanted):
        raise ValueError(
            f"commit {wanted!r} is not a full 40-digit lowercase hexadecimal SHA: a branch, a "
            f"short SHA or a revision could name another commit than the one that ran healthy"
        )
    if wanted not in commits:
        raise LookupError(
            f"commit {wanted} is not among the last {len(commits)} commits of main, so it is "
            f"not known to have run healthy"
        )
    latest = latest_status(statuses.get(wanted, []))
    if latest is None or latest.get("state") != HEALTHY_STATE:
        reported = f"its latest {HEALTHY_CONTEXT} status is {latest.get('state')!r}" if latest else (
            f"it carries no {HEALTHY_CONTEXT} status"
        )
        raise LookupError(
            f"commit {wanted} does not carry the commit status {HEALTHY_CONTEXT} in state "
            f"{HEALTHY_STATE}: {reported}"
        )
    return wanted


def is_healthy(statuses: Sequence[dict]) -> bool:
    latest = latest_status(statuses)
    return latest is not None and latest.get("state") == HEALTHY_STATE


def latest_status(statuses: Sequence[dict]) -> dict | None:
    """The latest `dev/healthy` status in `statuses`, or None.

    Later is by `created_at`, then by `id`. A status with neither is ordered by its place in
    the list, which GitHub returns newest first: of two equal ones the earlier one wins.
    """
    latest: dict | None = None
    for status in statuses:
        if status.get("context") != HEALTHY_CONTEXT:
            continue
        if latest is None or recency(status) > recency(latest):
            latest = status
    return latest


def recency(status: dict) -> tuple[str, int]:
    created_at = status.get("created_at")
    identifier = status.get("id")
    return (
        created_at if isinstance(created_at, str) else "",
        identifier if isinstance(identifier, int) and not isinstance(identifier, bool) else 0,
    )


class InputError(Exception):
    """A file that the action fetched is not what the API returns."""


def read_commits(path: Path) -> list[str]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as error:
        raise InputError(f"cannot read the list of commits {path}: {error}") from error
    for line in lines:
        if not FULL_SHA.fullmatch(line):
            raise InputError(f"the list of commits {path} holds {line!r}, which is not a full commit SHA")
    return lines


def read_statuses(directory: Path, commits: Sequence[str]) -> dict[str, list[dict]]:
    statuses: dict[str, list[dict]] = {}
    for commit in commits:
        path = directory / f"{commit}.json"
        if not path.is_file():
            continue
        statuses[commit] = statuses_of(path)
    return statuses


def statuses_of(path: Path) -> list[dict]:
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise InputError(f"{path.name} is not the JSON that GitHub returns for a combined status: {error}") from error
    listed = body.get("statuses") if isinstance(body, dict) else None
    if not isinstance(listed, list) or not all(isinstance(status, dict) for status in listed):
        raise InputError(f"{path.name} has no list of status objects under 'statuses'")
    return listed


def fail(message: str) -> int:
    print(f"::error title=No healthy commit::{message}")
    return 1


def main(environ: Mapping[str, str] = os.environ) -> int:
    missing = [name for name in ("COMMITS_FILE", "STATUSES_DIR", "GITHUB_OUTPUT") if not environ.get(name)]
    if missing:
        return fail(f"{', '.join(missing)} not provided to the finder.")
    try:
        commits = read_commits(Path(environ["COMMITS_FILE"]))
        statuses = read_statuses(Path(environ["STATUSES_DIR"]), commits)
        commit = find(commits, statuses, environ.get("WANTED_COMMIT", ""))
    except (InputError, LookupError, ValueError) as error:
        return fail(str(error))
    with open(environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        output.write(f"commit={commit}\n")
    print(f"Releasing from commit {commit}, which carries {HEALTHY_CONTEXT}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
