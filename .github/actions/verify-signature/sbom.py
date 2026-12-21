#!/usr/bin/env python3
"""The SPDX document of a verified SBOM attestation, from what `cosign verify-attestation` printed.

`cosign verify-attestation --type spdxjson` prints each attestation it verified on its own
line of stdout: a DSSE envelope whose `payload` is the base64 of an in-toto statement. For the
SBOM that service-publish and docker-publish attest, the statement's `predicate` is the SPDX
document. A release attaches that document, so that it is the SBOM of the digest that was
verified and not a file from a run that may have expired.

cosign has already checked the signature, the identity and the predicate type; this reads
the result. It is not a second verification, and it takes the first attestation that holds
an SPDX document (`spdxVersion: SPDX-...`): an attestation that does not is skipped, and
when none holds one the command fails and writes nothing.

`spdx_document` is pure. `main` is the command line that the action calls: it takes its
inputs from the environment and writes the document only once it has found one.

Inputs (environment):
  ATTESTATIONS_FILE  the file holding what `cosign verify-attestation` printed
  SBOM_OUTPUT        the file to write the SPDX document to, as JSON
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import sys
from collections.abc import Mapping
from pathlib import Path

SPDX_VERSION_PREFIX = "SPDX-"


def spdx_document(output: str) -> dict:
    """The SPDX document in the first attestation of `output` that holds one.

    Raises ValueError, naming what was wrong with each line, when `output` is empty or none
    of its lines is an envelope of an in-toto statement whose predicate is an SPDX document.
    """
    problems: list[str] = []
    for number, line in enumerate(output.splitlines(), 1):
        if not line.strip():
            continue
        try:
            return predicate_of(line)
        except ValueError as error:
            problems.append(f"line {number}: {error}")
    if not problems:
        raise ValueError("cosign printed no attestation")
    raise ValueError("no attestation holds an SPDX document: " + "; ".join(problems))


def predicate_of(line: str) -> dict:
    """The SPDX document that the DSSE envelope on `line` carries; ValueError when it carries none."""
    envelope = json_object(line, "the line")
    payload = envelope.get("payload")
    if not isinstance(payload, str):
        raise ValueError("the envelope has no payload text")
    try:
        statement_text = base64.b64decode(payload, validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError) as error:
        raise ValueError(f"the payload is not base64 of UTF-8 text ({error})") from error
    statement = json_object(statement_text, "the payload")
    predicate = statement.get("predicate")
    if not isinstance(predicate, dict):
        raise ValueError("the statement has no predicate object")
    version = predicate.get("spdxVersion")
    if not isinstance(version, str) or not version.startswith(SPDX_VERSION_PREFIX):
        raise ValueError(f"the predicate is not an SPDX document (spdxVersion is {version!r})")
    return predicate


def json_object(text: str, what: str) -> dict:
    try:
        parsed = json.loads(text)
    except ValueError as error:
        raise ValueError(f"{what} is not JSON ({error})") from error
    if not isinstance(parsed, dict):
        raise ValueError(f"{what} is not an object")
    return parsed


def fail(message: str) -> int:
    print(f"::error title=SBOM attestation::{message}")
    return 1


def main(environ: Mapping[str, str] = os.environ) -> int:
    missing = [name for name in ("ATTESTATIONS_FILE", "SBOM_OUTPUT") if not environ.get(name)]
    if missing:
        return fail(f"{' and '.join(missing)} not provided to the SBOM reader.")
    attestations, output = Path(environ["ATTESTATIONS_FILE"]), Path(environ["SBOM_OUTPUT"])
    try:
        document = spdx_document(attestations.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as error:
        return fail(f"cannot read the attestations in {attestations}: {error}")
    except ValueError as error:
        return fail(str(error))
    try:
        output.write_text(json.dumps(document, ensure_ascii=False) + "\n", encoding="utf-8")
    except OSError as error:
        return fail(f"cannot write the SBOM to {output}: {error}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
