"""Refuse a caller's `.gitleaks.toml` that drops gitleaks' default rules.

gitleaks reads `.gitleaks.toml` at the root of the scanned tree. A file that does not extend
the default rules REPLACES them: the scan finds nothing and the job passes on a repo full of
secrets. So the audit runs this guard before gitleaks. A file is accepted when it has an
`[extend]` table with `useDefault = true`; no file at all is accepted too, the scan then runs
with the default rules. Anything else, a file that cannot be read or parsed included, fails
with an `::error file=.gitleaks.toml::` annotation.

A second config file beside `.gitleaks.toml` (`.gitleaks.json` and the other extensions of
gitleaks' config loader) is refused too. With a `.gitleaks.toml` in the tree, the loader walks
its extensions in its own order and `.json` comes before `.toml`, so the file checked here
need not be the one that applies. The audit also passes `--config` to gitleaks, which makes
the loader's order moot; this keeps the two files from being mistaken for each other.

Usage (from the root of the caller's checkout):  python3 -I gitleaks_config.py [path]

The error never repeats the content of the file: a parse error names a line and a column.
`tomllib` (Python 3.11+) is imported only when there is a file to parse, so a repo without a
`.gitleaks.toml` needs no particular Python.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

CONFIG = ".gitleaks.toml"
TITLE = "gitleaks config drops the default rules"
FIX = (
    "This file replaces gitleaks' default rules, so the secret scan would find nothing. "
    "Start it with `[extend]` and `useDefault = true`, or switch the scan off with "
    "`secret-scan: false`."
)


# The extensions viper, gitleaks' config loader, searches for a config named `.gitleaks`.
SIBLING_EXTENSIONS = (
    "json", "yaml", "yml", "hcl", "tfvars", "properties", "props", "prop", "dotenv", "env", "ini",
)
SIBLINGS = tuple(f".gitleaks.{extension}" for extension in SIBLING_EXTENSIONS)


def escape_data(text: str) -> str:
    """The message of a workflow command: `%` and line breaks must not end or split it."""
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def escape_property(text: str) -> str:
    """A property of a workflow command, which also may not hold `:` or `,`."""
    return escape_data(text).replace(":", "%3A").replace(",", "%2C")


def problem(path: Path) -> str | None:
    """Why `path` does not keep the default rules, or None when it does."""
    import tomllib  # here and not at the top: see the module docstring

    try:
        config = tomllib.loads(path.read_bytes().decode("utf-8"))
    except OSError as error:
        return f"cannot be read ({error.strerror or type(error).__name__})"
    except UnicodeDecodeError:
        return "is not valid UTF-8"
    except tomllib.TOMLDecodeError as error:
        return f"is not valid TOML ({error})"
    extend = config.get("extend")
    if not isinstance(extend, dict):
        return "has no [extend] table"
    if extend.get("useDefault") is not True:
        return "[extend] does not set `useDefault = true`"
    return None


def annotation(path: Path, title: str, message: str) -> str:
    return (
        f"::error file={escape_property(str(path))},title={escape_property(title)}::"
        f"{escape_data(message)}"
    )


def sibling_problem(path: Path, sibling: Path) -> str:
    return (
        f"{sibling.name} sits beside {path.name}: gitleaks' config loader reads one of the two "
        f"and may read this one, so the policy would not be the file that was checked. "
        f"Please remove it, and put its rules in {path.name}."
    )


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    path = Path(args[0]) if args else Path(CONFIG)
    if not os.path.lexists(path):
        # No `.gitleaks.toml`: gitleaks does not search the tree for any other config.
        return 0
    failed = False
    cause = problem(path)
    if cause is not None:
        print(annotation(path, TITLE, f"{path} {cause}. {FIX}"))
        failed = True
    for name in SIBLINGS:
        sibling = path.with_name(name)
        if os.path.lexists(sibling):
            print(annotation(sibling, "second gitleaks config", sibling_problem(path, sibling)))
            failed = True
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
