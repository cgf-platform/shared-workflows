#!/usr/bin/env python3
"""Decide whether the `main` alias of an image moves to the commit that was just published.

The image updater deploys whatever `main` names. A publication moves `main` to its own image
once that image is pushed, signed and attested, but a run can finish after a newer one: a
publication that failed at signing and is re-run later would put `main` back on its older
commit, and the updater would deploy older code. So `main` moves only forward.

The commit that `main` names is the `org.opencontainers.image.revision` label of its image,
which the publish workflows assert. GitHub says how the commit just published relates to it:
the compare API's `status` of `<main's commit>...<this commit>` is `ahead` (this commit is
newer), `identical`, `behind` (main names a newer commit) or `diverged`. `main` moves on
`ahead` and `identical` and stays on the other two; the image is pushed and signed either way,
so staying is not a failure. With no `main` yet, or a `main` that names no commit, there is
nothing to protect and `main` moves. Any error, from the registry (other than "not found") or
from the API, fails: moving blindly is the mistake this prevents.

`decide` and `revision_of` are pure. `main` is the command line that the action calls.

Inputs (environment):
  IMAGE              image without tag or digest, ghcr.io/<owner>/<name>
  GITHUB_SHA         the commit just published (set by the runner)
  GITHUB_REPOSITORY  the repository whose commits are compared (set by the runner)
  GH_TOKEN           a token that can read the repository's commits (`contents: read`)
  GITHUB_OUTPUT      file receiving `move`, `true` or `false`
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Mapping

REVISION_LABEL = "org.opencontainers.image.revision"
FULL_SHA = re.compile(r"[0-9a-f]{40}")
MOVES_ON = {"ahead", "identical"}
STAYS_ON = {"behind", "diverged"}
REQUIRED = ("IMAGE", "GITHUB_SHA", "GITHUB_REPOSITORY", "GITHUB_OUTPUT")
NOT_FOUND = re.compile(r": not found$")

Run = Callable[..., subprocess.CompletedProcess]


class AliasError(Exception):
    """Something that stops the publication rather than let `main` move blindly."""


def decide(status: str) -> bool:
    """Whether `main` moves, given the compare API's status of `<main's commit>...<this commit>`."""
    if status in MOVES_ON:
        return True
    if status in STAYS_ON:
        return False
    raise ValueError(
        f"GitHub answered {status!r} for the status of the comparison; expected one of "
        f"{', '.join(sorted(MOVES_ON | STAYS_ON))}"
    )


def revision_of(image: object) -> str:
    """The revision label of an image config, or "" if it has none.

    `image` is what `docker buildx imagetools inspect --format '{{json .Image}}'` prints: the
    config of one image, or for an index a map from platform to config. The first config with
    a revision label gives it.
    """
    if not isinstance(image, dict):
        return ""
    configs = [image] if "config" in image else list(image.values())
    for config in configs:
        revision = label_of(config)
        if revision:
            return revision
    return ""


def label_of(image_config: object) -> str:
    config = image_config.get("config") if isinstance(image_config, dict) else None
    labels = config.get("Labels") if isinstance(config, dict) else None
    revision = labels.get(REVISION_LABEL) if isinstance(labels, dict) else None
    return revision if isinstance(revision, str) else ""


def one_line(text: str) -> str:
    return " ".join(text.split())


def read_main_revision(image: str, run: Run = subprocess.run) -> str:
    """The commit that `<image>:main` names, "" when there is no `main` or it names none."""
    done = run(
        ["docker", "buildx", "imagetools", "inspect", f"{image}:main", "--format", "{{json .Image}}"],
        capture_output=True, text=True, check=False,
    )
    if done.returncode != 0:
        if NOT_FOUND.search(done.stderr.strip()):
            return ""
        raise AliasError(f"cannot read {image}:main from the registry: {one_line(done.stderr)}")
    try:
        document = json.loads(done.stdout)
    except ValueError as error:
        raise AliasError(f"the registry's answer for {image}:main is not JSON: {error}") from error
    return revision_of(document)


def compare_status(repository: str, main_commit: str, commit: str, run: Run = subprocess.run) -> str:
    done = run(
        ["gh", "api", f"repos/{repository}/compare/{main_commit}...{commit}", "--jq", ".status"],
        capture_output=True, text=True, check=False,
    )
    if done.returncode != 0:
        raise AliasError(
            f"cannot compare {main_commit} (named by main) with {commit} in {repository}: "
            f"{one_line(done.stderr)}"
        )
    return done.stdout.strip()


def decision(environ: Mapping[str, str], run: Run = subprocess.run) -> bool:
    image, commit, repository = environ["IMAGE"], environ["GITHUB_SHA"], environ["GITHUB_REPOSITORY"]
    if not FULL_SHA.fullmatch(commit):
        raise AliasError(f"GITHUB_SHA {commit!r} is not a full 40-digit lowercase hexadecimal SHA")
    main_commit = read_main_revision(image, run)
    if not main_commit:
        print(f"{image}:main names no commit (no such alias, or no revision label): it moves to {commit}.")
        return True
    if not FULL_SHA.fullmatch(main_commit):
        print(
            f"::warning title=main alias::The revision label of {image}:main is {main_commit!r}, not a "
            f"commit SHA, so it cannot be compared: main moves to {commit}."
        )
        return True
    try:
        moves = decide(compare_status(repository, main_commit, commit, run))
    except ValueError as error:
        raise AliasError(f"cannot compare {main_commit} with {commit}: {error}") from error
    if moves:
        print(f"{image}:main names {main_commit}, which {commit} follows or is: main moves to {commit}.")
    else:
        print(
            f"::notice title=main alias stays::The image of {commit} is pushed and signed, but main stays "
            f"on {main_commit}, a newer or unrelated commit: a publication never moves main back."
        )
    return moves


def main(environ: Mapping[str, str] = os.environ, run: Run = subprocess.run) -> int:
    missing = [name for name in REQUIRED if not environ.get(name)]
    try:
        if missing:
            raise AliasError(f"{', '.join(missing)} not provided to the main alias check")
        moves = decision(environ, run)
    except AliasError as error:
        print(f"::error title=main alias::{one_line(str(error))}")
        return 1
    with open(environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        output.write(f"move={'true' if moves else 'false'}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
