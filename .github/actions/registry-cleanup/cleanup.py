#!/usr/bin/env python3
"""Delete the old `main-*` images of a GHCR package, keeping anything that may still deploy.

GitHub's free plan has 500 MB of package storage, and a product that publishes every
push to main as `main-<sha>` fills it. This deletes the package versions last updated
more than MAX_AGE_DAYS ago (30) that are disposable: all their tags are `main-*` or
signature tags of an image that is not kept, or they have none.

A signature tag is what cosign gives the signatures and the SBOM attestation of an image on
GHCR: `sha256-<64 lowercase hex>` (the image's digest with `:` as `-`), or that with `.sig`,
`.att` or `.sbom` for the older layout. With the plain `sha256-<hex>` tag its version is an
index of its own, tagged apart from the image; with a `.sig`, `.att` or `.sbom` suffix it
is a single manifest whose layers are the signatures. Either way it is a version of its own
and would outlive the image for ever. It is disposable once the image it names is not kept
in this run: deleted by this run, or not in the package at all. Deleting an image therefore
deletes its signature in the same run, after the image (a signature version too young to
delete waits for a later one). Any other tag shape, such as 63 hex digits, upper case or
another suffix, is not a signature tag and keeps the version.

Never deleted, whatever their age:
- a version with any other tag: `v1.2.3` (a release), the `main` alias the image
  updater follows, `latest`, a bare version number;
- the signature of an image that is kept, a release or the dev/healthy image included;
- the most recent image whose commit carries the commit status `dev/healthy` in state
  success: the last image known to run healthy in development, the rollback target;
- a manifest that a kept image index references. The per-platform images and the
  attestations of a multi-platform or attested image are versions of their own, usually
  untagged; deleting them would break the image. Whenever anything would be deleted, the
  manifest of every kept version is read for this.

The dev/healthy protection fails closed: when GitHub does not know the commit of a
version newer than the healthy one it finds (404 or 422 on its status, as after a force
push), or of any version when it finds none, that version could be the real rollback
target, so the job fails and deletes nothing.

Age counts from `updated_at`, not `created_at`, so an identical image that a newer
commit re-tagged counts as young; where the two are equal it makes no difference.

DRY_RUN is `true` unless set to `false`; anything else fails the job. A dry run lists
what it would delete and deletes nothing, so a wrong setting or a missing permission
costs nothing. Deleting with the GITHUB_TOKEN needs the calling repository to hold the
Admin role on the package (see the error message when GitHub refuses).

Inputs (environment): GH_TOKEN, PACKAGE_NAME, MAX_AGE_DAYS, DRY_RUN, GITHUB_REPOSITORY
(whose commits carry dev/healthy), GITHUB_REPOSITORY_OWNER (the organisation owning the
package), GITHUB_API_URL, GITHUB_STEP_SUMMARY. Reading image indexes runs
`docker buildx imagetools inspect`, so the job logs in to ghcr.io first.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

HEALTHY_CONTEXT = "dev/healthy"
DISPOSABLE_TAG_PREFIX = "main-"
MAIN_TAG = re.compile(r"main-([0-9a-f]{40}|[0-9a-f]{64})")
# cosign's tag for the signatures and attestations of an image: its digest with `:` as `-`,
# plus `.sig`, `.att` or `.sbom` for the older layout.
SIGNATURE_TAG = re.compile(r"sha256-([0-9a-f]{64})(?:\.sig|\.att|\.sbom)?")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
PACKAGE_NAME = re.compile(r"[a-z0-9]+(?:[._-][a-z0-9]+)*(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)*")
PER_PAGE = "per_page=100"
MANIFEST_TIMEOUT_SECONDS = 120


def select_deletions(
    versions: list[dict], protected_digests: set[str], now: datetime, max_age_days: int = 30
) -> list[dict]:
    """The versions to delete, in the order given: old, disposable and not protected.

    A signature is disposable once its image is not kept, and deleting an image makes its
    signature disposable: the selection only grows, so repeat until it stops growing.
    """
    cutoff = now - timedelta(days=max_age_days)
    listed = {version["name"] for version in versions}
    selected: list[dict] = []
    while True:
        kept = listed - {version["name"] for version in selected}
        grown = [
            version
            for version in versions
            if version["name"] not in protected_digests
            and is_disposable(version, kept)
            and last_update(version) < cutoff
        ]
        if grown == selected:
            return selected
        selected = grown


def tags_of(version: dict) -> list[str] | None:
    """The version's tags, [] when it has none, None when GitHub did not report them."""
    tags = version.get("metadata", {}).get("container", {}).get("tags")
    return list(tags) if isinstance(tags, list) else None


def is_disposable(version: dict, kept_digests: set[str]) -> bool:
    """Every tag is main-*, or a signature of an image not in `kept_digests`; or there is none.

    Tags GitHub did not report keep the version, and so does any other tag.
    """
    tags = tags_of(version)
    return tags is not None and all(is_disposable_tag(tag, kept_digests) for tag in tags)


def is_disposable_tag(tag: str, kept_digests: set[str]) -> bool:
    """A `main-*` tag, or the signature tag of an image whose digest is not in `kept_digests`.

    Any other tag, a lookalike of a signature tag included, is not disposable.
    """
    if tag.startswith(DISPOSABLE_TAG_PREFIX):
        return True
    signature = SIGNATURE_TAG.fullmatch(tag)
    return signature is not None and f"sha256:{signature.group(1)}" not in kept_digests


def last_update(version: dict) -> datetime:
    raw = version.get("updated_at")
    try:
        moment = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError as error:
        raise CleanupError(f"version {version.get('id')} has updated_at '{raw}', not a timestamp.") from error
    if moment.tzinfo is None:
        raise CleanupError(f"version {version.get('id')} has updated_at '{raw}', with no timezone.")
    return moment


def child_digests(manifest: dict) -> set[str]:
    """The manifests an image index references; none for a single image manifest."""
    return {entry["digest"] for entry in manifest.get("manifests") or [] if "digest" in entry}


class CleanupError(Exception):
    """Stops the cleanup; the message says what was wrong."""


class ApiError(Exception):
    def __init__(self, status: int, method: str, url: str, detail: str) -> None:
        super().__init__(f"{method} {url} failed: HTTP {status} {detail}".rstrip())
        self.status = status


class GitHub:
    """The REST API with the job's token: one request, or every page of a list."""

    NEXT_LINK = re.compile(r'<([^>]+)>;\s*rel="next"')
    TIMEOUT_SECONDS = 30

    def __init__(self, token: str, api_url: str) -> None:
        self._token = token
        self._api_url = api_url.rstrip("/")

    def get(self, path: str) -> Any:
        return self._request("GET", f"{self._api_url}/{path}")[0]

    def get_list(self, path: str) -> list[Any]:
        items: list[Any] = []
        url: str | None = f"{self._api_url}/{path}"
        while url:
            page, link = self._request("GET", url)
            items.extend(page)
            url = self._next_page(link)
        return items

    def delete(self, path: str) -> None:
        self._request("DELETE", f"{self._api_url}/{path}")

    def _next_page(self, link: str) -> str | None:
        match = self.NEXT_LINK.search(link)
        if not match:
            return None
        url = match.group(1)
        # The token goes with every request: never to a host the API did not name as itself.
        if not url.startswith(f"{self._api_url}/"):
            raise ApiError(0, "GET", url, f"next page is outside {self._api_url}")
        return url

    def _request(self, method: str, url: str) -> tuple[Any, str]:
        request = urllib.request.Request(
            url,
            method=method,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {self._token}",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "cgf-platform-shared-workflows",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=self.TIMEOUT_SECONDS) as response:
                raw = response.read()
                return (json.loads(raw) if raw else None), response.headers.get("Link", "")
        except urllib.error.HTTPError as error:
            raise ApiError(error.code, method, url, _error_message(error)) from error
        except urllib.error.URLError as error:
            raise ApiError(0, method, url, str(error.reason)) from error


def _error_message(error: urllib.error.HTTPError) -> str:
    raw = error.read().decode("utf-8", errors="replace")
    try:
        return str(json.loads(raw).get("message", raw))[:300]
    except (ValueError, AttributeError):
        return raw[:300]


@dataclass(frozen=True)
class Settings:
    token: str
    organisation: str
    repository: str
    package: str
    max_age_days: int
    dry_run: bool
    api_url: str

    @property
    def image(self) -> str:
        return f"ghcr.io/{self.organisation.lower()}/{self.package}"

    @property
    def versions_path(self) -> str:
        package = urllib.parse.quote(self.package, safe="")
        return f"orgs/{self.organisation}/packages/container/{package}/versions"


def read_settings(env: Mapping[str, str]) -> Settings:
    token = env.get("GH_TOKEN", "")
    if not token:
        raise CleanupError("GH_TOKEN is empty: pass the job's GITHUB_TOKEN as github-token.")
    package = env.get("PACKAGE_NAME", "")
    if not PACKAGE_NAME.fullmatch(package):
        raise CleanupError(
            f"package-name '{package}' is not a container package name (lowercase letters, "
            f"digits, '.', '_', '-' and '/' between names)."
        )
    raw_age = env.get("MAX_AGE_DAYS", "30")
    if not raw_age.isdigit() or int(raw_age) < 1:
        raise CleanupError(f"max-age-days '{raw_age}' is not a whole number of days, 1 or more.")
    raw_dry_run = env.get("DRY_RUN", "true")
    if raw_dry_run not in ("true", "false"):
        raise CleanupError(f"dry-run '{raw_dry_run}' is neither 'true' nor 'false'.")
    return Settings(
        token=token,
        organisation=env["GITHUB_REPOSITORY_OWNER"],
        repository=env["GITHUB_REPOSITORY"],
        package=package,
        max_age_days=int(raw_age),
        dry_run=raw_dry_run == "true",
        api_url=env.get("GITHUB_API_URL", "https://api.github.com").rstrip("/"),
    )


def most_recent_healthy(api: GitHub, repository: str, versions: list[dict]) -> dict | None:
    """The most recently updated version one of whose `main-<sha>` commits is dev/healthy.

    Fails when GitHub does not know the commit of a newer version, or of any version when
    none is healthy: that version may be the real rollback target.
    """
    unknown: list[tuple[dict, str]] = []
    for version in sorted(versions, key=last_update, reverse=True):
        for tag in tags_of(version) or []:
            match = MAIN_TAG.fullmatch(tag)
            if not match:
                continue
            state = healthy_state(api, repository, match.group(1))
            if state is None:
                unknown.append((version, match.group(1)))
            elif state:
                newer_unknown = [(v, s) for v, s in unknown if v["id"] != version["id"]]
                if newer_unknown:
                    raise unknown_commits_error(newer_unknown, f"newer than the dev/healthy `{version['name']}`")
                return version
    if unknown:
        raise unknown_commits_error(unknown, "and no image is known to be dev/healthy")
    return None


def healthy_state(api: GitHub, repository: str, sha: str) -> bool | None:
    """Whether commit `sha` carries dev/healthy in state success; None when GitHub does not know it."""
    try:
        combined = api.get(f"repos/{repository}/commits/{sha}/status?{PER_PAGE}")
    except ApiError as error:
        # 404 or 422: GitHub does not know the commit (history rewritten). Anything else is
        # a failure to read, not an answer.
        if error.status in (404, 422):
            print(f"Commit {sha} is unknown to GitHub (HTTP {error.status}).")
            return None
        raise
    return any(
        status.get("context") == HEALTHY_CONTEXT and status.get("state") == "success"
        for status in combined.get("statuses", [])
    )


def unknown_commits_error(unknown: list[tuple[dict, str]], why: str) -> CleanupError:
    listed = ", ".join(f"main-{sha} on `{version['name']}`" for version, sha in unknown)
    return CleanupError(
        f"cannot tell which image is the most recent {HEALTHY_CONTEXT} one, so nothing is "
        f"deleted: GitHub does not know the commit of {listed}, {why}. Check those versions "
        f"and delete them by hand if they are not the rollback target."
    )


def read_manifest(image: str, digest: str) -> dict:
    if not DIGEST.fullmatch(digest):
        raise CleanupError(f"package version '{digest}' is not a sha256 digest.")
    reference = f"{image}@{digest}"
    try:
        result = subprocess.run(
            ["docker", "buildx", "imagetools", "inspect", "--raw", reference],
            capture_output=True,
            text=True,
            check=False,
            timeout=MANIFEST_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise CleanupError(f"cannot read the manifest of {reference}: {error}") from error
    if result.returncode != 0:
        raise CleanupError(
            f"cannot read the manifest of {reference} (is the job logged in to ghcr.io?): "
            f"{result.stderr.strip()}"
        )
    try:
        manifest = json.loads(result.stdout)
    except ValueError as error:
        raise CleanupError(f"the manifest of {reference} is not JSON: {error}") from error
    if not isinstance(manifest, dict):
        raise CleanupError(f"the manifest of {reference} is not a JSON object.")
    return manifest


def plan_deletions(api: GitHub, settings: Settings, versions: list[dict]) -> tuple[list[dict], dict | None]:
    """The versions to delete, and the dev/healthy version kept as the rollback target."""
    healthy = most_recent_healthy(api, settings.repository, versions)
    protected = {healthy["name"]} if healthy else set()
    now = datetime.now(timezone.utc)
    deletions = select_deletions(versions, protected, now, settings.max_age_days)
    # Any version, tagged or not, can be a manifest of a kept index: read every kept version
    # once, then again those that the children found keep in turn (an index of indexes).
    read: set[int] = set()
    while deletions:
        deleting = {version["id"] for version in deletions}
        unread = [v for v in versions if v["id"] not in deleting and v["id"] not in read]
        if not unread:
            break
        for version in unread:
            protected |= child_digests(read_manifest(settings.image, version["name"]))
            read.add(version["id"])
        deletions = select_deletions(versions, protected, now, settings.max_age_days)
    # Images, then their signature indexes, then manifests (untagged): a run stopped half-way
    # leaves orphans for the next run to delete, never a tagged image missing its manifests and
    # never an image whose signature is gone, which would look like a publication that failed
    # to sign. The sort is stable: within one kind the order given is kept.
    return sorted(deletions, key=deletion_rank), healthy


def deletion_rank(version: dict) -> int:
    """0 for an image, 1 for the index of signatures of an image, 2 for an untagged manifest."""
    tags = tags_of(version)
    if not tags:
        return 2
    if all(SIGNATURE_TAG.fullmatch(tag) for tag in tags):
        return 1
    return 0


def summary_lines(settings: Settings, versions: list[dict], deletions: list[dict], healthy: dict | None) -> list[str]:
    criteria = (
        f"last updated more than {settings.max_age_days} days ago, tagged only `main-*` or as the "
        f"signature of an image that is not kept, or untagged"
    )
    if settings.dry_run:
        outcome = f"**Dry run: nothing was deleted.** {len(deletions)} of {len(versions)} versions would be ({criteria})."
    else:
        outcome = f"**Deleted {len(deletions)} of {len(versions)} versions** ({criteria})."
    if healthy:
        kept = f"Kept as the most recent `{HEALTHY_CONTEXT}` image: `{healthy['name']}` ({', '.join(tags_of(healthy) or [])})."
    else:
        kept = f"No image's commit carries `{HEALTHY_CONTEXT}`, so none is kept for it."
    lines = [f"### Registry cleanup: `{settings.image}`", "", outcome, "", kept, ""]
    if deletions:
        lines += ["| Version | Tags | Last updated |", "| --- | --- | --- |"]
        lines += [
            f"| `{v['name']}` | {', '.join(f'`{t}`' for t in tags_of(v) or []) or 'untagged'} | {v['updated_at']} |"
            for v in deletions
        ]
    return lines + [""]


def one_line(text: object) -> str:
    """Text for a summary line: line breaks become spaces."""
    return " ".join(str(text).splitlines())


def command_text(text: object) -> str:
    """Text for a workflow command (::error::): one line, `%` escaped as the runner expects."""
    return one_line(str(text).replace("%", "%25"))


def write_summary(lines: list[str]) -> None:
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")


def delete_versions(api: GitHub, settings: Settings, deletions: list[dict]) -> None:
    for count, version in enumerate(deletions):
        try:
            api.delete(f"{settings.versions_path}/{version['id']}")
        except ApiError as error:
            raise CleanupError(
                f"{error}. Deleted {count} of {len(deletions)} before this. Deleting with the "
                f"GITHUB_TOKEN needs the Admin role on the package: package settings, Manage "
                f"Actions access, give {settings.repository} the Admin role."
            ) from error
        print(f"Deleted {version['name']} ({', '.join(tags_of(version) or []) or 'untagged'}).")


def main() -> int:
    try:
        settings = read_settings(os.environ)
        api = GitHub(settings.token, settings.api_url)
        versions = api.get_list(f"{settings.versions_path}?{PER_PAGE}")
        deletions, healthy = plan_deletions(api, settings, versions)
        if not settings.dry_run:
            delete_versions(api, settings, deletions)
    except (CleanupError, ApiError) as error:
        print(f"::error title=Registry cleanup failed::{command_text(error)}")
        write_summary(["### Registry cleanup", "", f"**Failed.** {one_line(error)}", ""])
        return 1
    write_summary(summary_lines(settings, versions, deletions, healthy))
    verb = "would be deleted (dry run)" if settings.dry_run else "deleted"
    print(f"{len(deletions)} version(s) of {settings.image} {verb}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
