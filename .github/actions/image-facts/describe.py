#!/usr/bin/env python3
"""Describe a built OCI image in the run summary.

Exists because the pipeline used to *assert* things about its images that were
not true: seven `-PBP_*` flags never reached the buildpack, so releases shipped a
full JDK under a step named "JRE" for months with nothing to contradict it.

Reads the buildpack metadata labels, which are authoritative about the runtime
the buildpack actually installed -- unlike running `java -version`, which depends
on the launcher being on PATH. The runtime is a layer of the JVM vendor buildpack,
named after its dependency (`jre-bellsoft-liberica`, `jdk-...`), in the lifecycle
metadata label; the build metadata label no longer carries a `bom`, which is where
this used to look.

Never fails the build. A diagnostic that can break a good release is worse than
no diagnostic.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys

BUILD_METADATA_LABEL = "io.buildpacks.build.metadata"
LIFECYCLE_METADATA_LABEL = "io.buildpacks.lifecycle.metadata"
# Paketo installs one of these; which one is the JDK-vs-JRE answer.
RUNTIME_LAYER_NAME = re.compile(r"(jdk|jre)(?:-|$)")


def docker(*args: str) -> str | None:
    try:
        out = subprocess.run(
            ("docker", *args), capture_output=True, text=True, timeout=120, check=True
        )
    except (subprocess.SubprocessError, OSError):
        return None
    return out.stdout.strip() or None


def label_json(image: str, label: str) -> dict:
    """A label holding a JSON object; empty when absent, not JSON, or not an object."""
    raw = docker(
        "image", "inspect", image,
        "--format", f'{{{{index .Config.Labels "{label}"}}}}',
    )
    try:
        parsed = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def objects(value: object) -> list[dict]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def java_runtimes(lifecycle_metadata: dict) -> list[str]:
    """`**JRE** 25.0.5+1.5` for each JDK or JRE layer a buildpack of the image installed."""
    runtimes = []
    for buildpack in objects(lifecycle_metadata.get("buildpacks")):
        layers = buildpack.get("layers")
        for name, layer in (layers.items() if isinstance(layers, dict) else ()):
            kind = RUNTIME_LAYER_NAME.match(name)
            if kind is None or not isinstance(layer, dict):
                continue
            data = layer.get("data")
            dependency = data.get("dependency") if isinstance(data, dict) else None
            version = dependency.get("version", "") if isinstance(dependency, dict) else ""
            runtimes.append(f"**{kind.group(1).upper()}** {version}".strip())
    return runtimes


def human_bytes(raw: str) -> str:
    try:
        size = int(raw)
    except ValueError:
        return raw
    for unit in ("B", "KiB", "MiB", "GiB"):
        if size < 1024 or unit == "GiB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return raw


def main() -> int:
    image = os.environ.get("IMAGE_REF")
    if not image:
        print("IMAGE_REF not set; nothing to describe", file=sys.stderr)
        return 0

    rows: list[tuple[str, str]] = []

    basics = docker(
        "image", "inspect", image,
        "--format", "{{.Size}}\t{{.Os}}/{{.Architecture}}\t{{.Config.User}}",
    )
    if basics:
        size, platform, user = (basics.split("\t") + ["", "", ""])[:3]
        rows.append(("Size", human_bytes(size)))
        rows.append(("Platform", platform or "unknown"))
        rows.append(("Runs as", user or "root (!)"))

    for runtime in java_runtimes(label_json(image, LIFECYCLE_METADATA_LABEL)):
        rows.append(("Java runtime", runtime))

    build_metadata = label_json(image, BUILD_METADATA_LABEL)
    buildpacks = [
        f"{bp.get('id', '?')} {bp.get('version', '')}".strip()
        for bp in objects(build_metadata.get("buildpacks"))
    ]

    lines = ["### Image", "", f"`{image}`", ""]
    if rows:
        lines += ["| Property | Value |", "|---|---|"]
        lines += [f"| {k} | {v} |" for k, v in rows]
        lines.append("")
    else:
        lines += ["_Could not inspect the image._", ""]

    if buildpacks:
        lines += ["<details><summary>Buildpacks</summary>", ""]
        lines += [f"- `{bp}`" for bp in buildpacks]
        lines += ["", "</details>", ""]

    rendered = "\n".join(lines)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(rendered + "\n")
    print(rendered)
    return 0


if __name__ == "__main__":
    sys.exit(main())
