"""Tests for sbom.py: the SPDX document of a verified attestation, as `cosign verify-attestation` prints it.

`cosign verify-attestation` verifies the attestations of an image digest and prints each
verified one on its own line of stdout: a DSSE envelope whose `payload` is the base64 of an
in-toto statement, and the statement's `predicate` is what was attested. For the SBOM that
`service-publish` and `docker-publish` attest (`--type spdxjson`) the predicate is the SPDX
document itself. The release attaches that document, so it is read from the attestation that
was verified, not from a run that may have expired. What is pinned here:
- the document is the predicate of the first attestation that decodes, whatever precedes it;
- an output with no attestation, or none that carries an SPDX document, is refused, and so is
  each way in which a line can fail to be an envelope of an in-toto statement with one;
- the command line writes the document only when it found one, and says what was refused.

Run from the repo root:  python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import base64
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT_PATH = Path(__file__).resolve().parents[1] / ".github/actions/verify-signature/sbom.py"
_spec = importlib.util.spec_from_file_location("sbom", SCRIPT_PATH)
sbom = importlib.util.module_from_spec(_spec)
sys.modules["sbom"] = sbom
_spec.loader.exec_module(sbom)

DOCUMENT = {
    "spdxVersion": "SPDX-2.3",
    "SPDXID": "SPDXRef-DOCUMENT",
    "name": "ghcr.io/cgf-dsi/batio-api",
    "packages": [{"name": "spring-core", "versionInfo": "7.0.1"}],
}
OTHER_DOCUMENT = {**DOCUMENT, "name": "another"}


def statement(predicate: object, predicate_type: str = "https://spdx.dev/Document") -> dict:
    return {
        "_type": "https://in-toto.io/Statement/v0.1",
        "predicateType": predicate_type,
        "subject": [{"name": "ghcr.io/cgf-dsi/batio-api", "digest": {"sha256": "a" * 64}}],
        "predicate": predicate,
    }


def envelope(payload: object) -> str:
    """One line of what cosign prints: a DSSE envelope around `payload` (a dict, or raw text)."""
    text = payload if isinstance(payload, str) else json.dumps(payload)
    return json.dumps(
        {
            "payloadType": "application/vnd.in-toto+json",
            "payload": base64.b64encode(text.encode("utf-8")).decode("ascii"),
            "signatures": [{"keyid": "", "sig": "MEUCIQ=="}],
        }
    )


def attestation(document: object = DOCUMENT) -> str:
    return envelope(statement(document))


class SpdxDocumentTest(unittest.TestCase):
    def test_the_document_is_the_predicate_of_the_attestation(self) -> None:
        self.assertEqual(DOCUMENT, sbom.spdx_document(attestation() + "\n"))

    def test_the_first_attestation_that_decodes_is_the_one_used(self) -> None:
        output = "\n".join([attestation(OTHER_DOCUMENT), attestation(DOCUMENT)]) + "\n"

        self.assertEqual(OTHER_DOCUMENT, sbom.spdx_document(output))

    def test_a_line_that_is_not_an_spdx_attestation_does_not_hide_one_after_it(self) -> None:
        output = "\n".join(["not json", envelope(statement({"bomFormat": "CycloneDX"})), attestation()])

        self.assertEqual(DOCUMENT, sbom.spdx_document(output))

    def test_blank_lines_and_missing_final_newline_are_fine(self) -> None:
        self.assertEqual(DOCUMENT, sbom.spdx_document("\n\n" + attestation() + "\n\n"))
        self.assertEqual(DOCUMENT, sbom.spdx_document(attestation()))

    def test_the_document_comes_back_whole(self) -> None:
        # Fields the policy knows nothing about must not be dropped on the way.
        document = {**DOCUMENT, "relationships": [{"spdxElementId": "a", "relatedSpdxElement": "b"}]}

        self.assertEqual(document, sbom.spdx_document(attestation(document)))

    def test_what_is_refused_names_why_and_returns_nothing(self) -> None:
        cases = {
            "no output at all": ("", r"printed no attestation"),
            "only blank lines": ("\n \n", r"printed no attestation"),
            "a line that is not JSON": ("verification failed", r"not JSON"),
            "JSON that is not an object": ("[1, 2]", r"not an object"),
            "an envelope without a payload": (json.dumps({"payloadType": "x"}), r"no payload"),
            "a payload that is not text": (json.dumps({"payload": 5}), r"no payload"),
            "a payload that is not base64": (json.dumps({"payload": "***"}), r"not base64"),
            "a payload that is not JSON": (envelope("not a statement"), r"not JSON"),
            "a payload that is not an object": (envelope("[1]"), r"not an object"),
            "a statement without a predicate": (envelope({"predicateType": "x"}), r"no predicate"),
            "a predicate that is not an object": (envelope(statement("an spdx text")), r"no predicate"),
            "a predicate that is no SPDX document": (envelope(statement({"bomFormat": "CycloneDX"})), r"not an SPDX"),
            "a version that is not SPDX": (envelope(statement({"spdxVersion": "2.3"})), r"not an SPDX"),
            "a version that is not text": (envelope(statement({"spdxVersion": 2.3})), r"not an SPDX"),
        }
        for case, (output, why) in cases.items():
            with self.subTest(case):
                with self.assertRaisesRegex(ValueError, why):
                    sbom.spdx_document(output)

    def test_every_refused_line_is_named_when_nothing_decodes(self) -> None:
        output = "\n".join(["not json", envelope(statement({"bomFormat": "CycloneDX"}))])

        with self.assertRaisesRegex(ValueError, r"line 1: .*not JSON.*line 2: .*not an SPDX"):
            sbom.spdx_document(output)


class CommandLineTest(unittest.TestCase):
    """The command line the action calls: files from the environment, the document out."""

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.attestations = self.directory / "attestations"
        self.output = self.directory / "sbom.spdx.json"

    def run_cli(self, **env: str) -> subprocess.CompletedProcess:
        full_env = {
            "PATH": os.environ["PATH"],
            "ATTESTATIONS_FILE": str(self.attestations),
            "SBOM_OUTPUT": str(self.output),
            **env,
        }
        return subprocess.run(
            [sys.executable, "-I", str(SCRIPT_PATH)],
            env=full_env, capture_output=True, text=True, timeout=60, check=False,
        )

    def test_the_document_is_written_as_json_and_nothing_is_said(self) -> None:
        self.attestations.write_text(attestation() + "\n", encoding="utf-8")

        done = self.run_cli()

        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        self.assertEqual(DOCUMENT, json.loads(self.output.read_text(encoding="utf-8")))
        self.assertEqual("", done.stdout)
        self.assertEqual("", done.stderr)

    def test_a_document_with_non_ascii_text_is_written_as_utf8(self) -> None:
        document = {**DOCUMENT, "name": "bâtiment"}
        self.attestations.write_text(attestation(document), encoding="utf-8")

        done = self.run_cli()

        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        self.assertEqual(document, json.loads(self.output.read_bytes().decode("utf-8")))

    def test_what_is_refused_writes_nothing_and_is_reported_as_an_error(self) -> None:
        self.attestations.write_text("verification failed\n", encoding="utf-8")

        done = self.run_cli()

        self.assertEqual(1, done.returncode)
        self.assertRegex(done.stdout, r"^::error title=SBOM attestation::.*not JSON")
        self.assertFalse(self.output.exists())

    def test_a_missing_attestations_file_is_refused(self) -> None:
        done = self.run_cli()

        self.assertEqual(1, done.returncode)
        self.assertRegex(done.stdout, r"::error title=SBOM attestation::.*attestations")
        self.assertFalse(self.output.exists())

    def test_an_output_in_a_directory_that_does_not_exist_is_refused(self) -> None:
        self.attestations.write_text(attestation(), encoding="utf-8")

        done = self.run_cli(SBOM_OUTPUT=str(self.directory / "missing" / "sbom.spdx.json"))

        self.assertEqual(1, done.returncode)
        self.assertRegex(done.stdout, r"::error title=SBOM attestation::")

    def test_an_input_that_is_missing_is_refused(self) -> None:
        self.attestations.write_text(attestation(), encoding="utf-8")
        for variable in ("ATTESTATIONS_FILE", "SBOM_OUTPUT"):
            with self.subTest(variable):
                env = {"PATH": os.environ["PATH"], "ATTESTATIONS_FILE": str(self.attestations),
                       "SBOM_OUTPUT": str(self.output)}
                del env[variable]

                done = subprocess.run(
                    [sys.executable, "-I", str(SCRIPT_PATH)],
                    env=env, capture_output=True, text=True, timeout=60, check=False,
                )

                self.assertEqual(1, done.returncode)
                self.assertRegex(done.stdout, r"::error title=SBOM attestation::.*" + variable)
                self.assertFalse(self.output.exists())


if __name__ == "__main__":
    unittest.main()
