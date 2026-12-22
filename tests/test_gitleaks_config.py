"""Behavioural tests for the guard on a caller's `.gitleaks.toml`.

gitleaks reads `.gitleaks.toml` at the root of the scanned tree, and a file without
`[extend]` and `useDefault = true` REPLACES its default rules: the scan then finds nothing
and passes on a repo full of secrets. The workflow audit runs this guard before gitleaks and
refuses such a file with an `::error file=.gitleaks.toml::` annotation. No file at all is
fine: the scan runs with the default rules.

The guard parses the file with `tomllib` (Python 3.11+; the runner's 3.12 has it).

Run from the repo root:  python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from test_workflow_audit import FAKE_GITHUB_TOKEN, readme_gitleaks_toml

SCRIPT_PATH = (
    Path(__file__).resolve().parents[1] / ".github/actions/workflow-audit/gitleaks_config.py"
)
_spec = importlib.util.spec_from_file_location("gitleaks_config", SCRIPT_PATH)
gitleaks_config = importlib.util.module_from_spec(_spec)
sys.modules["gitleaks_config"] = gitleaks_config
_spec.loader.exec_module(gitleaks_config)

ANNOTATION = "::error file=.gitleaks.toml"


class GuardTestCase(unittest.TestCase):
    def check(self, content: str | None) -> tuple[int, str]:
        """Run the guard in a temp checkout holding `.gitleaks.toml` (None: no such file)."""
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        if content is not None:
            (root / ".gitleaks.toml").write_text(content, encoding="utf-8")
        out = io.StringIO()
        with contextlib.chdir(root), contextlib.redirect_stdout(out):
            code = gitleaks_config.main([])
        return code, out.getvalue()


class ConfigThatKeepsTheDefaultRulesTest(GuardTestCase):
    def test_no_file_passes_and_says_nothing(self) -> None:
        code, printed = self.check(None)

        self.assertEqual((0, ""), (code, printed))

    def test_extend_with_use_default_passes(self) -> None:
        code, printed = self.check("[extend]\nuseDefault = true\n")

        self.assertEqual((0, ""), (code, printed))

    def test_extend_with_use_default_and_an_allowlist_passes(self) -> None:
        code, printed = self.check(
            "[extend]\nuseDefault = true\n\n"
            "[[allowlists]]\ndescription = \"fixtures\"\npaths = ['''fixtures/''']\n"
        )

        self.assertEqual((0, ""), (code, printed))

    def test_extend_may_disable_a_rule_and_keep_the_others(self) -> None:
        code, printed = self.check(
            "[extend]\nuseDefault = true\ndisabledRules = [\"generic-api-key\"]\n"
        )

        self.assertEqual((0, ""), (code, printed))

    def test_the_readme_example_passes(self) -> None:
        code, printed = self.check(readme_gitleaks_toml())

        self.assertEqual((0, ""), (code, printed))


class ConfigThatDropsTheDefaultRulesTest(GuardTestCase):
    def assert_refused(self, content: str, cause: str) -> str:
        code, printed = self.check(content)

        self.assertEqual(1, code, printed)
        self.assertTrue(printed.startswith(ANNOTATION), printed)
        self.assertIn(cause, printed)
        # Says how to fix it, both ways.
        self.assertIn("[extend]", printed)
        self.assertIn("useDefault = true", printed)
        self.assertIn("secret-scan: false", printed)
        self.assertEqual(1, printed.count("\n"), "one workflow command, one line")
        return printed

    def test_an_allowlist_without_extend_is_refused(self) -> None:
        self.assert_refused(
            "[[allowlists]]\ndescription = \"fixtures\"\npaths = ['''fixtures/''']\n",
            "no [extend] table",
        )

    def test_an_empty_file_is_refused(self) -> None:
        self.assert_refused("", "no [extend] table")

    def test_extend_with_use_default_false_is_refused(self) -> None:
        self.assert_refused("[extend]\nuseDefault = false\n", "does not set `useDefault = true`")

    def test_extend_with_only_a_path_is_refused(self) -> None:
        self.assert_refused("[extend]\npath = \"base.toml\"\n", "does not set `useDefault = true`")

    def test_extend_with_use_default_as_a_string_is_refused(self) -> None:
        self.assert_refused("[extend]\nuseDefault = \"true\"\n", "does not set `useDefault = true`")

    def test_extend_that_is_not_a_table_is_refused(self) -> None:
        self.assert_refused("extend = \"base.toml\"\n", "no [extend] table")

    def test_a_file_that_is_not_toml_is_refused(self) -> None:
        self.assert_refused("[extend\nuseDefault = true\n", "is not valid TOML")

    def test_a_file_that_is_not_utf8_is_refused(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / ".gitleaks.toml").write_bytes(b"[extend]\nuseDefault = true\n# \xff\xfe\n")
        out = io.StringIO()
        with contextlib.chdir(root), contextlib.redirect_stdout(out):
            code = gitleaks_config.main([])

        self.assertEqual(1, code)
        self.assertIn("is not valid UTF-8", out.getvalue())

    def test_a_directory_named_gitleaks_toml_is_refused(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / ".gitleaks.toml").mkdir()
        out = io.StringIO()
        with contextlib.chdir(root), contextlib.redirect_stdout(out):
            code = gitleaks_config.main([])

        self.assertEqual(1, code)
        self.assertIn("cannot be read", out.getvalue())

    def test_a_secret_in_a_broken_file_is_never_echoed(self) -> None:
        printed = self.assert_refused(f"token = {FAKE_GITHUB_TOKEN} oops\n", "is not valid TOML")

        self.assertNotIn(FAKE_GITHUB_TOKEN, printed)
        self.assertNotIn(FAKE_GITHUB_TOKEN.removeprefix("ghp_")[:12], printed)


class SiblingConfigTest(GuardTestCase):
    """gitleaks hands `.gitleaks.toml` to a loader that tries other extensions first."""

    def check_files(self, files: dict[str, str]) -> tuple[int, str]:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name, content in files.items():
            (root / name).write_text(content, encoding="utf-8")
        out = io.StringIO()
        with contextlib.chdir(root), contextlib.redirect_stdout(out):
            code = gitleaks_config.main([])
        return code, out.getvalue()

    def test_a_sibling_config_is_refused_whatever_its_extension(self) -> None:
        for name in (".gitleaks.json", ".gitleaks.yaml", ".gitleaks.yml", ".gitleaks.hcl"):
            with self.subTest(sibling=name):
                code, printed = self.check_files(
                    {".gitleaks.toml": "[extend]\nuseDefault = true\n", name: "title = \"x\"\n"}
                )

                self.assertEqual(1, code, printed)
                self.assertTrue(printed.startswith(f"::error file={name},"), printed)
                self.assertIn("sits beside .gitleaks.toml", printed)
                self.assertIn("remove it", printed)
                self.assertEqual(1, printed.count("\n"))

    def test_every_extension_the_loader_searches_is_covered(self) -> None:
        # viper's supported extensions, which gitleaks' loader walks for `.gitleaks`.
        for extension in (
            "json", "yaml", "yml", "hcl", "tfvars", "properties", "props", "prop",
            "dotenv", "env", "ini",
        ):
            with self.subTest(extension=extension):
                self.assertIn(f".gitleaks.{extension}", gitleaks_config.SIBLINGS)

    def test_each_problem_is_reported_once_on_its_own_line(self) -> None:
        code, printed = self.check_files(
            {".gitleaks.toml": "title = \"x\"\n", ".gitleaks.json": "title = \"x\"\n"}
        )

        self.assertEqual(1, code)
        lines = printed.splitlines()
        self.assertEqual(2, len(lines), printed)
        self.assertTrue(lines[0].startswith("::error file=.gitleaks.toml,"))
        self.assertTrue(lines[1].startswith("::error file=.gitleaks.json,"))

    def test_a_sibling_alone_is_not_read_by_gitleaks_and_passes(self) -> None:
        # Without `.gitleaks.toml` gitleaks does not look for a config in the tree at all.
        code, printed = self.check_files({".gitleaks.json": "title = \"x\"\n"})

        self.assertEqual((0, ""), (code, printed))


class LazyImportTest(unittest.TestCase):
    """`tomllib` needs Python 3.11: a repo with no `.gitleaks.toml` must not need it."""

    def test_no_config_file_never_imports_tomllib(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        program = (
            "import importlib.util, sys\n"
            "sys.modules['tomllib'] = None  # an import of it now raises ImportError\n"
            f"spec = importlib.util.spec_from_file_location('g', {str(SCRIPT_PATH)!r})\n"
            "module = importlib.util.module_from_spec(spec)\n"
            "spec.loader.exec_module(module)\n"
            "sys.exit(module.main([]))\n"
        )
        done = subprocess.run(
            [sys.executable, "-I", "-c", program],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

        self.assertEqual((0, ""), (done.returncode, done.stdout), done.stderr)


class AnnotationTest(unittest.TestCase):
    def test_data_escapes_what_could_end_or_start_a_workflow_command(self) -> None:
        self.assertEqual("100%25 a%0Ab%0D", gitleaks_config.escape_data("100% a\nb\r"))

    def test_property_escapes_the_separators_too(self) -> None:
        self.assertEqual("a%3Ab%2Cc%25", gitleaks_config.escape_property("a:b,c%"))


class CommandLineTest(unittest.TestCase):
    """The way the action runs it: from the root of the caller's checkout, by exit code."""

    def run_script(self, files: dict[str, str]) -> subprocess.CompletedProcess:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name, content in files.items():
            (root / name).write_text(content, encoding="utf-8")
        return subprocess.run(
            [sys.executable, "-I", str(SCRIPT_PATH)],
            cwd=root,
            env={k: v for k, v in os.environ.items() if k != "PYTHONPATH"},
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    def test_a_good_file_exits_zero(self) -> None:
        done = self.run_script({".gitleaks.toml": "[extend]\nuseDefault = true\n"})

        self.assertEqual((0, ""), (done.returncode, done.stdout))

    def test_a_replacing_file_exits_one_with_the_annotation_on_stdout(self) -> None:
        done = self.run_script({".gitleaks.toml": "[allowlist]\npaths = ['''x''']\n"})

        self.assertEqual(1, done.returncode)
        self.assertTrue(done.stdout.startswith(ANNOTATION), done.stdout)

    def test_no_file_exits_zero(self) -> None:
        done = self.run_script({})

        self.assertEqual((0, ""), (done.returncode, done.stdout))


if __name__ == "__main__":
    unittest.main()
