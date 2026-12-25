#!/usr/bin/env python3
"""Write the version of one service in one environment of a GitOps repository, commit it, push it.

A tenant's GitOps repository holds one folder per environment for each service, and the version
that runs there in `apps/<service>/envs/<environment>/version.yml`, which Promote writes and
nothing else does (platform-gitops ADR-018). This is that write. The file must exist: an
environment is opened by a change to the GitOps repository, never by a Promote. Exactly one line
of it names the image; its reference becomes `<image>:<tag>@<digest>`, and every other byte of the
file is kept. When the file already says so, nothing is written and nothing is pushed: promoting
the version that runs is not an error.

The commit is pushed to the branch the checkout is on. Every service of the tenant pushes to that
branch, so a push can be refused because another commit got there first. Only that refusal is
retried: the commit is rebased on the branch and pushed again, at most ATTEMPTS times, waiting a
little longer each time. A rebase that conflicts means that another commit changed the same file
meanwhile; it stops with nothing pushed, since which version should win is a person's call. A
rebase that leaves the commit empty means that another Promote wrote the same version: nothing is
left to push. Any other refusal of the push stops at once.

`pin`, `repository_of` and `backoff` are pure. `main` is the command line that the action calls.

Inputs (environment), each checked before anything is read or written:
  GITOPS_DIR           the checkout of the GitOps repository, with a token that can push
  IMAGE_NAME           the service, whose folder is apps/<IMAGE_NAME>
  ENVIRONMENT          the environment, whose folder is envs/<ENVIRONMENT>
  IMAGE                ghcr.io/<owner>/<IMAGE_NAME>
  TAG                  the released tag, vX.Y.Z
  DIGEST               the digest that the tag names, sha256:<64 hex>
  SOURCE               <owner>/<repository>@<commit> that the version was released from
  AUTHOR               "name <email>", the commit's author and committer
  PROMOTED_BY          the GitHub login that ran Promote
  RUN_URL              the run of Promote
  GITHUB_OUTPUT        file receiving `commit`, the commit pushed, or empty when nothing was
  GITHUB_STEP_SUMMARY  optional, receives one line
"""

from __future__ import annotations

import os
import random
import re
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from pathlib import Path

ATTEMPTS = 5
LONGEST_WAIT = 16
NETWORK_TIMEOUT = 120
LOCAL_TIMEOUT = 60

INPUTS = {
    # One segment of a container package name: the service's folder has no "/" in it.
    "IMAGE_NAME": re.compile(r"[a-z0-9]+(?:[._-][a-z0-9]+)*"),
    "ENVIRONMENT": re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*"),
    "IMAGE": re.compile(r"[a-z0-9.-]+(?::[0-9]+)?(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)+"),
    "TAG": re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+"),
    "DIGEST": re.compile(r"sha256:[0-9a-f]{64}"),
    "SOURCE": re.compile(r"[A-Za-z0-9-]+/[A-Za-z0-9._-]+@[0-9a-f]{40}"),
    "AUTHOR": re.compile(r"(?P<name>[^<>\n]+?) <(?P<email>[^<>\s]+@[^<>\s]+)>"),
    "PROMOTED_BY": re.compile(r"[A-Za-z0-9-]+(?:\[bot\])?"),
    "RUN_URL": re.compile(r"https://[^\s]+"),
}
REQUIRED = ("GITOPS_DIR", *INPUTS, "GITHUB_OUTPUT")
IMAGE_LINE = re.compile(
    r"(?P<lead>\s*(?:-\s+)?image:\s*)(?P<quote>[\"']?)(?P<reference>[^\s\"'#]+)(?P=quote)(?P<trail>\s*)"
)
# What git prints when the branch moved since the checkout: the only refusal that is retried.
RACE = re.compile(r"\[rejected\].*\((?:fetch first|non-fast-forward)\)")

Run = Callable[..., subprocess.CompletedProcess]
Sleep = Callable[[float], None]


class PromoteError(Exception):
    """A Promote that stops, with the reason: nothing it has not pushed is left on the branch."""

    def __init__(self, title: str, message: str) -> None:
        super().__init__(message)
        self.title = title


def repository_of(reference: str) -> str:
    """The image of a reference, without its tag or digest; a registry's port is not a tag."""
    name = reference.split("@", 1)[0]
    head, colon, tail = name.rpartition(":")
    return head if colon and "/" not in tail else name


def pin(text: str, image: str, tag: str, digest: str) -> str:
    """`text` with the one line that names `image` rewritten to `<image>:<tag>@<digest>`."""
    lines = text.splitlines(keepends=True)
    hits = []
    for index, line in enumerate(lines):
        body = line.rstrip("\r\n")
        match = IMAGE_LINE.fullmatch(body)
        if match and repository_of(match["reference"]) == image:
            hits.append((index, match, line[len(body):]))
    if len(hits) != 1:
        count = "no line names" if not hits else f"{len(hits)} lines name"
        raise PromoteError("Unexpected version file", f"{count} the image {image}; exactly one must")
    index, match, ending = hits[0]
    quote = match["quote"]
    lines[index] = f"{match['lead']}{quote}{image}:{tag}@{digest}{quote}{match['trail']}{ending}"
    return "".join(lines)


def backoff(attempt: int) -> float:
    """Seconds to wait before the attempt after `attempt`: growing, with jitter, and capped."""
    return 1 + random.uniform(0, min(2 ** attempt, LONGEST_WAIT))


def message(env: Mapping[str, str]) -> str:
    return (
        f"deploy({env['ENVIRONMENT']}): {env['IMAGE_NAME']} {env['TAG']}\n\n"
        f"{env['IMAGE']}:{env['TAG']}@{env['DIGEST']}\n"
        f"Released from {env['SOURCE']}.\n\n"
        f"Promoted-by: {env['PROMOTED_BY']}\n"
        f"Run: {env['RUN_URL']}\n"
    )


def one_line(text: str) -> str:
    return " ".join(text.split())


def checked(environ: Mapping[str, str]) -> dict[str, str]:
    missing = [name for name in REQUIRED if not environ.get(name)]
    if missing:
        raise PromoteError("Bad input", f"{', '.join(missing)} not provided to gitops-promote")
    for name, pattern in INPUTS.items():
        if not pattern.fullmatch(environ[name]):
            raise PromoteError("Bad input", f"{name} {environ[name]!r} is not of the expected form")
    if not environ["IMAGE"].endswith(f"/{environ['IMAGE_NAME']}"):
        raise PromoteError("Bad input", f"IMAGE {environ['IMAGE']!r} is not the image of IMAGE_NAME")
    return {name: environ[name] for name in REQUIRED}


class Checkout:
    """The git commands run in the checkout, each bounded in time.

    A runner gives git no identity, and git cannot guess one there: every command that writes a
    commit, the commit and the rebase alike, runs as the author.
    """

    def __init__(self, directory: str, author: str, run: Run) -> None:
        self.directory = directory
        identity = INPUTS["AUTHOR"].fullmatch(author)
        self.as_author = ("-c", f"user.name={identity['name']}", "-c", f"user.email={identity['email']}")
        self.run = run

    def git(self, *args: str, timeout: int = LOCAL_TIMEOUT, stdin: str | None = None) -> subprocess.CompletedProcess:
        try:
            return self.run(
                ["git", "-C", self.directory, *args],
                capture_output=True, text=True, timeout=timeout, check=False, input=stdin,
            )
        except subprocess.TimeoutExpired as expired:
            raise PromoteError("Git timed out", f"git {args[0]} did not finish within {timeout} s") from expired

    def must(self, *args: str, timeout: int = LOCAL_TIMEOUT, stdin: str | None = None) -> str:
        done = self.git(*args, timeout=timeout, stdin=stdin)
        if done.returncode != 0:
            raise PromoteError("Git failed", f"git {args[0]} failed: {one_line(done.stderr)}")
        return done.stdout.strip()


def push(checkout: Checkout, branch: str, path: str, sleep: Sleep) -> str:
    """Push HEAD to `branch`; the commit pushed, or "" when a rebase left nothing to push."""
    for attempt in range(1, ATTEMPTS + 1):
        pushed = checkout.git("push", "origin", f"HEAD:refs/heads/{branch}", timeout=NETWORK_TIMEOUT)
        if pushed.returncode == 0:
            return checkout.must("rev-parse", "HEAD")
        if not RACE.search(pushed.stderr):
            raise PromoteError("Push refused", f"the push to {branch} was refused: {one_line(pushed.stderr)}")
        if attempt == ATTEMPTS:
            break
        print(f"Another commit reached {branch} first (attempt {attempt} of {ATTEMPTS}): rebasing on it.")
        sleep(backoff(attempt))
        checkout.must("fetch", "--quiet", "origin", branch, timeout=NETWORK_TIMEOUT)
        rebased = checkout.git(*checkout.as_author, "rebase", "--quiet", f"origin/{branch}")
        if rebased.returncode != 0:
            conflicted = checkout.git("diff", "--name-only", "--diff-filter=U").stdout.strip()
            checkout.git("rebase", "--abort")
            if conflicted:
                raise PromoteError(
                    "Promote conflict",
                    f"another commit changed {path} while this Promote ran, and nothing was pushed: "
                    "look at that commit, then run Promote again if this version must still go.",
                )
            raise PromoteError(
                "Rebase failed",
                f"the rebase on {branch} failed, and nothing was pushed: {one_line(rebased.stderr)}",
            )
        if checkout.must("rev-parse", "HEAD") == checkout.must("rev-parse", f"origin/{branch}"):
            return ""
    raise PromoteError(
        "Branch kept moving",
        f"the push to {branch} was refused {ATTEMPTS} times, each time because another commit got "
        "there first. Nothing was pushed: run Promote again.",
    )


def promote(env: Mapping[str, str], run: Run, sleep: Sleep) -> str:
    """The commit that promotes the version, or "" when the environment already runs it."""
    path = f"apps/{env['IMAGE_NAME']}/envs/{env['ENVIRONMENT']}/version.yml"
    file = Path(env["GITOPS_DIR"]) / path
    if not file.is_file():
        raise PromoteError(
            "No such environment",
            f"{path} does not exist: {env['IMAGE_NAME']} does not run in {env['ENVIRONMENT']}. A Promote "
            "writes the version of an environment; it never creates one.",
        )
    before = file.read_text(encoding="utf-8")
    after = pin(before, env["IMAGE"], env["TAG"], env["DIGEST"])
    reference = f"{env['IMAGE']}:{env['TAG']}@{env['DIGEST']}"
    if after == before:
        print(f"::notice title=Already there::{env['ENVIRONMENT']} already runs {reference}: nothing was written.")
        return ""
    checkout = Checkout(env["GITOPS_DIR"], env["AUTHOR"], run)
    branch = checkout.must("symbolic-ref", "--short", "HEAD")
    file.write_text(after, encoding="utf-8")
    checkout.must("add", "--", path)
    checkout.must(*checkout.as_author, "commit", "--quiet", "--no-verify", "--file=-", stdin=message(env))
    commit = push(checkout, branch, path, sleep)
    if not commit:
        print(f"::notice title=Already there::another Promote wrote {reference} first: nothing was written.")
        return ""
    print(f"Promoted {reference} to {env['ENVIRONMENT']}: commit {commit} on {branch}.")
    return commit


def main(environ: Mapping[str, str] = os.environ, run: Run = subprocess.run, sleep: Sleep = time.sleep) -> int:
    try:
        env = checked(environ)
        commit = promote(env, run, sleep)
    except PromoteError as error:
        print(f"::error title={error.title}::{one_line(str(error))}")
        return 1
    with open(env["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        output.write(f"commit={commit}\n")
    summary = environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as lines:
            outcome = f"commit `{commit}`" if commit else "already there, nothing written"
            lines.write(f"{env['IMAGE_NAME']} {env['TAG']} to {env['ENVIRONMENT']}: {outcome}.\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
