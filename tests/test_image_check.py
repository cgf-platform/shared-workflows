"""Behavioural tests for docker-publish's image check: confined to the app's checkout.

Run from the repo root:  python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPT_PATH = (
    Path(__file__).resolve().parents[1] / ".github/actions/image-check/image_check.py"
)
_spec = importlib.util.spec_from_file_location("image_check", SCRIPT_PATH)
image_check = importlib.util.module_from_spec(_spec)
sys.modules["image_check"] = image_check
_spec.loader.exec_module(image_check)

IMAGE_REF = "ghcr.io/cgf-dsi/batio-app:main-0123456789abcdef"


class CheckResult:
    def __init__(self, exit_code: int, stdout: str) -> None:
        self.exit_code = exit_code
        self.stdout = stdout


class ImageCheckTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.workspace = root / "workspace"
        self.outside = root / "outside"
        self.workspace.mkdir()
        self.outside.mkdir()
        self.ran = root / "ran.txt"  # every test script records its run here

    def script(self, path: Path, body: str = "", executable: bool = True) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            f'#!/bin/sh\nprintf \'%s|%s|%s\' "$IMAGE" "$1" "$PWD" > "{self.ran}"\n{body}\n',
            encoding="utf-8",
        )
        mode = path.stat().st_mode
        path.chmod(mode | stat.S_IXUSR if executable else mode & ~stat.S_IXUSR)
        return path

    def run_check(self, image_check_path: str) -> CheckResult:
        env = {
            "IMAGE_CHECK": image_check_path,
            "IMAGE_REF": IMAGE_REF,
            "GITHUB_WORKSPACE": str(self.workspace),
        }
        stdout = io.StringIO()
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(stdout):
            exit_code = image_check.main()
        return CheckResult(exit_code, stdout.getvalue())

    # -- the path must stay inside the checkout -------------------------------

    def test_absolute_path_is_rejected_without_running_anything(self) -> None:
        inside = self.script(self.workspace / "check.sh")

        result = self.run_check(str(inside))

        self.assertEqual(1, result.exit_code)
        self.assertIn("::error title=Image check rejected::", result.stdout)
        self.assertIn("is absolute", result.stdout)
        self.assertFalse(self.ran.exists())

    def test_path_escaping_through_dotdot_is_rejected_without_running_anything(self) -> None:
        self.script(self.outside / "check.sh")

        result = self.run_check("../outside/check.sh")

        self.assertEqual(1, result.exit_code)
        self.assertIn("outside the repository checkout", result.stdout)
        self.assertFalse(self.ran.exists())

    def test_symlink_out_of_the_checkout_is_rejected_without_running_anything(self) -> None:
        target = self.script(self.outside / "check.sh")
        (self.workspace / "check.sh").symlink_to(target)

        result = self.run_check("check.sh")

        self.assertEqual(1, result.exit_code)
        self.assertIn("outside the repository checkout", result.stdout)
        self.assertFalse(self.ran.exists())

    def test_dotdot_that_stays_inside_the_checkout_is_accepted(self) -> None:
        self.script(self.workspace / "check.sh")
        (self.workspace / "scripts").mkdir()

        result = self.run_check("scripts/../check.sh")

        self.assertEqual(0, result.exit_code)
        self.assertTrue(self.ran.exists())

    def test_missing_script_is_rejected(self) -> None:
        result = self.run_check("scripts/verify-image.sh")

        self.assertEqual(1, result.exit_code)
        self.assertIn("is not a file", result.stdout)

    def test_non_executable_script_is_rejected(self) -> None:
        self.script(self.workspace / "check.sh", executable=False)

        result = self.run_check("check.sh")

        self.assertEqual(1, result.exit_code)
        self.assertIn("is not executable", result.stdout)
        self.assertFalse(self.ran.exists())

    # -- running it -------------------------------------------------------------

    def test_script_gets_the_image_as_IMAGE_and_first_argument_from_the_checkout(self) -> None:
        self.script(self.workspace / "scripts" / "verify-image.sh")

        result = self.run_check("scripts/verify-image.sh")

        self.assertEqual(0, result.exit_code)
        self.assertEqual(
            f"{IMAGE_REF}|{IMAGE_REF}|{self.workspace}", self.ran.read_text(encoding="utf-8")
        )

    def test_failing_script_fails_the_step_with_its_exit_code(self) -> None:
        self.script(self.workspace / "check.sh", body="exit 3")

        result = self.run_check("check.sh")

        self.assertEqual(3, result.exit_code)
        self.assertIn("::error title=Image check failed::check.sh exited 3", result.stdout)


if __name__ == "__main__":
    unittest.main()
