"""Reading the repo's workflows, actions and policy files as parsed YAML, for the tests.

They are parsed with Ruby's standard YAML library (Psych, on libyaml). Python's standard
library has no YAML parser, CI runs the tests on the runner's bare Python, and the GitHub
runner image ships Ruby. Without `ruby` the tests fail; they never skip.
"""

from __future__ import annotations

import functools
import json
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = REPO_ROOT / ".github/workflows"
YAML_TO_JSON = "print JSON.generate(YAML.safe_load(STDIN.read, aliases: true))"


def parse_yaml(text: str) -> object:
    try:
        completed = subprocess.run(
            ["ruby", "-ryaml", "-rjson", "-e", YAML_TO_JSON],
            input=text,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except FileNotFoundError:
        raise RuntimeError(
            "These tests need Ruby on PATH: they parse the workflows with Ruby's standard "
            "YAML library (Psych), because Python's standard library has no YAML parser and "
            "CI runs them on the runner's bare Python. The GitHub runner image ships Ruby; "
            "install it locally to run them. They fail rather than skip without it."
        ) from None
    if completed.returncode != 0:
        raise ValueError(f"not valid YAML: {completed.stderr.strip()}")
    return json.loads(completed.stdout)


def read_repo_text(path: str) -> str:
    """The text of a file given by its path from the repo root."""
    return (REPO_ROOT / path).read_text(encoding="utf-8")


@functools.cache
def _parsed(path: str) -> str:
    return json.dumps(parse_yaml(read_repo_text(path)))


def read_repo_yaml(path: str) -> dict:
    """The parsed YAML file; a fresh copy each time, so a test can edit it freely."""
    return json.loads(_parsed(path))


def read_text(name: str) -> str:
    return read_repo_text(f".github/workflows/{name}")


def read(name: str) -> dict:
    """The parsed workflow, by file name."""
    return read_repo_yaml(f".github/workflows/{name}")
