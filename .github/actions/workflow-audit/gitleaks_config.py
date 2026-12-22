"""Refuse a caller's `.gitleaks.toml` that drops gitleaks' default rules.

gitleaks reads `.gitleaks.toml` at the root of the scanned tree. A file that does not extend
the default rules REPLACES them: the scan finds nothing and the job passes on a repo full of
secrets. So the audit runs this guard before gitleaks. A file is accepted when it has an
`[extend]` table with `useDefault = true`; no file at all is accepted too, the scan then runs
with the default rules. Anything else, a file that cannot be read or parsed included, fails
with an `::error file=.gitleaks.toml::` annotation.

Usage (from the root of the caller's checkout):  python3 -I gitleaks_config.py [path]

The error never repeats the content of the file: a parse error names a line and a column.
"""

from __future__ import annotations

import os
import sys
import tomllib
from pathlib import Path

CONFIG = ".gitleaks.toml"
TITLE = "gitleaks config drops the default rules"
FIX = (
    "This file replaces gitleaks' default rules, so the secret scan would find nothing. "
    "Start it with `[extend]` and `useDefault = true`, or switch the scan off with "
    "`secret-scan: false`."
)


def escape_data(text: str) -> str:
    """The message of a workflow command: `%` and line breaks must not end or split it."""
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def escape_property(text: str) -> str:
    """A property of a workflow command, which also may not hold `:` or `,`."""
    return escape_data(text).replace(":", "%3A").replace(",", "%2C")


def problem(path: Path) -> str | None:
    """Why `path` does not keep the default rules, or None when it does."""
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


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    path = Path(args[0]) if args else Path(CONFIG)
    if not os.path.lexists(path):
        return 0
    cause = problem(path)
    if cause is None:
        return 0
    print(
        f"::error file={escape_property(str(path))},title={escape_property(TITLE)}::"
        f"{escape_data(f'{path} {cause}. {FIX}')}"
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
