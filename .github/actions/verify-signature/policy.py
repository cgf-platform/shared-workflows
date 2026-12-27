#!/usr/bin/env python3
"""The identity that a signature on a published image must carry, as `cosign verify` flags.

service-publish and docker-publish sign every digest they push, keyless: the certificate
comes from Sigstore's public Fulcio and the entry from its public Rekor log. A signature
only means something against WHO made it, and a pattern as loose as "issued by GitHub" or
"any repository of the organisation" lets any workflow sign an image that passes. So the
identity is exact, and it is built here, in one place with its tests, so that no product
writes its own.

What the certificate says, for a job that runs in a reusable workflow:
- its subject (the SAN) is the REUSABLE workflow's own ref, GitHub's `job_workflow_ref`:
  the platform publish workflow at the release tag the caller pinned;
- the repository, ref and trigger extensions describe the CALLER's run: the product
  repository, its default branch, and the event, `push`. The default branch is the one the
  publish workflows run on, `main` or `master` whatever the repository chose; the caller
  names it (`main` unless told), and it is exact: one branch for one repository;
- the issuer is GitHub's OIDC provider.
The subject is matched with one anchored regular expression, which is not satisfied by a
v4 workflow, another workflow of this repository, another repository of the same
organisation, a branch or a commit instead of a release tag, or a pre-release. The other
four are exact values, not patterns.

`verify_args` is pure: no network, no environment. `main` is the command line that the
action calls; it takes its inputs from the environment and prints the flags, one per line,
so that the action can hand them to cosign as an array.
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Mapping

# Fulcio's certificate issuer for a GitHub Actions run.
CERTIFICATE_ISSUER = "https://token.actions.githubusercontent.com"
# `{workflow}` is a publish workflow's file name without its extension, `{major}` a number:
# nothing else is ever put into the pattern, so no escaping is needed.
IDENTITY_TEMPLATE = (
    r"^https://github\.com/cgf-platform/shared-workflows/\.github/workflows/"
    r"{workflow}\.yml@refs/tags/v{major}\.[0-9]+\.[0-9]+$"
)
PUBLISH_WORKFLOWS = ("service-publish", "docker-publish")
# The publish workflows of v4 and before never signed anything.
FIRST_SIGNING_MAJOR = 5
SIGNED_TRIGGER = "push"
# A plain branch name: segments that start with a letter, a digit or `_`, of letters, digits,
# `.`, `_` and `-`, joined by `/`. No `..`, no wildcard, nothing that could end a flag's value.
BRANCH = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]*(?:/[A-Za-z0-9_][A-Za-z0-9._-]*)*")

# A repository of the product organisations, exactly one level, no wildcard; and, of the
# platform's own organisation, the one repository that publishes an image.
REPOSITORY = re.compile(r"(?:cgf-dsi|cgf-studio)/[A-Za-z0-9._-]+|cgf-platform/keycloak-platform")
# registry[:port]/path@sha256:<64 hex digits>. No tag, which can be moved to another image
# and which cosign ignores beside a digest; and it cannot start with `-`, so it cannot be
# read as a flag by cosign.
_HOST = r"[a-z0-9]+(?:[.-][a-z0-9]+)*(?::[0-9]+)?"
_PATH_COMPONENT = r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*"
IMAGE = re.compile(rf"{_HOST}(?:/{_PATH_COMPONENT})+@sha256:[0-9a-f]{{64}}")
WHOLE_NUMBER = re.compile(r"[0-9]+")


def verify_args(image: str, repository: str, publish_workflow: str, major: int, branch: str = "main") -> list[str]:
    """The `cosign verify` flags for `image`, as `--flag=value` arguments.

    `image` is not one of them: it is checked here, and the caller passes it last. The same
    flags serve `cosign verify-attestation`. Raises ValueError, naming the input, when
    `image` is not `name@sha256:<digest>`, `repository` is not `cgf-dsi/<name>`,
    `cgf-studio/<name>` or `cgf-platform/keycloak-platform`, `publish_workflow` is not
    `service-publish` or `docker-publish`, `major` is not a whole number of a major whose
    publish workflows sign, or `branch`, the repository's default branch, is not a plain
    branch name.
    """
    if not isinstance(image, str) or not IMAGE.fullmatch(image):
        raise ValueError(
            f"image {image!r} is not name@sha256:<64 hex digits>: verify a digest, never a tag, "
            "which can be moved to another image"
        )
    if not isinstance(repository, str) or not REPOSITORY.fullmatch(repository):
        raise ValueError(
            f"repository {repository!r} is not cgf-dsi/<name>, cgf-studio/<name> or cgf-platform/keycloak-platform: "
            "one repository, with no wildcard"
        )
    if publish_workflow not in PUBLISH_WORKFLOWS:
        raise ValueError(
            f"workflow {publish_workflow!r} is not one of {', '.join(PUBLISH_WORKFLOWS)}"
        )
    if not isinstance(major, int) or isinstance(major, bool) or major < FIRST_SIGNING_MAJOR:
        raise ValueError(
            f"major {major!r} is not a whole number of {FIRST_SIGNING_MAJOR} or more: "
            f"the publish workflows sign from v{FIRST_SIGNING_MAJOR} on"
        )
    if not isinstance(branch, str) or not BRANCH.fullmatch(branch):
        raise ValueError(
            f"branch {branch!r} is not a plain branch name: the repository's default branch, "
            "main or master, which the publication ran on"
        )
    identity = IDENTITY_TEMPLATE.format(workflow=publish_workflow, major=major)
    return [
        f"--certificate-identity-regexp={identity}",
        f"--certificate-oidc-issuer={CERTIFICATE_ISSUER}",
        f"--certificate-github-workflow-repository={repository}",
        f"--certificate-github-workflow-ref=refs/heads/{branch}",
        f"--certificate-github-workflow-trigger={SIGNED_TRIGGER}",
    ]


def parse_major(text: str) -> int:
    if not WHOLE_NUMBER.fullmatch(text):
        raise ValueError(f"major {text!r} is not a whole number")
    return int(text)


def main(environ: Mapping[str, str] = os.environ) -> int:
    try:
        flags = verify_args(
            environ.get("IMAGE", ""),
            environ.get("REPOSITORY", ""),
            environ.get("PUBLISH_WORKFLOW", ""),
            parse_major(environ.get("MAJOR", "")),
            environ.get("BRANCH", ""),
        )
    except ValueError as error:
        print(error, file=sys.stderr)
        return 1
    print("\n".join(flags))
    return 0


if __name__ == "__main__":
    sys.exit(main())
