#!/usr/bin/env python3
"""Refuse a version that was never seen healthy in the environment before the one it is promoted to.

The proof is not a person's word (platform-gitops ADR-018, section 1): the Argo CD of that
environment gives the commit of the GitOps repository that a service runs, once the service is
healthy, the status `<environment>/healthy/<service>`. The version is the image's digest, and what
ran at a commit is what `apps/<service>/envs/<environment>/version.yml` said there. So a version is
proven when one commit both named its digest and has that status with `success`. The status can be
on a commit a little after the one that wrote the version, when Argo CD synced both at once: the
first COMMITS of each period during which the file named the digest are looked at.

A digest that the target environment already named passes without it: going back to a version that
ran there is a Promote too, and must not wait for another environment.

`held` is pure. Nothing is written.

Inputs (environment), each checked before anything is read:
  GITOPS_DIR         the checkout of the GitOps repository, with the whole history of its branch
  GITOPS_REPOSITORY  its <owner>/<name>
  IMAGE_NAME         the service, whose folder is apps/<IMAGE_NAME>
  ENVIRONMENT        the environment that the version is promoted to
  HEALTHY_IN         the environment where it must have been healthy
  TAG, DIGEST        the version, vX.Y.Z, and its digest, sha256:<64 hex>
  GH_TOKEN           a token that reads the commit statuses of the GitOps repository, for gh
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Mapping

COMMITS = 20
TIMEOUT = 60
ENVIRONMENT = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
INPUTS = {
    "GITOPS_REPOSITORY": re.compile(r"[A-Za-z0-9-]+/(?!\.{1,2}$)[A-Za-z0-9._-]+"),
    "IMAGE_NAME": re.compile(r"[a-z0-9]+(?:[._-][a-z0-9]+)*"),
    "ENVIRONMENT": ENVIRONMENT,
    "HEALTHY_IN": ENVIRONMENT,
    "TAG": re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+"),
    "DIGEST": re.compile(r"sha256:[0-9a-f]{64}"),
}

Run = Callable[..., subprocess.CompletedProcess]


class NotProven(Exception):
    """A version that is not promoted, with the reason."""

    def __init__(self, title: str, message: str) -> None:
        super().__init__(message)
        self.title = title


def held(commits: list[str], changes: Mapping[str, bool]) -> list[str]:
    """The first COMMITS of each period of `commits`, oldest first, during which the file named the digest.

    `changes` says, for each commit that made the digest come or go, whether the file names it there.
    """
    found: list[str] = []
    since = None
    for index, commit in enumerate(commits):
        if commit in changes:
            since = index if changes[commit] else None
        if since is not None and index - since < COMMITS:
            found.append(commit)
    return found


def one_line(text: str) -> str:
    return " ".join(text.split())


class History:
    """What the environments of a service were on each commit of the checkout's branch."""

    def __init__(self, directory: str, run: Run) -> None:
        self.directory = directory
        self.run = run

    def git(self, *args: str) -> str:
        try:
            done = self.run(["git", "-C", self.directory, *args], capture_output=True, text=True, timeout=TIMEOUT, check=False)
        except subprocess.TimeoutExpired as expired:
            raise NotProven("Git timed out", f"git {args[0]} did not finish within {TIMEOUT} s") from expired
        if done.returncode != 0:
            raise NotProven("Git failed", f"git {args[0]} failed: {one_line(done.stderr)}")
        return done.stdout

    def with_digest(self, path: str, digest: str) -> list[str]:
        """The commits at which the file named the digest: the first ones of each period, oldest first."""
        if self.git("rev-parse", "--is-shallow-repository").strip() != "false":
            raise NotProven("Incomplete history", "the GitOps repository was checked out without its history")
        touching = self.git("log", "--first-parent", "-m", f"-S{digest}", "--format=%H", "--", path).split()
        if not touching:
            return []
        changes = {commit: digest in self.git("show", f"{commit}:{path}") if self.exists(commit, path) else False for commit in touching}
        return held(self.git("rev-list", "--first-parent", "--reverse", "HEAD").split(), changes)

    def exists(self, commit: str, path: str) -> bool:
        return bool(self.git("ls-tree", "--name-only", commit, "--", path).strip())


def has_status(repository: str, commit: str, context: str, run: Run) -> bool:
    try:
        done = run(
            ["gh", "api", "--paginate", "--slurp", f"repos/{repository}/commits/{commit}/statuses?per_page=100"],
            capture_output=True, text=True, timeout=TIMEOUT, check=False,
        )
    except subprocess.TimeoutExpired as expired:
        raise NotProven("Statuses unreadable", f"GitHub did not answer within {TIMEOUT} s: run Promote again") from expired
    if done.returncode != 0:
        raise NotProven(
            "Statuses unreadable",
            f"the statuses of {repository} cannot be read, so nothing is known of the version (GitHub said: {one_line(done.stderr)}). "
            "The tenant's Promote App needs the permission Commit statuses: read.",
        )
    return any(status["context"] == context and status["state"] == "success" for page in json.loads(done.stdout) for status in page)


def prove(env: Mapping[str, str], run: Run) -> str:
    """Why the version may go to the environment, in one line."""
    history = History(env["GITOPS_DIR"], run)
    service, before, version = env["IMAGE_NAME"], env["HEALTHY_IN"], f"{env['IMAGE_NAME']} {env['TAG']}"
    if history.with_digest(f"apps/{service}/envs/{env['ENVIRONMENT']}/version.yml", env["DIGEST"]):
        return f"{version} was in {env['ENVIRONMENT']} before: this is a way back, or the version that is there."
    commits = history.with_digest(f"apps/{service}/envs/{before}/version.yml", env["DIGEST"])
    if not commits:
        raise NotProven(f"Never in {before}", f"{version} was never deployed to {before}. Promote it to {before} first, and try it there.")
    context = f"{before}/healthy/{service}"
    for commit in commits:
        if has_status(env["GITOPS_REPOSITORY"], commit, context, run):
            return f"{version} was healthy in {before}, at the commit {commit}."
    raise NotProven(
        f"Not healthy in {before}",
        f"{version} was deployed to {before}, but {before} never reported it healthy (no status {context}). If it has just been "
        f"promoted there, wait until it runs. Otherwise look at the Application {service}-{before} in Argo CD.",
    )


def checked(environ: Mapping[str, str]) -> dict[str, str]:
    missing = [name for name in ("GITOPS_DIR", "GH_TOKEN", *INPUTS) if not environ.get(name)]
    if missing:
        raise NotProven("Bad input", f"{', '.join(missing)} not provided to gitops-healthy")
    for name, pattern in INPUTS.items():
        if not pattern.fullmatch(environ[name]):
            raise NotProven("Bad input", f"{name} {environ[name]!r} is not of the expected form")
    if environ["HEALTHY_IN"] == environ["ENVIRONMENT"]:
        raise NotProven("Bad input", f"a version cannot prove itself in {environ['ENVIRONMENT']}, where it is going")
    return {name: environ[name] for name in ("GITOPS_DIR", *INPUTS)}


def main(environ: Mapping[str, str] = os.environ, run: Run = subprocess.run) -> int:
    try:
        reason = prove(checked(environ), run)
    except NotProven as refusal:
        print(f"::error title={refusal.title}::{one_line(str(refusal))}")
        return 1
    print(f"::notice title=Proven::{reason}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
