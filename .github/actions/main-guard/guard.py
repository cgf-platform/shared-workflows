#!/usr/bin/env python3
"""Flag the commits that reached a branch without a green, merged pull request.

GitHub's free plan has no branch protection for private repositories. A product that
works from forks, where only the CTO merges, replaces it with this guard: on every push
to the guarded branch it classifies each pushed commit, and opens an issue labelled
`main-guard` for each one that is not OK.

A commit is
- OK when a pull request merged into the branch introduced it and all of that pull
  request's check runs completed without failing. A pull request with no check run at
  all (its path filters skipped every workflow) is OK. The merge or squash commit of a
  pull request is OK: GitHub lists that pull request for it.
- NO_MERGED_PULL when no pull request merged into the branch introduced it, asked twice
  (GitHub can take a moment to link a just-merged pull request). A pull request merged
  into another branch does not count.
- FAILED_CHECKS when such a pull request has a completed check run whose conclusion is
  not success, neutral or skipped (failure, cancelled, timed_out, action_required...).
- PENDING_CHECKS when none failed but one was still not completed at the deadline.

The check runs judged are those of the pull request's head commit, where its validation
ran. A pull request merged while its checks were still running is not let through: the
guard waits for them to complete, up to CHECKS_WAIT_SECONDS for the whole run (inside
the job's timeout), then judges them. Its own run is left out, for when the pull
request's head is the pushed commit itself.

Which commits: on a push, every commit the compare API lists for before...after. After a
force push (`after` not a fast-forward of `before`) that is every commit new to the
branch, with a warning. When the push created the branch, only its head. A push that
deleted the branch checks nothing. A `before` GitHub does not know fails the job rather
than guess. On a manual run, the commit named by SHA, and only it.

Untrusted text (check names, pull request titles) goes into issues as code spans, so it
can neither format nor mention; nothing echoed into a workflow command keeps a line break.

A commit with an open `main-guard` issue (its full SHA in the title) gets no second one.
The label is created when the repository lacks it, and an issue that comes back without
it fails the job: GitHub drops labels a token may not set. The job fails whenever it
flags a commit, so the run is red as well as the issue open.

Inputs (environment): GH_TOKEN, SHA (manual run), GITHUB_REPOSITORY, GITHUB_REF,
GITHUB_EVENT_NAME, GITHUB_EVENT_PATH, GITHUB_API_URL, GITHUB_SERVER_URL, GITHUB_RUN_ID,
GITHUB_ACTOR, GITHUB_STEP_SUMMARY.
"""

from __future__ import annotations

import enum
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

LABEL = "main-guard"
LABEL_COLOR = "b60205"
LABEL_DESCRIPTION = "A commit reached the branch without a green, merged pull request"
PASSING_CONCLUSIONS = frozenset({"success", "neutral", "skipped"})
FULL_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
NO_COMMIT = re.compile(r"0+")  # `before` of a push that created the branch
PER_PAGE = "per_page=100"
CHECKS_WAIT_SECONDS = 20 * 60  # the job's timeout-minutes (30) leaves room to open the issues
CHECKS_POLL_SECONDS = 30
PULLS_RETRY_SECONDS = 15
CODE_SPAN_LIMIT = 200


class Verdict(enum.Enum):
    OK = "OK"
    NO_MERGED_PULL = "NO_MERGED_PULL"
    FAILED_CHECKS = "FAILED_CHECKS"
    PENDING_CHECKS = "PENDING_CHECKS"


REASONS = {
    Verdict.NO_MERGED_PULL: "without a merged pull request",
    Verdict.FAILED_CHECKS: "through a pull request whose checks failed",
    Verdict.PENDING_CHECKS: "through a pull request whose checks were still running",
}


def classify_commit(sha: str, associated_pulls: list[dict], check_runs: list[dict]) -> Verdict:
    """How commit `sha` reached the branch.

    `associated_pulls` are the pull requests into the branch that introduced it, and
    `check_runs` the check runs of their head commits. `sha` names the commit; the
    verdict depends on the pull requests and the check runs only.
    """
    if not any(pull.get("merged_at") for pull in associated_pulls):
        return Verdict.NO_MERGED_PULL
    if failed_check_runs(check_runs):
        return Verdict.FAILED_CHECKS
    if pending_check_runs(check_runs):
        return Verdict.PENDING_CHECKS
    return Verdict.OK


def failed_check_runs(check_runs: list[dict]) -> list[dict]:
    return [
        run
        for run in check_runs
        if run.get("status") == "completed" and run.get("conclusion") not in PASSING_CONCLUSIONS
    ]


def pending_check_runs(check_runs: list[dict]) -> list[dict]:
    return [run for run in check_runs if run.get("status") != "completed"]


def code_span(text: object) -> str:
    """Untrusted text as inline code: one line, no backtick, so no markdown and no mention."""
    flat = " ".join(str(text).replace("`", "'").split())
    if len(flat) > CODE_SPAN_LIMIT:
        flat = flat[: CODE_SPAN_LIMIT - 3] + "..."
    return f"`{flat}`"


def one_line(text: object) -> str:
    """Text for a summary line: line breaks become spaces."""
    return " ".join(str(text).splitlines())


def command_text(text: object) -> str:
    """Text for a workflow command (::error::): one line, `%` escaped as the runner expects."""
    return one_line(str(text).replace("%", "%25"))


class GuardError(Exception):
    """Stops the guard; the message says what was wrong."""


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

    def get_pages(self, path: str) -> list[Any]:
        pages = []
        url: str | None = f"{self._api_url}/{path}"
        while url:
            body, link = self._request("GET", url)
            pages.append(body)
            url = self._next_page(link)
        return pages

    def get_list(self, path: str) -> list[Any]:
        return [item for page in self.get_pages(path) for item in page]

    def post(self, path: str, body: dict) -> Any:
        return self._request("POST", f"{self._api_url}/{path}", body)[0]

    def _next_page(self, link: str) -> str | None:
        match = self.NEXT_LINK.search(link)
        if not match:
            return None
        url = match.group(1)
        # The token goes with every request: never to a host the API did not name as itself.
        if not url.startswith(f"{self._api_url}/"):
            raise ApiError(0, "GET", url, f"next page is outside {self._api_url}")
        return url

    def _request(self, method: str, url: str, body: dict | None = None) -> tuple[Any, str]:
        request = urllib.request.Request(
            url,
            data=json.dumps(body).encode() if body is not None else None,
            method=method,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {self._token}",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "cgf-platform-shared-workflows",
                "Content-Type": "application/json",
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
class Context:
    repository: str
    branch: str
    server_url: str
    run_id: str
    run_url: str
    actor: str
    checks_deadline: float  # time.monotonic() after which running checks are no longer awaited


@dataclass
class Result:
    sha: str
    verdict: Verdict
    pulls: list[dict]
    failed_checks: list[dict]
    pending_checks: list[dict] = field(default_factory=list)
    issue: dict | None = None
    issue_existed: bool = False


@dataclass
class Plan:
    commits: list[str]
    notes: list[str] = field(default_factory=list)


def read_context(env: Mapping[str, str]) -> Context:
    if not env.get("GH_TOKEN"):
        raise GuardError("GH_TOKEN is empty: pass the job's GITHUB_TOKEN as github-token.")
    ref = env.get("GITHUB_REF", "")
    if not ref.startswith("refs/heads/"):
        raise GuardError(f"main-guard guards a branch, but this run is on '{ref}'.")
    repository = env["GITHUB_REPOSITORY"]
    server_url = env.get("GITHUB_SERVER_URL", "https://github.com")
    run_id = env.get("GITHUB_RUN_ID", "")
    return Context(
        repository=repository,
        branch=ref.removeprefix("refs/heads/"),
        server_url=server_url,
        run_id=run_id,
        run_url=f"{server_url}/{repository}/actions/runs/{run_id}",
        actor=env.get("GITHUB_ACTOR", "unknown"),
        checks_deadline=time.monotonic() + CHECKS_WAIT_SECONDS,
    )


def plan_commits(api: GitHub, context: Context, env: Mapping[str, str]) -> Plan:
    requested = env.get("SHA", "")
    if requested:
        if not FULL_SHA.fullmatch(requested):
            raise GuardError(
                f"sha '{requested}' is not a full commit SHA (40 lowercase hexadecimal characters)."
            )
        return Plan([requested], [f"Manual run: commit `{requested}` only."])
    event_name = env.get("GITHUB_EVENT_NAME", "")
    if event_name != "push":
        raise GuardError(
            f"main-guard checks a push, or the commit named by `sha`; this is a "
            f"'{event_name}' run with no sha."
        )
    event = read_event(env.get("GITHUB_EVENT_PATH", ""))
    before, after = str(event.get("before", "")), str(event.get("after", ""))
    if event.get("deleted") is True or NO_COMMIT.fullmatch(after):
        return Plan([], [f"The push deleted `{context.branch}`: there is no commit to check."])
    if not FULL_SHA.fullmatch(after):
        raise GuardError(f"the push event names no head commit ('{after}').")
    if NO_COMMIT.fullmatch(before):
        return Plan([after], [f"The push created `{context.branch}`: only its head is checked."])
    if not FULL_SHA.fullmatch(before):
        raise GuardError(f"the push event's `before` is not a commit SHA ('{before}').")
    return plan_push_range(api, context, before, after)


def plan_push_range(api: GitHub, context: Context, before: str, after: str) -> Plan:
    try:
        pages = api.get_pages(f"repos/{context.repository}/compare/{before}...{after}?{PER_PAGE}")
    except ApiError as error:
        if error.status != 404:
            raise
        raise GuardError(
            f"GitHub does not know the push's `before` commit {before} ({error}), so the "
            f"pushed commits cannot be listed. Check them with manual runs (input sha)."
        ) from error
    status = pages[0].get("status")
    commits = [commit["sha"] for page in pages for commit in page.get("commits", [])]
    plan = Plan(commits or [after])
    if status != "ahead":
        note = (
            f"`{after}` is not a fast-forward of `{before}` (compare: {status}): history was "
            f"rewritten, so the {len(plan.commits)} commit(s) new to the branch are checked."
        )
        print(f"::warning title=Not a fast-forward::{command_text(note)}")
        plan.notes.append(note)
    return plan


def read_event(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as handle:
            event = json.load(handle)
    except (OSError, ValueError) as error:
        raise GuardError(f"cannot read the push event at '{path}': {error}") from error
    if not isinstance(event, dict):
        raise GuardError(f"the push event at '{path}' is not a JSON object.")
    return event


def check_commit(api: GitHub, context: Context, sha: str, runs_by_head: dict[str, list[dict]]) -> Result:
    pulls = pulls_into_branch(api, context, sha)
    if not any(pull.get("merged_at") for pull in pulls):
        time.sleep(PULLS_RETRY_SECONDS)
        pulls = pulls_into_branch(api, context, sha)
    merged = [pull for pull in pulls if pull.get("merged_at")]
    runs: list[dict] = []
    for pull in merged:
        head = pull["head"]["sha"]
        if head not in runs_by_head:
            runs_by_head[head] = completed_check_runs(api, context, head)
        runs.extend(runs_by_head[head])
    return Result(
        sha, classify_commit(sha, pulls, runs), merged, failed_check_runs(runs), pending_check_runs(runs)
    )


def pulls_into_branch(api: GitHub, context: Context, sha: str) -> list[dict]:
    associated = api.get_list(f"repos/{context.repository}/commits/{sha}/pulls?{PER_PAGE}")
    return [pull for pull in associated if pull.get("base", {}).get("ref") == context.branch]


def completed_check_runs(api: GitHub, context: Context, head: str) -> list[dict]:
    """The check runs of `head` once all have completed, or as they stand at the deadline."""
    while True:
        pages = api.get_pages(f"repos/{context.repository}/commits/{head}/check-runs?{PER_PAGE}")
        runs = [
            run
            for page in pages
            for run in page.get("check_runs", [])
            if not is_own_run(run, context)
        ]
        remaining = context.checks_deadline - time.monotonic()
        if not pending_check_runs(runs) or remaining <= 0:
            return runs
        time.sleep(min(CHECKS_POLL_SECONDS, remaining))


def is_own_run(run: dict, context: Context) -> bool:
    """A job of this guard's workflow run: GitHub links its check run to the run's job page."""
    if not context.run_id:
        return False
    marker = f"/{context.repository}/actions/runs/{context.run_id}/job/"
    return any(marker in str(run.get(key) or "") for key in ("details_url", "html_url"))


def open_issues(api: GitHub, context: Context, flagged: list[Result]) -> None:
    existing = [
        issue
        for issue in api.get_list(
            f"repos/{context.repository}/issues?state=open&labels={LABEL}&{PER_PAGE}"
        )
        if "pull_request" not in issue
    ]
    label_checked = False
    for result in flagged:
        result.issue = next((issue for issue in existing if result.sha in issue.get("title", "")), None)
        if result.issue:
            result.issue_existed = True
            continue
        if not label_checked:
            ensure_label(api, context.repository)
            label_checked = True
        result.issue = api.post(
            f"repos/{context.repository}/issues",
            {"title": issue_title(context, result), "body": issue_body(context, result), "labels": [LABEL]},
        )
        labels = [label.get("name") for label in result.issue.get("labels", [])]
        if LABEL not in labels:
            raise GuardError(
                f"issue #{result.issue.get('number')} was opened without the {LABEL} label: "
                f"the token may not set labels (it needs issues: write)."
            )


def ensure_label(api: GitHub, repository: str) -> None:
    try:
        api.get(f"repos/{repository}/labels/{LABEL}")
    except ApiError as error:
        if error.status != 404:
            raise
        api.post(
            f"repos/{repository}/labels",
            {"name": LABEL, "color": LABEL_COLOR, "description": LABEL_DESCRIPTION},
        )


def issue_title(context: Context, result: Result) -> str:
    return f"{LABEL}: {result.sha} reached {context.branch} {REASONS[result.verdict]}"


def issue_body(context: Context, result: Result) -> str:
    lines = [
        f"Commit `{result.sha}` reached `{context.branch}` {REASONS[result.verdict]}.",
        "",
        f"- Commit: {context.server_url}/{context.repository}/commit/{result.sha}",
        f"- Run started by: {code_span(context.actor)}",
        f"- Guard run: {context.run_url}",
    ]
    lines += [
        f"- Pull request: {pull.get('html_url')} {code_span(pull['title']) if pull.get('title') else ''}".rstrip()
        for pull in result.pulls
    ]
    lines += [
        f"- Failed check: {code_span(run.get('name'))} ({run.get('conclusion')}) {run.get('html_url') or ''}".rstrip()
        for run in result.failed_checks
    ]
    if result.verdict is Verdict.PENDING_CHECKS:
        minutes = CHECKS_WAIT_SECONDS // 60
        lines += [
            f"- Still running after {minutes} minutes: {code_span(run.get('name'))} ({run.get('status')}) "
            f"{run.get('html_url') or ''}".rstrip()
            for run in result.pending_checks
        ]
    lines += [
        "",
        "On the free plan, forks, merges by the CTO only and this guard stand in for branch "
        "protection. Find out how the commit got here, then close this issue.",
    ]
    return "\n".join(lines)


def summary_lines(context: Context, plan: Plan, results: list[Result]) -> list[str]:
    lines = [f"### main-guard: `{context.branch}`", ""]
    lines += [f"> {note}" for note in plan.notes]
    lines += ["", "| Commit | Verdict | Pull request | Issue |", "| --- | --- | --- | --- |"]
    for result in results:
        pulls = ", ".join(f"#{pull.get('number')}" for pull in result.pulls) or "none"
        issue = ""
        if result.issue:
            issue = f"#{result.issue.get('number')}" + (" (already open)" if result.issue_existed else "")
        lines.append(f"| `{result.sha[:12]}` | {result.verdict.value} | {pulls} | {issue} |")
    return lines + [""]


def write_summary(lines: list[str]) -> None:
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")


def main() -> int:
    try:
        context = read_context(os.environ)
        api = GitHub(os.environ["GH_TOKEN"], os.environ.get("GITHUB_API_URL", "https://api.github.com"))
        plan = plan_commits(api, context, os.environ)
        runs_by_head: dict[str, list[dict]] = {}
        results = [check_commit(api, context, sha, runs_by_head) for sha in plan.commits]
        flagged = [result for result in results if result.verdict is not Verdict.OK]
        if flagged:
            open_issues(api, context, flagged)
    except (GuardError, ApiError) as error:
        print(f"::error title=main-guard could not check::{command_text(error)}")
        write_summary(["### main-guard", "", f"**Could not check the push.** {one_line(error)}", ""])
        return 1
    write_summary(summary_lines(context, plan, results))
    for result in flagged:
        message = (
            f"{result.sha} reached {context.branch} {REASONS[result.verdict]} "
            f"(issue #{result.issue.get('number')})."
        )
        print(f"::error title=Unguarded commit::{command_text(message)}")
    print(f"main-guard: {len(results)} commit(s) checked, {len(flagged)} flagged.")
    return 1 if flagged else 0


if __name__ == "__main__":
    sys.exit(main())
