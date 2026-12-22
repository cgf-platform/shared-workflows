"""Tests for the workflow audit: the composite action, the reusable workflow, the policy.

`workflow-audit` runs actionlint (pinned by image digest) and zizmor (the action pinned by
commit SHA) over a repo's workflows and actions, then scans the checked-out tree for
committed secrets with gitleaks (its image pinned by tag and digest). It exists once here
so that no product repo keeps its own copy of the job. What is pinned, on the parsed
files, is:
- all three tools are pinned and each pin lives in one place, so a bump is one edit;
- the secret scan reports even when an earlier check failed, redacts every secret, reads
  the checkout through a read-only mount with no network, and is on unless a caller opts
  out with `secret-scan: false`, which both validate workflows pass through;
- an empty `zizmor-config` falls back to the policy that ships beside the action, and
  that policy hash-pins third-party actions;
- the reusable workflow holds no write scope, runs one job and hands the audit its inputs;
- this repo's own CI audits with the local copy of the action, not a released tag.
actionlint and zizmor are not run by these tests: they run in CI on the files these tests
describe. The secret scan is: `SecretScanBehaviourTest` runs the very command of the action
with the pinned image on a temporary directory, which needs Docker (the runner image ships
it). Without `docker` those tests fail; they never skip.

The files are parsed with Ruby's standard YAML library, see yaml_helpers.py.

Run from the repo root:  python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

from yaml_helpers import REPO_ROOT, read, read_repo_text, read_repo_yaml

ACTION_DIR = ".github/actions/workflow-audit"
ACTION = f"{ACTION_DIR}/action.yml"
POLICY = f"{ACTION_DIR}/zizmor.yml"
OLD_POLICY = ".github/zizmor.yml"
WORKFLOW = "workflow-audit.yml"
CI = "ci.yml"

ACTIONLINT_IMAGE = re.compile(r"rhysd/actionlint@sha256:[0-9a-f]{64}")
ZIZMOR_ACTION = re.compile(r"zizmorcore/zizmor-action@[0-9a-f]{40}")
ZIZMOR_ACTION_WITH_VERSION_COMMENT = re.compile(
    r"zizmorcore/zizmor-action@[0-9a-f]{40} # v\d+\.\d+\.\d+"
)
FULL_SHA_PIN = re.compile(r"@[0-9a-f]{40}$")
OWN_ACTION_BY_TAG = re.compile(
    r"^cgf-platform/shared-workflows/\.github/actions/workflow-audit@v\d+\.\d+\.\d+$"
)
LOCAL_ACTION = "./.github/actions/workflow-audit"
GITLEAKS_IMAGE = "ghcr.io/gitleaks/gitleaks"
GITLEAKS_PIN = re.compile(
    r"^ghcr\.io/gitleaks/gitleaks:v\d+\.\d+\.\d+@sha256:[0-9a-f]{64}$"
)
GITLEAKS_RENOVATE_HINT = "# renovate: datasource=docker depName=ghcr.io/gitleaks/gitleaks"
# The fleet Renovate's custom manager for an image pinned as name:tag@sha256:digest on the
# line after a `# renovate:` annotation, as platform-automation's renovate/github-actions.json
# writes it (its JSON escapes removed, `(?<n>` spelled `(?P<n>`), and the files it reads.
FLEET_DOCKER_PIN_MANAGER = re.compile(
    r"#\s*renovate:\s*datasource=(?P<datasource>docker)\s+depName=(?P<depName>\S+)[ \t]*\n"
    r"[^\n]*?:(?P<currentValue>[^\s:@\"']+)@(?P<currentDigest>sha256:[a-f0-9]{64})"
)
FLEET_DOCKER_PIN_FILES = re.compile(r"(^|/)\.github/actions/[^/]+/action\.ya?ml$")
# Not a credential: made up, and written in two pieces so that the scan of this repo, which
# runs on these very tests, does not flag them. gitleaks reads the whole as a GitHub token.
FAKE_GITHUB_TOKEN = "ghp_" + "aB3dE5fG7hI9jK1lM3nO5pQ7rS9tU1vW3xY5"
# More made-up values, in pieces for the same reason: a password and a second token, and the
# value of an `api_key`, which gitleaks reads as a `generic-api-key`.
FAKE_PASSWORD = "Hk29x" + "Lq81Zv"
FAKE_SECOND_TOKEN = "ghp_" + "Zq9Wx8Ec7Rv6Tb5Yn4Um3Ik2Ol1Pa0Sd9Fg8"
FAKE_API_VALUE = "qZ8vN2xK5m" + "R7tB4cD9fG1hJ5kP3wL6y"
FENCED_TOML = re.compile(r"```toml\n(.*?)```", re.DOTALL)
FINDINGS_TEMPLATE = f"{ACTION_DIR}/findings.tmpl"
# What the template may print of a finding. Its `Secret`, `Match`, `Line` (the whole line)
# and `Context` fields are the ones that can carry a value.
TEMPLATE_FIELDS = {"RuleID", "File", "StartLine", "Fingerprint"}
# An empty `zizmor-config` is falsy, so the policy beside the action is the fallback.
DEFAULT_POLICY_EXPRESSION = re.compile(
    r"^\$\{\{\s*inputs\.zizmor-config\s*\|\|\s*"
    r"format\('\{0\}/zizmor\.yml',\s*github\.action_path\)\s*\}\}$"
)


def steps(job: dict) -> list[dict]:
    return job["steps"]


def trigger(workflow: dict) -> dict:
    # Ruby's YAML reads the bare key `on` as the boolean true, which JSON spells "true".
    return workflow.get("on") or workflow["true"]


def only_job(workflow: dict) -> dict:
    jobs = workflow["jobs"]
    assert len(jobs) == 1, f"expected one job, found {sorted(jobs)}"
    return next(iter(jobs.values()))


def step_running(action: dict, tool: str) -> dict:
    matching = [s for s in steps(action["runs"]) if tool in s.get("run", "")]
    assert len(matching) == 1, f"expected one step running {tool}, found {len(matching)}"
    return matching[0]


def zizmor_step() -> dict:
    matching = [
        s for s in steps(read_repo_yaml(ACTION)["runs"]) if "zizmor-action" in s.get("uses", "")
    ]
    assert len(matching) == 1, f"expected one zizmor step, found {len(matching)}"
    return matching[0]


def secret_scan_step() -> dict:
    matching = [
        s
        for s in steps(read_repo_yaml(ACTION)["runs"])
        if "GITLEAKS_IMAGE" in s.get("env", {})
    ]
    assert len(matching) == 1, f"expected one secret scan step, found {len(matching)}"
    return matching[0]


def run_lines(step: dict) -> list[str]:
    """The commands of a step's `run:`, one per logical line (continuations joined)."""
    joined = re.sub(r"\\\n\s*", " ", step["run"])
    return [line.strip() for line in joined.splitlines() if line.strip()]


def docker_command() -> str:
    [command] = [l for l in run_lines(secret_scan_step()) if l.startswith("docker run")]
    return command


def gitleaks_arguments() -> list[str]:
    """What follows the image in the `docker run`: gitleaks' own command line."""
    tokens = shlex.split(docker_command())
    return tokens[tokens.index("$GITLEAKS_IMAGE") + 1 :]


def template_fields(template: str) -> set[str]:
    """The fields of a finding that a gitleaks template reads, `.File` and the like."""
    fields: set[str] = set()
    for action in re.findall(r"\{\{(.*?)\}\}", template, re.DOTALL):
        action = re.sub(r"/\*.*?\*/", "", action, flags=re.DOTALL)
        action = re.sub(r'"(?:[^"\\]|\\.)*"', '""', action)
        fields.update(re.findall(r"(?<![\w\"])\.([A-Za-z]\w*)", action))
    return fields


def windows(value: str, size: int = 8) -> list[str]:
    """Every run of `size` characters of `value`."""
    return [value[i : i + size] for i in range(len(value) - size + 1)]


def readme_gitleaks_toml() -> str:
    """The `.gitleaks.toml` example of the README, so that the example is the one tested."""
    section = read_repo_text("README.md").split("### Scanning for committed secrets", 1)[1]
    return textwrap.dedent(FENCED_TOML.search(section).group(1))


def repo_yaml_files() -> list[str]:
    return sorted(
        str(path.relative_to(REPO_ROOT))
        for path in (REPO_ROOT / ".github").rglob("*.yml")
    )


class ActionTest(unittest.TestCase):
    def test_actionlint_pinned_by_digest(self) -> None:
        command = step_running(read_repo_yaml(ACTION), "actionlint")["run"]

        self.assertRegex(command, ACTIONLINT_IMAGE)

    def test_actionlint_runs_over_the_callers_checkout(self) -> None:
        command = step_running(read_repo_yaml(ACTION), "actionlint")["run"]

        self.assertIn('-v "$PWD:/repo" -w /repo', command)

    def test_zizmor_action_pinned_by_sha(self) -> None:
        text = read_repo_text(ACTION)

        self.assertEqual(1, len(ZIZMOR_ACTION.findall(text)))
        self.assertRegex(text, ZIZMOR_ACTION_WITH_VERSION_COMMENT)
        self.assertRegex(zizmor_step()["uses"], ZIZMOR_ACTION)

    def test_every_third_party_action_is_pinned_by_full_sha(self) -> None:
        for step in steps(read_repo_yaml(ACTION)["runs"]):
            if "uses" in step:
                with self.subTest(uses=step["uses"]):
                    self.assertRegex(step["uses"], FULL_SHA_PIN)

    def test_zizmor_runs_offline_a_fixed_version_and_annotates(self) -> None:
        with_ = zizmor_step()["with"]

        self.assertEqual("1.31.1", with_["version"])
        self.assertIs(False, with_["online-audits"])
        self.assertIs(False, with_["advanced-security"])
        self.assertIs(True, with_["annotations"])

    def test_zizmor_collects_what_the_caller_asked_for(self) -> None:
        action = read_repo_yaml(ACTION)

        self.assertEqual("${{ inputs.collect }}", zizmor_step()["with"]["collect"])
        self.assertEqual("default", action["inputs"]["collect"]["default"])

    def test_zizmor_still_runs_when_actionlint_failed_so_one_run_reports_both(self) -> None:
        step = zizmor_step()

        self.assertEqual("${{ !cancelled() }}", step.get("if"))
        self.assertNotIn("continue-on-error", step)

    def test_each_tool_is_pinned_in_one_place(self) -> None:
        for pattern in (ACTIONLINT_IMAGE, ZIZMOR_ACTION, re.compile(GITLEAKS_IMAGE)):
            holders = [
                path for path in repo_yaml_files() if pattern.search(read_repo_text(path))
            ]
            with self.subTest(tool=pattern.pattern):
                self.assertEqual([ACTION], holders)

    def test_default_policy_used_when_input_empty(self) -> None:
        action = read_repo_yaml(ACTION)

        self.assertEqual("", action["inputs"]["zizmor-config"]["default"])
        self.assertRegex(zizmor_step()["with"]["config"], DEFAULT_POLICY_EXPRESSION)
        self.assertTrue((REPO_ROOT / ACTION_DIR / "zizmor.yml").is_file())


class SecretScanStepTest(unittest.TestCase):
    """What the action says about the scan; `SecretScanBehaviourTest` runs it."""

    def test_the_image_is_pinned_by_tag_and_digest(self) -> None:
        image = secret_scan_step()["env"]["GITLEAKS_IMAGE"]

        self.assertRegex(image, GITLEAKS_PIN)

    def test_the_pin_carries_the_hint_the_fleet_renovate_reads(self) -> None:
        text = read_repo_text(ACTION)
        image = secret_scan_step()["env"]["GITLEAKS_IMAGE"]
        lines = text.splitlines()
        pinned = [i for i, line in enumerate(lines) if "GITLEAKS_IMAGE:" in line]

        self.assertEqual(1, len(pinned))
        self.assertEqual(GITLEAKS_RENOVATE_HINT, lines[pinned[0] - 1].strip())
        self.assertRegex(ACTION, FLEET_DOCKER_PIN_FILES)
        read_by_renovate = [m.groupdict() for m in FLEET_DOCKER_PIN_MANAGER.finditer(text)]
        tag_and_digest = image.removeprefix(f"{GITLEAKS_IMAGE}:")
        self.assertEqual(
            [
                {
                    "datasource": "docker",
                    "depName": GITLEAKS_IMAGE,
                    "currentValue": tag_and_digest.split("@")[0],
                    "currentDigest": tag_and_digest.split("@")[1],
                }
            ],
            read_by_renovate,
        )

    def test_the_cli_runs_from_its_image_and_not_from_the_paid_action(self) -> None:
        # gitleaks/gitleaks-action needs a paid licence for an organisation.
        for path in repo_yaml_files():
            with self.subTest(file=path):
                self.assertNotRegex(
                    read_repo_text(path), r"uses:\s*gitleaks/gitleaks-action"
                )

    def test_every_secret_is_redacted_and_any_finding_fails_the_step(self) -> None:
        command = docker_command()

        self.assertIn("--redact=100", command)
        self.assertNotRegex(command, r"--redact(?!=100\b)")
        self.assertIn("--exit-code=1", command)
        self.assertNotIn("continue-on-error", secret_scan_step())

    def test_findings_come_from_a_template_and_never_from_verbose_output(self) -> None:
        arguments = gitleaks_arguments()

        # `--verbose` prints the text around a finding, and redacts only the finding's own
        # secret: a neighbouring secret, or a `generic-api-key` match that starts with a
        # token, reaches the log.
        self.assertNotIn("--verbose", arguments)
        self.assertNotIn("-v", arguments)
        for flag, value in (
            ("--report-format", "template"),
            ("--report-template", "/findings.tmpl"),
            ("--report-path", "-"),
        ):
            with self.subTest(flag=flag):
                self.assertEqual(value, arguments[arguments.index(flag) + 1])

    def test_no_colour_codes_reach_the_log(self) -> None:
        self.assertIn("--no-color", gitleaks_arguments())

    def test_the_template_is_mounted_read_only_from_beside_the_action(self) -> None:
        self.assertIn(
            '-v "$GITHUB_ACTION_PATH/findings.tmpl:/findings.tmpl:ro"', docker_command()
        )
        self.assertTrue((REPO_ROOT / FINDINGS_TEMPLATE).is_file())

    def test_the_template_reads_only_rule_file_line_and_fingerprint(self) -> None:
        fields = template_fields(read_repo_text(FINDINGS_TEMPLATE))

        self.assertEqual(TEMPLATE_FIELDS, fields)

    def test_the_template_checks_what_it_extracts_the_fields_of(self) -> None:
        self.assertEqual(
            {"Secret", "Match"},
            template_fields('{{ range . }}{{ .Secret }} {{ printf "%s" .Match }} ".Line"{{ end }}'),
        )
        self.assertEqual(set(), template_fields("{{/* .Secret */}}"))

    def test_the_tree_is_read_through_a_read_only_mount_with_no_network(self) -> None:
        command = docker_command()

        self.assertIn("--network none", command)
        self.assertIn('-v "$PWD:/repo:ro"', command)
        self.assertIn("-w /repo", command)
        self.assertRegex(command, r'"\$GITLEAKS_IMAGE"\s+dir\s')
        self.assertTrue(command.rstrip().endswith(" ."), "scans the checkout's root")

    def test_a_config_that_drops_the_default_rules_is_refused_before_the_scan(self) -> None:
        lines = run_lines(secret_scan_step())

        # Same step, first command: with `-e` a refusal stops the step before gitleaks runs.
        # `-I` keeps the caller's checkout, the working directory, out of the import path.
        self.assertEqual(
            'python3 -I "$GITHUB_ACTION_PATH/gitleaks_config.py"', lines[0]
        )
        self.assertTrue(lines[-1].startswith("docker run"))
        self.assertTrue((REPO_ROOT / ACTION_DIR / "gitleaks_config.py").is_file())

    def test_gitleaks_reads_the_config_the_guard_checked_and_no_other(self) -> None:
        lines = run_lines(secret_scan_step())

        # `--config` outranks every other way gitleaks has of finding a policy, among them a
        # `.gitleaks.json` that its loader tries before `.gitleaks.toml`.
        self.assertEqual(
            ["config=()", "if [ -e .gitleaks.toml ]; then", "config=(--config /repo/.gitleaks.toml)", "fi"],
            lines[1:5],
        )
        self.assertEqual("dir", gitleaks_arguments()[0])
        self.assertIn(' dir "${config[@]}" ', docker_command(), "quoted: an empty list adds nothing")

    def test_no_runner_environment_reaches_the_container(self) -> None:
        # GITLEAKS_CONFIG and GITLEAKS_CONFIG_TOML would override the policy beside the tree.
        for flag in ("-e", "--env", "--env-file", "--privileged"):
            with self.subTest(flag=flag):
                self.assertNotIn(flag, shlex.split(docker_command()))

    def test_the_scan_holds_no_credential(self) -> None:
        step = secret_scan_step()

        self.assertEqual({"GITLEAKS_IMAGE"}, set(step["env"]))
        self.assertNotRegex(read_repo_text(ACTION), r"\$\{\{\s*secrets\.")
        self.assertNotIn("GITHUB_TOKEN", read_repo_text(ACTION))

    def test_it_runs_after_actionlint_and_zizmor_and_whatever_they_did(self) -> None:
        action_steps = steps(read_repo_yaml(ACTION)["runs"])

        self.assertEqual(
            [step_running(read_repo_yaml(ACTION), "actionlint"), zizmor_step(), secret_scan_step()],
            action_steps,
        )
        self.assertRegex(
            secret_scan_step()["if"],
            r"^\$\{\{\s*!cancelled\(\)\s*&&\s*inputs\.secret-scan\s*!=\s*'false'\s*\}\}$",
        )

    def test_a_caller_opts_out_with_false_and_any_other_value_keeps_the_scan(self) -> None:
        # `!= 'false'` and not `== 'true'`: a mistyped value must not switch the scan off.
        condition = secret_scan_step()["if"]

        self.assertIn("!= 'false'", condition)
        self.assertNotIn("== 'true'", condition)

    def test_the_action_input_is_on_by_default(self) -> None:
        secret_scan = read_repo_yaml(ACTION)["inputs"]["secret-scan"]

        self.assertEqual("true", secret_scan["default"])
        self.assertIs(False, secret_scan["required"])
        self.assertTrue(secret_scan["description"].strip())


class SecretScanBehaviourTest(unittest.TestCase):
    """Runs the action's own command, with its pinned image, on a temporary checkout."""

    def scan(
        self,
        files: dict[str, str],
        *,
        env: dict[str, str] | None = None,
        without_guard: bool = False,
    ) -> tuple[subprocess.CompletedProcess, Path]:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name, content in files.items():
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text(content, encoding="utf-8")
        step = secret_scan_step()
        script = step["run"]
        if without_guard:
            script = script.split("\n", 1)[1]
            self.assertNotIn("gitleaks_config.py", script)
        try:
            completed = subprocess.run(
                # The runner's shell for `shell: bash`, and the variable it sets for an action.
                ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
                cwd=root,
                env={
                    **os.environ,
                    **(env or {}),
                    **step["env"],
                    "GITHUB_ACTION_PATH": str(REPO_ROOT / ACTION_DIR),
                    "PWD": str(root),
                },
                capture_output=True,
                text=True,
                timeout=300,
                check=False,
            )
        except FileNotFoundError:
            raise RuntimeError(
                "These tests need bash and Docker on PATH: they run the secret scan of the "
                "action with its pinned image. The GitHub runner image ships both. They "
                "fail rather than skip without them."
            ) from None
        return completed, root

    @staticmethod
    def output(completed: subprocess.CompletedProcess) -> str:
        return completed.stdout + completed.stderr

    def test_a_committed_token_fails_the_scan_and_names_the_rule_and_the_file(self) -> None:
        completed, _ = self.scan({"settings.txt": f"token = {FAKE_GITHUB_TOKEN}\n"})

        self.assertEqual(1, completed.returncode, self.output(completed))
        self.assertIn(
            "::error file=settings.txt,line=1,title=gitleaks github-pat::", completed.stdout
        )

    def test_each_finding_is_one_annotation_with_its_fingerprint_for_gitleaksignore(self) -> None:
        completed, _ = self.scan({"src/settings.txt": f"a = 1\ntoken = {FAKE_GITHUB_TOKEN}\n"})

        commands = [line for line in completed.stdout.splitlines() if line.startswith("::")]
        self.assertEqual(1, len(commands), completed.stdout)
        self.assertTrue(
            commands[0].startswith("::error file=src/settings.txt,line=2,title=gitleaks github-pat::")
        )
        self.assertIn("src/settings.txt:github-pat:2", commands[0])

    def test_the_log_never_carries_the_secret_or_any_piece_of_it(self) -> None:
        completed, _ = self.scan({"settings.txt": f"token = {FAKE_GITHUB_TOKEN}\n"})

        printed = self.output(completed)
        self.assertEqual(1, completed.returncode, printed)
        self.assertEqual([], [w for w in windows(FAKE_GITHUB_TOKEN) if w in printed])

    def test_secrets_and_a_password_on_one_line_never_reach_the_log(self) -> None:
        # The `generic-api-key` match of this line starts with the first token and the
        # `api_key` after it, so the text around a finding holds the other secrets.
        line = (
            f"db_password={FAKE_PASSWORD} {FAKE_GITHUB_TOKEN}.api_key = \"{FAKE_API_VALUE}\""
            f" other={FAKE_SECOND_TOKEN}\n"
        )
        completed, _ = self.scan({"settings.txt": line})

        printed = self.output(completed)
        self.assertEqual(1, completed.returncode, printed)
        for rule in ("github-pat", "generic-api-key"):
            self.assertIn(f"title=gitleaks {rule}::", completed.stdout)
        for name, value in (
            ("password", FAKE_PASSWORD),
            ("first token", FAKE_GITHUB_TOKEN),
            ("api key", FAKE_API_VALUE),
            ("second token", FAKE_SECOND_TOKEN),
        ):
            with self.subTest(value=name):
                self.assertEqual([], [w for w in windows(value) if w in printed])

    def test_a_hostile_file_name_cannot_forge_a_workflow_command(self) -> None:
        completed, _ = self.scan(
            {"a,b:c%d\n::error::forged.txt": f"token = {FAKE_GITHUB_TOKEN}\n"}
        )

        self.assertEqual(1, completed.returncode, self.output(completed))
        self.assertEqual(1, len(completed.stdout.splitlines()), completed.stdout)
        self.assertTrue(
            completed.stdout.startswith(
                "::error file=a%2Cb%3Ac%25d%0A%3A%3Aerror%3A%3Aforged.txt,line=1,"
                "title=gitleaks github-pat::"
            ),
            completed.stdout,
        )

    def test_a_clean_tree_passes(self) -> None:
        completed, _ = self.scan({"README.md": "# nothing to see\n"})

        self.assertEqual(0, completed.returncode, self.output(completed))
        self.assertIn("no leaks found", self.output(completed))

    def test_the_scan_leaves_the_checkout_as_it_found_it(self) -> None:
        completed, root = self.scan({"settings.txt": f"token = {FAKE_GITHUB_TOKEN}\n"})

        self.assertEqual(1, completed.returncode, self.output(completed))
        self.assertEqual(["settings.txt"], sorted(path.name for path in root.iterdir()))

    def test_the_readme_toml_allows_a_test_fixture(self) -> None:
        completed, _ = self.scan(
            {
                "src/test/resources/fixtures/token.txt": f"token = {FAKE_GITHUB_TOKEN}\n",
                ".gitleaks.toml": readme_gitleaks_toml(),
            }
        )

        self.assertEqual(0, completed.returncode, self.output(completed))

    def test_the_readme_toml_keeps_the_default_rules_for_any_other_path(self) -> None:
        completed, _ = self.scan(
            {
                "src/main/settings.txt": f"token = {FAKE_GITHUB_TOKEN}\n",
                ".gitleaks.toml": readme_gitleaks_toml(),
            }
        )

        self.assertEqual(1, completed.returncode, self.output(completed))
        self.assertIn("file=src/main/settings.txt,line=1,", completed.stdout)

    def test_a_toml_without_extend_is_refused_and_gitleaks_never_runs(self) -> None:
        # gitleaks 8.30.1 reads such a file as replacing its default rules, and the scan then
        # finds nothing: this is what the guard exists for.
        without_extend = readme_gitleaks_toml().replace("[extend]\nuseDefault = true\n", "")
        completed, _ = self.scan(
            {
                "src/main/settings.txt": f"token = {FAKE_GITHUB_TOKEN}\n",
                ".gitleaks.toml": without_extend,
            }
        )

        self.assertNotIn("useDefault", without_extend)
        self.assertEqual(1, completed.returncode, self.output(completed))
        self.assertIn("::error file=.gitleaks.toml", completed.stdout)
        self.assertNotIn("leaks", completed.stderr, "gitleaks was not started")

    def test_a_toml_that_is_not_toml_is_refused_and_gitleaks_never_runs(self) -> None:
        completed, _ = self.scan(
            {
                "src/main/settings.txt": f"token = {FAKE_GITHUB_TOKEN}\n",
                ".gitleaks.toml": "[extend\n",
            }
        )

        self.assertEqual(1, completed.returncode, self.output(completed))
        self.assertIn("is not valid TOML", completed.stdout)
        self.assertNotIn("leaks", completed.stderr, "gitleaks was not started")

    def test_a_good_toml_is_not_in_the_way_of_a_finding(self) -> None:
        completed, _ = self.scan(
            {
                "src/main/settings.txt": f"token = {FAKE_GITHUB_TOKEN}\n",
                ".gitleaks.toml": "[extend]\nuseDefault = true\n",
            }
        )

        self.assertEqual(1, completed.returncode, self.output(completed))
        self.assertIn("title=gitleaks github-pat::", completed.stdout)

    def test_a_sibling_config_is_refused_and_gitleaks_never_runs(self) -> None:
        # gitleaks 8.30.1 loads `.gitleaks.json` before `.gitleaks.toml`, so this tree would
        # be scanned with no rules at all while the guard had checked the `.toml`.
        completed, _ = self.scan(
            {
                "settings.txt": f"token = {FAKE_GITHUB_TOKEN}\n",
                ".gitleaks.toml": "[extend]\nuseDefault = true\n",
                ".gitleaks.json": 'title = "no rules"\n',
            }
        )

        self.assertEqual(1, completed.returncode, self.output(completed))
        self.assertIn("::error file=.gitleaks.json", completed.stdout)
        self.assertNotIn("leaks", completed.stderr, "gitleaks was not started")

    def test_even_without_the_guard_gitleaks_reads_the_toml_and_not_the_sibling(self) -> None:
        completed, _ = self.scan(
            {
                "settings.txt": f"token = {FAKE_GITHUB_TOKEN}\n",
                ".gitleaks.toml": "[extend]\nuseDefault = true\n",
                ".gitleaks.json": 'title = "no rules"\n',
            },
            without_guard=True,
        )

        self.assertEqual(1, completed.returncode, self.output(completed))
        self.assertIn("title=gitleaks github-pat::", completed.stdout)
        self.assertNotIn("no leaks found", self.output(completed))

    def test_a_lone_sibling_config_is_not_a_policy_and_the_default_rules_apply(self) -> None:
        # Without a `.gitleaks.toml` the step passes no `--config`, so it relies on gitleaks
        # not searching the tree for another file: a gitleaks bump that did would turn this red.
        completed, _ = self.scan(
            {"settings.txt": f"token = {FAKE_GITHUB_TOKEN}\n", ".gitleaks.json": 'title = "x"\n'}
        )

        self.assertEqual(1, completed.returncode, self.output(completed))
        self.assertIn("title=gitleaks github-pat::", completed.stdout)

    def test_a_policy_in_the_runner_environment_does_not_reach_gitleaks(self) -> None:
        completed, _ = self.scan(
            {"settings.txt": f"token = {FAKE_GITHUB_TOKEN}\n"},
            env={
                "GITLEAKS_CONFIG_TOML": 'title = "no rules"\n',
                "GITLEAKS_CONFIG": "/nonexistent/gitleaks.toml",
            },
        )

        self.assertEqual(1, completed.returncode, self.output(completed))
        self.assertIn("title=gitleaks github-pat::", completed.stdout)

    def test_a_gitleaks_allow_comment_allows_its_line_only(self) -> None:
        completed, _ = self.scan(
            {
                "allowed.txt": f"token = {FAKE_GITHUB_TOKEN}  # gitleaks:allow\n",
                "other.txt": f"token = {FAKE_GITHUB_TOKEN}\n",
            }
        )

        self.assertEqual(1, completed.returncode, self.output(completed))
        self.assertIn("file=other.txt,line=1,", completed.stdout)
        self.assertNotIn("allowed.txt", self.output(completed))

    def test_a_fingerprint_in_gitleaksignore_allows_one_finding(self) -> None:
        completed, _ = self.scan(
            {
                "settings.txt": f"token = {FAKE_GITHUB_TOKEN}\n",
                ".gitleaksignore": "settings.txt:github-pat:1\n",
            }
        )

        self.assertEqual(0, completed.returncode, self.output(completed))


class DefaultPolicyTest(unittest.TestCase):
    def test_default_policy_hash_pins_third_party(self) -> None:
        policies = read_repo_yaml(POLICY)["rules"]["unpinned-uses"]["config"]["policies"]

        self.assertEqual(
            {"*": "hash-pin", "cgf-platform/shared-workflows/*": "ref-pin"}, policies
        )

    def test_policy_moved_with_the_action(self) -> None:
        self.assertFalse((REPO_ROOT / OLD_POLICY).exists())


class WorkflowTest(unittest.TestCase):
    def test_workflow_has_no_write_permission(self) -> None:
        workflow = read(WORKFLOW)

        self.assertEqual({}, workflow["permissions"])
        self.assertEqual({"contents": "read"}, only_job(workflow)["permissions"])

    def test_workflow_is_reusable_and_only_reusable(self) -> None:
        self.assertEqual(["workflow_call"], list(trigger(read(WORKFLOW))))

    def test_inputs_are_optional_with_the_documented_types_and_defaults(self) -> None:
        inputs = trigger(read(WORKFLOW))["workflow_call"]["inputs"]

        self.assertEqual({"zizmor-config", "collect", "secret-scan"}, set(inputs))
        for name, type_, default in (
            ("zizmor-config", "string", ""),
            ("collect", "string", "default"),
            ("secret-scan", "boolean", True),
        ):
            with self.subTest(input=name):
                self.assertEqual(type_, inputs[name]["type"])
                self.assertIs(False, inputs[name]["required"])
                self.assertEqual(default, inputs[name]["default"])

    def test_one_bounded_job_checks_out_then_audits_with_the_action_by_tag(self) -> None:
        job = only_job(read(WORKFLOW))
        checkout, audit = steps(job)

        self.assertEqual(10, job["timeout-minutes"])
        self.assertRegex(checkout["uses"], r"^actions/checkout@[0-9a-f]{40}$")
        self.assertIs(False, checkout["with"]["persist-credentials"])
        self.assertRegex(audit["uses"], OWN_ACTION_BY_TAG)

    def test_inputs_reach_the_action_unchanged(self) -> None:
        audit = steps(only_job(read(WORKFLOW)))[-1]

        self.assertEqual(
            {
                "zizmor-config": "${{ inputs.zizmor-config }}",
                "collect": "${{ inputs.collect }}",
                "secret-scan": "${{ inputs.secret-scan }}",
            },
            audit["with"],
        )


class CiDogfoodTest(unittest.TestCase):
    def audit_job(self) -> dict:
        jobs = [
            job
            for job in read(CI)["jobs"].values()
            if any(step.get("uses") == LOCAL_ACTION for step in steps(job))
        ]
        self.assertEqual(1, len(jobs), "expected one job that uses the local action")
        return jobs[0]

    def test_ci_audits_with_the_local_action_after_its_own_checkout(self) -> None:
        job = self.audit_job()
        checkout, audit = steps(job)

        self.assertRegex(checkout["uses"], r"^actions/checkout@[0-9a-f]{40}$")
        self.assertIs(False, checkout["with"]["persist-credentials"])
        self.assertEqual({"collect": "all"}, audit["with"])
        self.assertEqual({"contents": "read"}, job["permissions"])

    def test_ci_keeps_no_copy_of_the_tools_or_the_old_policy_path(self) -> None:
        text = read_repo_text(".github/workflows/ci.yml")

        for needle in ("rhysd/actionlint", "zizmorcore/zizmor-action", OLD_POLICY):
            with self.subTest(needle=needle):
                self.assertNotIn(needle, text)


if __name__ == "__main__":
    unittest.main()
