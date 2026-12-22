"""Behavioural tests for image-facts: it reports the Java runtime the buildpack installed.

The fixtures under tests/fixtures are the labels of the image's config, as the registry
serves them, and nothing else is kept from the config:
- batio-api-main-jre-labels.json comes from ghcr.io/cgf-dsi/batio-api:main, a Spring Boot
  service built by the Paketo builder-noble-java-tiny. The Java runtime is no longer in the
  `bom` of `io.buildpacks.build.metadata` (the key is gone); it is a layer of the
  jvm-vendors buildpack in `io.buildpacks.lifecycle.metadata`, named after the dependency
  (`jre-bellsoft-liberica`). The two labels are kept, trimmed to what describe.py reads:
  the buildpack list, and for each layer its name and, when it has one, its dependency's
  id, name and version.
- batio-api-main-jdk-labels.json is that file with three strings edited, in the lifecycle
  label only: the layer `jre-bellsoft-liberica` renamed `jdk-bellsoft-liberica`, and its
  dependency's `id` and `name` (`... JRE` to `... JDK`) to match. It is not an observed
  JDK image; it is the smallest edit that makes the observed layout say JDK.

The tests run describe.main() with `docker` answering from a fixture, and read the
summary it writes.

Run from the repo root:  python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURES = REPO_ROOT / "tests/fixtures"
DESCRIBE_PATH = REPO_ROOT / ".github/actions/image-facts/describe.py"
_spec = importlib.util.spec_from_file_location("describe", DESCRIBE_PATH)
describe = importlib.util.module_from_spec(_spec)
sys.modules["describe"] = describe
_spec.loader.exec_module(describe)

IMAGE = "ghcr.io/cgf-dsi/batio-api:main"
JRE_FIXTURE = "batio-api-main-jre-labels.json"
JDK_FIXTURE = "batio-api-main-jdk-labels.json"
LIFECYCLE_LABEL = "io.buildpacks.lifecycle.metadata"
BUILD_LABEL = "io.buildpacks.build.metadata"
LABEL_IN_FORMAT = re.compile(r'index \.Config\.Labels "([^"]+)"')


def labels_of(fixture: str) -> dict[str, str]:
    return json.loads((FIXTURES / fixture).read_text(encoding="utf-8"))["config"]["Labels"]


def run_describe(labels: dict[str, str]) -> str:
    """The summary describe.main() writes for an image carrying these labels."""

    def fake_docker(*args: str) -> str | None:
        fmt = args[args.index("--format") + 1]
        asked = LABEL_IN_FORMAT.search(fmt)
        if asked:
            return labels.get(asked.group(1)) or None
        return "104857600\tlinux/amd64\t1002:1001"

    with tempfile.TemporaryDirectory() as tmp:
        summary = Path(tmp) / "summary.md"
        env = {"IMAGE_REF": IMAGE, "GITHUB_STEP_SUMMARY": str(summary)}
        with mock.patch.dict(os.environ, env), mock.patch.object(describe, "docker", fake_docker):
            with contextlib.redirect_stdout(io.StringIO()):
                status = describe.main()
        assert status == 0, f"describe.main() returned {status}"
        return summary.read_text(encoding="utf-8")


def runtime_rows(summary: str) -> list[str]:
    return [line for line in summary.splitlines() if line.startswith("| Java runtime")]


class JavaRuntimeTest(unittest.TestCase):
    def test_jre_detected_from_current_paketo_metadata(self) -> None:
        summary = run_describe(labels_of(JRE_FIXTURE))

        self.assertEqual(["| Java runtime | **JRE** 25.0.5+1.5 |"], runtime_rows(summary))

    def test_jdk_detected(self) -> None:
        summary = run_describe(labels_of(JDK_FIXTURE))

        self.assertEqual(["| Java runtime | **JDK** 25.0.5+1.5 |"], runtime_rows(summary))

    def test_the_fixtures_differ_only_in_the_runtime_layer(self) -> None:
        jre, jdk = labels_of(JRE_FIXTURE), labels_of(JDK_FIXTURE)

        self.assertEqual(jre[BUILD_LABEL], jdk[BUILD_LABEL])
        self.assertNotEqual(jre[LIFECYCLE_LABEL], jdk[LIFECYCLE_LABEL])
        self.assertEqual(
            jre[LIFECYCLE_LABEL].replace("jre-bellsoft-liberica", "jdk-bellsoft-liberica")
            .replace("Liberica JRE", "Liberica JDK"),
            jdk[LIFECYCLE_LABEL],
        )

    def test_a_layer_that_is_not_a_runtime_is_not_reported_as_one(self) -> None:
        lifecycle = {
            "buildpacks": [
                {
                    "key": "paketo-buildpacks/spring-boot",
                    "version": "5.42.2",
                    "layers": {
                        "helper": {},
                        "java-security-properties": {},
                        "jrebel": {"data": {"dependency": {"version": "1"}}},
                        "spring-cloud-bindings": {
                            "data": {"dependency": {"id": "spring-cloud-bindings", "version": "2"}}
                        },
                    },
                }
            ]
        }

        summary = run_describe({LIFECYCLE_LABEL: json.dumps(lifecycle)})

        self.assertEqual([], runtime_rows(summary))

    def test_an_image_without_buildpack_labels_reports_no_runtime(self) -> None:
        summary = run_describe({})

        self.assertEqual([], runtime_rows(summary))
        self.assertIn("| Platform | linux/amd64 |", summary)

    def test_labels_that_are_not_the_expected_json_never_fail_the_build(self) -> None:
        for text in ("not json", "[]", '"a string"', '{"buildpacks": "none"}',
                     '{"buildpacks": [1, {"layers": []}, {"layers": {"jre-x": 3}}]}'):
            with self.subTest(label=text):
                summary = run_describe({LIFECYCLE_LABEL: text, BUILD_LABEL: text})

                self.assertIn("| Platform | linux/amd64 |", summary)


class BuildpackListTest(unittest.TestCase):
    def test_buildpacks_are_listed_from_the_build_metadata(self) -> None:
        summary = run_describe(labels_of(JRE_FIXTURE))

        self.assertIn("- `paketo-buildpacks/jvm-vendors 1.3.0`", summary)
        self.assertIn("- `paketo-buildpacks/image-labels 4.14.9`", summary)


if __name__ == "__main__":
    unittest.main()
