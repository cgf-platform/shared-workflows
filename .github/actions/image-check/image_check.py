#!/usr/bin/env python3
"""Run the app's own image check script, confined to the app's checkout.

docker-publish lets the calling repository name a script that checks the built image
before it is scanned and pushed (its user, routes, headers). The path comes from the
caller's workflow, so it is resolved here before anything runs: it must be relative,
and once `..` and symlinks are followed it must stay inside $GITHUB_WORKSPACE. An
absolute path, an escape, or a missing or non-executable file fails the step with an
error naming the path, and nothing is run.

The script runs from the workspace root with IMAGE set to the local image reference,
which is also its first argument. Its exit code is the step's.
"""

from __future__ import annotations

import os
import subprocess
import sys


class ImageCheckError(Exception):
    pass


def resolve_script(path: str, workspace: str) -> str:
    """The real path of the script, or ImageCheckError if it may not be run."""
    if not workspace:
        raise ImageCheckError("GITHUB_WORKSPACE is not set")
    if not path:
        raise ImageCheckError("no image-check path was given")
    if os.path.isabs(path):
        raise ImageCheckError(
            f"image-check '{path}' is absolute; give a path relative to the repository root"
        )
    root = os.path.realpath(workspace)
    resolved = os.path.realpath(os.path.join(root, path))
    if os.path.commonpath([root, resolved]) != root:
        raise ImageCheckError(
            f"image-check '{path}' resolves to {resolved}, outside the repository checkout"
        )
    if not os.path.isfile(resolved):
        raise ImageCheckError(f"image-check '{path}' is not a file in the repository")
    if not os.access(resolved, os.X_OK):
        raise ImageCheckError(
            f"image-check '{path}' is not executable; commit it with its executable bit "
            "(git update-index --chmod=+x)"
        )
    return resolved


def main() -> int:
    path = os.environ.get("IMAGE_CHECK", "")
    image_ref = os.environ.get("IMAGE_REF", "")
    workspace = os.environ.get("GITHUB_WORKSPACE", "")
    try:
        if not image_ref:
            raise ImageCheckError("no image reference to check")
        script = resolve_script(path, workspace)
    except ImageCheckError as exc:
        print(f"::error title=Image check rejected::{exc}")
        return 1

    print(f"Running {path} against {image_ref}", flush=True)
    try:
        completed = subprocess.run(
            [script, image_ref],
            cwd=os.path.realpath(workspace),
            env={**os.environ, "IMAGE": image_ref},
            check=False,
        )
    except OSError as exc:
        print(f"::error title=Image check failed::{path} could not be run: {exc}")
        return 1
    if completed.returncode != 0:
        print(f"::error title=Image check failed::{path} exited {completed.returncode} for {image_ref}.")
        return completed.returncode if completed.returncode > 0 else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
