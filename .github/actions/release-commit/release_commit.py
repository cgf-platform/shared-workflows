#!/usr/bin/env python3
"""Find the commit of `main` that a release tags.

A product publishes every push to `main` as `main-<sha>`, signed and with its SBOM attested, and
only then moves the alias `main` to it, never backwards (main-alias). A release tags one of those
images `vX.Y.Z` without rebuilding it: the commit the person asked for, or by default the one that
`main` names, which is the newest image that was published. Either way it is one of the last
commits of the repository's default branch, `main` or `master`, which the publications ran on (the
alias and the tags are called `main` whatever the branch is); the release then reads `main-<sha>`,
and refuses a commit whose image was never published or has been cleaned up.

No commit status is read. Since platform-gitops ADR-018 a release no longer waits for an
environment to report the commit healthy: staging proves a release, before Promote takes it to
prod. What `main` names is read the way main-alias reads it, with its own code, so that the two
never disagree on it.

`find` is pure. `main` is the command line that the action calls: it reads `<image>:main` only
when no commit is asked for, writes the commit to `$GITHUB_OUTPUT`, and refuses with an error
annotation.

Inputs (environment):
  COMMITS_FILE    the SHAs of the last commits of the default branch, newest first, one per line
  BRANCH          that branch's name, for the messages; `main` when absent
  IMAGE           the image without tag or digest, ghcr.io/<owner>/<name>, logged in to for reading
  WANTED_COMMIT   the full SHA to release; empty takes the commit that `<IMAGE>:main` names
  GITHUB_OUTPUT   file receiving the `commit` output
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "main-alias"))
import alias  # noqa: E402  (main-alias's reading of what `main` names)

FULL_SHA = re.compile(r"[0-9a-f]{40}")
REQUIRED = ("COMMITS_FILE", "IMAGE", "GITHUB_OUTPUT")

Run = Callable[..., subprocess.CompletedProcess]


def find(
    commits: Sequence[str], wanted: str, main_commit: str, image: str = "the image", branch: str = "main"
) -> str:
    """The commit to release: `wanted` if given, else `main_commit`, the one that `<image>:main` names.

    `commits` are the last commits of `branch`, the default branch, newest first. Raises ValueError when `wanted` is not
    a full 40-digit SHA, and LookupError, in a message that names the commit, when the commit is
    not among `commits`, or when no commit is asked for and `main` names none.
    """
    if wanted:
        if not FULL_SHA.fullmatch(wanted):
            raise ValueError(
                f"commit {wanted!r} is not a full 40-digit lowercase hexadecimal SHA: a branch, a short SHA "
                f"or a tag could name another commit than the one whose image was published"
            )
        if wanted not in commits:
            raise LookupError(
                f"commit {wanted} is not among the last {len(commits)} commits of {branch}: release a "
                f"commit of {branch}, whose image main-<sha> is published"
            )
        return wanted
    if not main_commit:
        raise LookupError(
            f"{image}:main names no commit: nothing has been published from main yet, or its image has "
            f"no revision label. Publish main first, or give the commit to release."
        )
    if not FULL_SHA.fullmatch(main_commit) or main_commit not in commits:
        raise LookupError(
            f"{image}:main names {main_commit}, which is not one of the last {len(commits)} commits of "
            f"{branch}: give the commit to release."
        )
    return main_commit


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


def fail(message: str) -> int:
    print(f"::error title=No commit to release::{alias.one_line(message)}")
    return 1


def main(environ: Mapping[str, str] = os.environ, run: Run = subprocess.run) -> int:
    missing = [name for name in REQUIRED if not environ.get(name)]
    if missing:
        return fail(f"{', '.join(missing)} not provided to release-commit.")
    image, wanted = environ["IMAGE"], environ.get("WANTED_COMMIT", "")
    try:
        commits = read_commits(Path(environ["COMMITS_FILE"]))
        main_commit = "" if wanted else alias.read_main_revision(image, run)
        commit = find(commits, wanted, main_commit, image, environ.get("BRANCH") or "main")
    except (InputError, alias.AliasError, LookupError, ValueError) as error:
        return fail(str(error))
    with open(environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        output.write(f"commit={commit}\n")
    print(f"Releasing commit {commit}: " + ("it was asked for." if wanted else f"{image}:main names it."))
    return 0


if __name__ == "__main__":
    sys.exit(main())
