"""Behavioural tests for the scan-report check that makes the publish workflows fail closed.

Run from the repo root:  python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPT_PATH = (
    Path(__file__).resolve().parents[1]
    / ".github/actions/scan-report-check/scan_report.py"
)
_spec = importlib.util.spec_from_file_location("scan_report", SCRIPT_PATH)
scan_report = importlib.util.module_from_spec(_spec)
sys.modules["scan_report"] = scan_report
_spec.loader.exec_module(scan_report)

# What grype 0.122.1, the version anchore/scan-action v7.4.3 runs, writes for a scan
# that finds nothing.
CLEAN_SCAN = {
    "version": "2.1.0",
    "$schema": "https://docs.oasis-open.org/sarif/sarif/v2.1.0/errata01/os/schemas/sarif-schema-2.1.0.json",
    "runs": [
        {
            "tool": {
                "driver": {
                    "name": "grype",
                    "version": "0.122.1",
                    "informationUri": "https://github.com/anchore/grype",
                }
            },
            "results": [],
        }
    ],
}
GRYPE = {"driver": {"name": "grype"}}


class CheckResult:
    def __init__(self, exit_code: int, stdout: str, summary: str) -> None:
        self.exit_code = exit_code
        self.stdout = stdout
        self.summary = summary


class ScanReportCheckTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def report(self, content: str) -> str:
        path = self.tmp / "results.sarif"
        path.write_text(content, encoding="utf-8")
        return str(path)

    def run_check(self, sarif_file: str) -> CheckResult:
        summary_file = self.tmp / "summary.md"
        env = {"SARIF_FILE": sarif_file, "GITHUB_STEP_SUMMARY": str(summary_file)}
        stdout = io.StringIO()
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(stdout):
            exit_code = scan_report.main()
        summary = summary_file.read_text(encoding="utf-8") if summary_file.exists() else ""
        return CheckResult(exit_code, stdout.getvalue(), summary)

    # -- no report: the case the gate lets through --------------------------

    def test_missing_report_fails(self) -> None:
        result = self.run_check(str(self.tmp / "results.sarif"))

        self.assertEqual(1, result.exit_code)
        self.assertIn("::error title=No scan report::", result.stdout)
        self.assertIn("does not exist", result.stdout)

    def test_scan_that_named_no_report_fails(self) -> None:
        result = self.run_check("")

        self.assertEqual(1, result.exit_code)
        self.assertIn("no report", result.stdout)

    def test_failure_is_explained_in_the_run_summary(self) -> None:
        result = self.run_check(str(self.tmp / "results.sarif"))

        self.assertIn("No usable scan report", result.summary)
        self.assertIn("does not exist", result.summary)

    # -- empty or malformed --------------------------------------------------

    def test_empty_report_fails(self) -> None:
        for name, content in {"empty": "", "blank": "  \n"}.items():
            with self.subTest(name):
                result = self.run_check(self.report(content))

                self.assertEqual(1, result.exit_code)
                self.assertIn("is empty", result.stdout)

    def test_malformed_report_fails_and_names_the_cause(self) -> None:
        cases = {
            "not json": ("{ nope", "not valid JSON"),
            "json list": ("[]", "expected a JSON object"),
            "no runs": (json.dumps({"version": "2.1.0"}), "'runs'"),
            "empty runs": (json.dumps({"version": "2.1.0", "runs": []}), "'runs'"),
            "run without tool": (json.dumps({"runs": [{"results": []}]}), "tool.driver"),
            "run without results": (json.dumps({"runs": [{"tool": GRYPE}]}), "'results'"),
            "results not a list": (
                json.dumps({"runs": [{"tool": GRYPE, "results": {}}]}),
                "'results'",
            ),
            "result not an object": (
                json.dumps({"runs": [{"tool": GRYPE, "results": ["CVE-2026-0001"]}]}),
                "result 1",
            ),
        }
        for name, (content, cause) in cases.items():
            with self.subTest(name):
                result = self.run_check(self.report(content))

                self.assertEqual(1, result.exit_code)
                self.assertIn("::error title=No scan report::", result.stdout)
                self.assertIn(cause, result.stdout)

    # -- a real report passes, whatever it found ------------------------------

    def test_clean_report_with_zero_findings_passes(self) -> None:
        result = self.run_check(self.report(json.dumps(CLEAN_SCAN)))

        self.assertEqual(0, result.exit_code)
        self.assertNotIn("::error", result.stdout)
        self.assertIn("0 result(s)", result.stdout)

    def test_report_with_findings_passes_and_leaves_the_decision_to_the_gate(self) -> None:
        report = json.loads(json.dumps(CLEAN_SCAN))
        report["runs"][0]["results"] = [{"ruleId": "CVE-2026-0001-libfoo", "level": "error"}]

        result = self.run_check(self.report(json.dumps(report)))

        self.assertEqual(0, result.exit_code)
        self.assertIn("1 result(s)", result.stdout)


if __name__ == "__main__":
    unittest.main()
