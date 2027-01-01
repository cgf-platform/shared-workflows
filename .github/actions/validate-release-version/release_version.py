"""Validate and normalise a human-supplied release version.

Replaces three copies of the same shell snippet. The version arrives through the
environment (never interpolated into a script), is checked against strict
MAJOR.MINOR.PATCH, and optionally must not already be a GitHub Release, and must be numbered
above every published one.

Inputs (environment):
  VERSION            the raw version the caller supplied; may be empty when FALLBACK_REF is set
  FALLBACK_REF       the ref the run started from (github.ref). When VERSION is empty, a release
                     tag refs/tags/<tag> is taken as the version; any other ref is refused, but for
                     the DEFAULT_BRANCH
  DEFAULT_BRANCH     the repository's default branch; may be empty. When VERSION is empty and the run
                     started from it, the highest published release is taken as the version
  VERSION_PREFIX     forbid | allow   whether a leading "v" is accepted
  EXISTING_RELEASE   forbid | ignore  whether an existing release for the tag fails
  ORDER              any | ascending  whether the version must be above every published release
  GITHUB_REPOSITORY  owner/repo, used for the existing-release lookup
  GH_TOKEN           token for `gh` (needed when EXISTING_RELEASE=forbid or ORDER=ascending,
                     and for the release that DEFAULT_BRANCH stands for)
  GITHUB_OUTPUT      file receiving the `version` and `tag` outputs
"""

from __future__ import annotations

import os
import re
import subprocess
import sys

SEMVER = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
PREFIX_MODES = ("forbid", "allow")
EXISTING_RELEASE_MODES = ("forbid", "ignore")
ORDER_MODES = ("any", "ascending")
RELEASE_TAG = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+")
TAG_REF_PREFIX = "refs/tags/"


def normalize(raw: str, prefix_mode: str) -> tuple[str, str]:
    """Return (bare version, v-tag) for `raw`, or raise ValueError explaining why not."""
    if prefix_mode not in PREFIX_MODES:
        raise ValueError(f"VERSION_PREFIX must be one of {PREFIX_MODES}, got '{prefix_mode}'")
    bare = raw
    if raw.startswith("v"):
        if prefix_mode == "forbid":
            raise ValueError(f"'{raw}' is not MAJOR.MINOR.PATCH (no leading v).")
        bare = raw[1:]
    if not SEMVER.fullmatch(bare):
        expected = "1.2.3 or v1.2.3" if prefix_mode == "allow" else "MAJOR.MINOR.PATCH (no leading v)"
        raise ValueError(f"'{raw}' is not {expected}.")
    return bare, f"v{bare}"


def release_exists(tag: str, repository: str) -> bool:
    """True if `repository` already has a GitHub Release for `tag`."""
    result = subprocess.run(
        ["gh", "release", "view", tag, "--repo", repository],
        capture_output=True,
        check=False,
    )
    return result.returncode == 0


def published_tags(repository: str) -> list[str]:
    """The tags of the published (non-draft) GitHub Releases of `repository`.

    Raises RuntimeError with what GitHub said when the releases cannot be listed: an outage must
    not read as "no release yet".
    """
    result = subprocess.run(
        [
            "gh", "api", "--paginate", f"repos/{repository}/releases?per_page=100",
            "--jq", ".[] | select(.draft | not) | .tag_name",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or f"gh exited with {result.returncode}")
    return result.stdout.split()


def numbers(bare: str) -> tuple[int, ...]:
    """MAJOR.MINOR.PATCH as numbers, so that 2.10.0 sorts above 2.9.0."""
    return tuple(int(part) for part in bare.split("."))


def highest_release(tags: list[str]) -> str | None:
    """The highest vMAJOR.MINOR.PATCH among `tags`; other tags are ignored."""
    versions = [tag for tag in tags if RELEASE_TAG.fullmatch(tag)]
    return max(versions, key=lambda tag: numbers(tag[1:]), default=None)


def fail(title: str, message: str) -> int:
    print(f"::error title={title}::{message}")
    return 1


def main() -> int:
    raw = os.environ.get("VERSION")
    if raw is None:
        return fail("Missing version", "VERSION was not provided to the validator.")
    prefix_mode = os.environ.get("VERSION_PREFIX", "forbid")
    existing_mode = os.environ.get("EXISTING_RELEASE", "forbid")
    order_mode = os.environ.get("ORDER", "any")
    if existing_mode not in EXISTING_RELEASE_MODES:
        return fail(
            "Bad configuration",
            f"EXISTING_RELEASE must be one of {EXISTING_RELEASE_MODES}, got '{existing_mode}'.",
        )
    if order_mode not in ORDER_MODES:
        return fail("Bad configuration", f"ORDER must be one of {ORDER_MODES}, got '{order_mode}'.")

    fallback_ref = os.environ.get("FALLBACK_REF", "")
    default_branch = os.environ.get("DEFAULT_BRANCH", "")
    if raw == "" and default_branch and fallback_ref == f"refs/heads/{default_branch}":
        repository = os.environ["GITHUB_REPOSITORY"]
        try:
            highest = highest_release(published_tags(repository))
        except RuntimeError as error:
            return fail("Cannot list releases", f"No version was given and the releases could not be listed: {error}")
        if highest is None:
            return fail("No release", f"No version was given and {repository} has no published release vX.Y.Z.")
        print(f"::notice title=Version::No version was given: taking the highest release, {highest}.")
        raw = highest
        prefix_mode = "allow"
    elif raw == "" and fallback_ref:
        if not fallback_ref.startswith(TAG_REF_PREFIX):
            return fail(
                "No version",
                f"No version was given and the run started from '{fallback_ref}', not from a tag. "
                "Type the version, or pick its release tag in \"Use workflow from\" and leave the "
                "version blank.",
            )
        raw = fallback_ref[len(TAG_REF_PREFIX):]

    try:
        version, tag = normalize(raw, prefix_mode)
    except ValueError as error:
        return fail("Bad version", str(error))

    if existing_mode == "forbid" and release_exists(tag, os.environ["GITHUB_REPOSITORY"]):
        return fail("Version exists", f"Release {tag} already exists. Pick a new version.")

    if order_mode == "ascending":
        try:
            highest = highest_release(published_tags(os.environ["GITHUB_REPOSITORY"]))
        except RuntimeError as error:
            return fail(
                "Cannot list releases", f"The releases could not be listed, so {tag} is not released: {error}"
            )
        if highest is not None and numbers(version) <= numbers(highest[1:]):
            return fail(
                "Version not newer",
                f"{tag} is not above the highest release, {highest}. A release is numbered above every "
                "published one: pick a higher version.",
            )

    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        output.write(f"version={version}\ntag={tag}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
