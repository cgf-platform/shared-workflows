#!/usr/bin/env python3
"""Fail unless the vulnerability scan left a readable SARIF report.

The vulnerability gate passes when it finds no report ("the scan did not complete"),
so on its own it fails OPEN: a scan that wrote nothing lets an image through
unexamined. The publish workflows run this check between the scan and the gate, so
that "scanned before push" means a scan actually produced a report.

A report is accepted when it is a JSON object whose `runs` is a non-empty list, each
run naming its tool (`tool.driver`) and listing its results (an empty list is a clean
scan). Whether those results block is the gate's decision, not this check's.

Exit 1, with an error naming the cause in the log and the run summary, when the
report is missing, empty, not JSON, or not shaped like SARIF. 0 otherwise.
"""

from __future__ import annotations

import json
import os
import sys


class ReportError(Exception):
    pass


def check_report(path: str) -> int:
    """Return the number of results in a well-formed report; raise ReportError otherwise."""
    if not path:
        raise ReportError("the scan produced no report (it named no SARIF file)")
    if not os.path.isfile(path):
        raise ReportError(f"the scan produced no report: {path} does not exist")
    try:
        with open(path, encoding="utf-8") as fh:
            raw = fh.read()
    except (OSError, UnicodeDecodeError) as exc:
        raise ReportError(f"the scan report {path} cannot be read: {exc}") from exc
    if not raw.strip():
        raise ReportError(f"the scan report {path} is empty")
    try:
        report = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ReportError(f"the scan report {path} is not valid JSON: {exc}") from exc
    return count_results(path, report)


def count_results(path: str, report: object) -> int:
    if not isinstance(report, dict):
        raise ReportError(
            f"{path} is not a SARIF report: expected a JSON object, got {type(report).__name__}"
        )
    runs = report.get("runs")
    if not isinstance(runs, list) or not runs:
        raise ReportError(f"{path} is not a SARIF report: 'runs' must be a non-empty list")
    total = 0
    for number, run in enumerate(runs, 1):
        where = f"{path}: run {number}"
        if not isinstance(run, dict):
            raise ReportError(f"{where} is not an object")
        tool = run.get("tool")
        if not isinstance(tool, dict) or not isinstance(tool.get("driver"), dict):
            raise ReportError(f"{where} names no tool (tool.driver)")
        results = run.get("results")
        if not isinstance(results, list):
            raise ReportError(f"{where} has no 'results' list, so it did not report what it found")
        for index, result in enumerate(results, 1):
            if not isinstance(result, dict):
                raise ReportError(f"{where}: result {index} is not an object")
        total += len(results)
    return total


def main() -> int:
    path = os.environ.get("SARIF_FILE", "")
    try:
        results = check_report(path)
    except ReportError as exc:
        write_summary(
            ["### Vulnerability scan", "", f"**No usable scan report.** {exc}. Nothing was published.", ""]
        )
        print(f"::error title=No scan report::{exc}. Refusing to gate or publish an unscanned image.")
        return 1
    print(f"Scan report {path}: {results} result(s). The vulnerability gate decides if they block.")
    return 0


def write_summary(lines: list[str]) -> None:
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")


if __name__ == "__main__":
    sys.exit(main())
