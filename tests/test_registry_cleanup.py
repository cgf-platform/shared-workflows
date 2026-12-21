"""Behavioural tests for registry-cleanup: old main-* images go, anything that may deploy stays.

Run from the repo root:  python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import itertools
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

SCRIPT_PATH = (
    Path(__file__).resolve().parents[1] / ".github/actions/registry-cleanup/cleanup.py"
)
_spec = importlib.util.spec_from_file_location("cleanup", SCRIPT_PATH)
cleanup = importlib.util.module_from_spec(_spec)
sys.modules["cleanup"] = cleanup
_spec.loader.exec_module(cleanup)

NOW = datetime(2026, 12, 15, 3, 0, tzinfo=timezone.utc)
ORG = "cgf-dsi"
REPO = "cgf-dsi/batio-api"
PACKAGE = "batio-api"
VERSIONS = f"orgs/{ORG}/packages/container/{PACKAGE}/versions"


def digest(n: int) -> str:
    return f"sha256:{n:064x}"


def sha(n: int) -> str:
    return f"{n:040x}"


def signature_tag(n: int, suffix: str = "") -> str:
    """The tag cosign gives on GHCR to the signatures of image `n`: its digest with `:` as `-`."""
    return digest(n).replace(":", "-") + suffix


def stamp(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def version(
    n: int, tags: list[str], age_days: float, *, now: datetime = NOW, created_days: float | None = None
) -> dict:
    """Package version `n`, last updated `age_days` ago (created then too, unless told)."""
    created = created_days if created_days is not None else age_days
    return {
        "id": 1000 + n,
        "name": digest(n),
        "created_at": stamp(now - timedelta(days=created)),
        "updated_at": stamp(now - timedelta(days=age_days)),
        "metadata": {"package_type": "container", "container": {"tags": tags}},
    }


def names(versions: list[dict]) -> list[str]:
    return [v["name"] for v in versions]


class SelectDeletionsTest(unittest.TestCase):
    def test_main_image_older_than_max_age_is_deleted(self) -> None:
        old = version(1, [f"main-{sha(1)}"], 31)

        self.assertEqual([old], cleanup.select_deletions([old], set(), NOW))

    def test_main_image_younger_than_max_age_is_kept(self) -> None:
        young = version(1, [f"main-{sha(1)}"], 29)

        self.assertEqual([], cleanup.select_deletions([young], set(), NOW))

    def test_version_tagged_v_is_kept_whatever_its_age(self) -> None:
        cases = {
            "release only": version(1, ["v1.2.3"], 400),
            "release of a main image": version(2, [f"main-{sha(2)}", "v1.2.3"], 400),
        }
        for name, release in cases.items():
            with self.subTest(name):
                self.assertEqual([], cleanup.select_deletions([release], set(), NOW))

    def test_version_whose_digest_is_protected_is_kept(self) -> None:
        healthy = version(1, [f"main-{sha(1)}"], 90)

        self.assertEqual([], cleanup.select_deletions([healthy], {digest(1)}, NOW))

    def test_untagged_version_older_than_max_age_is_deleted(self) -> None:
        orphan = version(1, [], 31)

        self.assertEqual([orphan], cleanup.select_deletions([orphan], set(), NOW))

    def test_version_with_any_tag_but_main_star_is_kept(self) -> None:
        # `main` is the alias the image updater follows; the rest are not this job's.
        for tag in ("main", "latest", "1.2.3", "sha-abc1234", "pr-12"):
            with self.subTest(tag=tag):
                tagged = version(1, [f"main-{sha(1)}", tag], 90)

                self.assertEqual([], cleanup.select_deletions([tagged], set(), NOW))

    def test_version_whose_tags_github_did_not_report_is_kept(self) -> None:
        unknown = version(1, [], 90)
        del unknown["metadata"]

        self.assertEqual([], cleanup.select_deletions([unknown], set(), NOW))

    def test_exactly_max_age_is_kept(self) -> None:
        boundary = version(1, [f"main-{sha(1)}"], 30)

        self.assertEqual([], cleanup.select_deletions([boundary], set(), NOW))

    def test_age_counts_from_the_last_update(self) -> None:
        # An identical image re-tagged by a newer commit is as young as that commit.
        retagged = version(1, [f"main-{sha(1)}", f"main-{sha(2)}"], 2, created_days=90)

        self.assertEqual([], cleanup.select_deletions([retagged], set(), NOW))

    def test_max_age_days_is_honoured(self) -> None:
        week_old = version(1, [f"main-{sha(1)}"], 8)

        self.assertEqual([week_old], cleanup.select_deletions([week_old], set(), NOW, max_age_days=7))
        self.assertEqual([], cleanup.select_deletions([week_old], set(), NOW, max_age_days=10))

    def test_mixed_package_keeps_order_and_selects_only_the_disposable(self) -> None:
        versions = [
            version(1, [f"main-{sha(1)}", "main"], 40),
            version(2, [f"main-{sha(2)}"], 45),
            version(3, ["v2.0.0", f"main-{sha(3)}"], 50),
            version(4, [], 60),
            version(5, [f"main-{sha(5)}"], 3),
            version(6, [f"main-{sha(6)}"], 70),
        ]

        selected = cleanup.select_deletions(versions, {digest(6)}, NOW)

        self.assertEqual([digest(2), digest(4)], names(selected))

    # -- signatures follow their image -------------------------------------------------

    def test_signature_of_a_kept_image_is_kept(self) -> None:
        cases = {
            "image protected": (version(1, [f"main-{sha(1)}"], 90), {digest(1)}),
            "image young": (version(1, [f"main-{sha(1)}"], 5), set()),
        }
        for name, (image, protected) in cases.items():
            with self.subTest(name):
                signature = version(2, [signature_tag(1)], 90)

                self.assertEqual([], cleanup.select_deletions([image, signature], protected, NOW))

    def test_signature_of_a_deleted_image_is_deleted(self) -> None:
        # Whichever comes first in the listing: the signature is newer, so GHCR lists it first.
        image, signature = version(1, [f"main-{sha(1)}"], 90), version(2, [signature_tag(1)], 90)
        for name, listing in {"image first": [image, signature], "signature first": [signature, image]}.items():
            with self.subTest(name):
                selected = cleanup.select_deletions(listing, set(), NOW)

                self.assertEqual(names(listing), names(selected))

    def test_signature_whose_subject_is_gone_is_deleted(self) -> None:
        orphan_signature = version(1, [signature_tag(9)], 90)

        self.assertEqual([orphan_signature], cleanup.select_deletions([orphan_signature], set(), NOW))

    def test_legacy_sig_and_att_tags_follow_their_subject(self) -> None:
        for suffix in (".sig", ".att", ".sbom"):
            with self.subTest(suffix):
                signature = version(2, [signature_tag(1, suffix)], 90)
                deleted_image = version(1, [f"main-{sha(1)}"], 90)
                kept_image = version(1, [f"main-{sha(1)}"], 5)

                self.assertEqual([deleted_image, signature], cleanup.select_deletions([deleted_image, signature], set(), NOW))
                self.assertEqual([], cleanup.select_deletions([kept_image, signature], set(), NOW))
                self.assertEqual([signature], cleanup.select_deletions([signature], set(), NOW))

    def test_signature_of_a_release_is_kept(self) -> None:
        cases = {
            "release only": version(1, ["v1.2.3"], 400),
            "release of a main image": version(1, [f"main-{sha(1)}", "v1.2.3"], 400),
        }
        for name, release in cases.items():
            with self.subTest(name):
                signature = version(2, [signature_tag(1)], 400)

                self.assertEqual([], cleanup.select_deletions([release, signature], set(), NOW))

    def test_young_signature_of_a_deleted_image_waits(self) -> None:
        image, signature = version(1, [f"main-{sha(1)}"], 90), version(2, [signature_tag(1)], 5)

        self.assertEqual([image], cleanup.select_deletions([image, signature], set(), NOW))

    def test_signature_lookalike_tags_are_kept(self) -> None:
        # The subject is not in the listing: any of these that read as a signature tag would go.
        hex_digest = f"{0xabc:064x}"
        lookalikes = {
            "63 hex digits": f"sha256-{hex_digest[1:]}",
            "65 hex digits": f"sha256-0{hex_digest}",
            "uppercase hex": f"sha256-{hex_digest.upper()}",
            "unknown suffix": f"sha256-{hex_digest}.foo",
            "doubled suffix": f"sha256-{hex_digest}.sig.sig",
            "trailing newline": f"sha256-{hex_digest}\n",
            "prefixed": f"x-sha256-{hex_digest}",
            "colon, not dash": f"sha256:{hex_digest}",
        }
        for name, tag in lookalikes.items():
            with self.subTest(name):
                lookalike = version(1, [tag], 90)

                self.assertEqual([], cleanup.select_deletions([lookalike], set(), NOW))

    def test_signature_tag_beside_another_tag_keeps_the_version(self) -> None:
        for other in ("v1.2.3", "latest"):
            with self.subTest(other):
                tagged = version(1, [signature_tag(9), other], 90)

                self.assertEqual([], cleanup.select_deletions([tagged], set(), NOW))

    def test_signature_tag_beside_a_main_tag_follows_its_subject(self) -> None:
        kept_subject, mixed = version(9, [f"main-{sha(9)}"], 5), version(1, [f"main-{sha(1)}", signature_tag(9)], 90)

        self.assertEqual([], cleanup.select_deletions([kept_subject, mixed], set(), NOW))
        self.assertEqual([mixed], cleanup.select_deletions([mixed], set(), NOW))


class FakeGitHub:
    """Serves canned API responses by method and path (query string ignored).

    A commit status lookup with no route answers "no status", like a commit nothing reported on.
    """

    def __init__(self, routes: dict[str, object]) -> None:
        self.routes = routes
        self.calls: list[tuple[str, str]] = []

    def _answer(self, method: str, path: str) -> object:
        self.calls.append((method, path))
        key = f"{method} {path.split('?')[0]}"
        if key not in self.routes:
            if method == "GET" and key.endswith("/status"):
                return {"state": "pending", "statuses": []}
            raise AssertionError(f"unexpected API call: {key}")
        answer = self.routes[key]
        if isinstance(answer, Exception):
            raise answer
        return answer

    def get(self, path: str) -> object:
        return self._answer("GET", path)

    def get_list(self, path: str) -> list[object]:
        return list(self._answer("GET", path))

    def delete(self, path: str) -> None:
        self._answer("DELETE", path)

    def deleted_ids(self) -> list[int]:
        return [int(path.rsplit("/", 1)[1]) for method, path in self.calls if method == "DELETE"]


def healthy(state: str = "success", context: str = "dev/healthy") -> dict:
    return {"state": state, "statuses": [{"context": context, "state": state}]}


def index(*children: str) -> dict:
    return {
        "mediaType": "application/vnd.oci.image.index.v1+json",
        "schemaVersion": 2,
        "manifests": [{"mediaType": "application/vnd.oci.image.manifest.v1+json", "digest": c} for c in children],
    }


SINGLE_MANIFEST = {"mediaType": "application/vnd.oci.image.manifest.v1+json", "schemaVersion": 2, "layers": []}


def unknown_commit(status: int = 422) -> Exception:
    return cleanup.ApiError(status, "GET", "u", "No commit found for SHA")


class CleanupResult:
    def __init__(self, exit_code: int, stdout: str, summary: str, api: FakeGitHub, manifest_reads: list[str]) -> None:
        self.exit_code = exit_code
        self.stdout = stdout
        self.summary = summary
        self.api = api
        self.manifest_reads = manifest_reads

    def workflow_commands(self) -> list[str]:
        return [line for line in self.stdout.splitlines() if line.startswith("::")]


class MainTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.now = datetime.now(timezone.utc)

    def v(self, n: int, tags: list[str], age_days: float) -> dict:
        return version(n, tags, age_days, now=self.now)

    def run_cleanup(
        self,
        routes: dict[str, object],
        *,
        manifests: dict[str, object] | None = None,
        **settings: str,
    ) -> CleanupResult:
        summary_file = self.tmp / "summary.md"
        env = {
            "GH_TOKEN": "ghs_test",
            "PACKAGE_NAME": PACKAGE,
            "MAX_AGE_DAYS": "30",
            "GITHUB_REPOSITORY": REPO,
            "GITHUB_REPOSITORY_OWNER": ORG,
            "GITHUB_API_URL": "https://api.github.com",
            "GITHUB_STEP_SUMMARY": str(summary_file),
        }
        env.update(settings)
        api = FakeGitHub(routes)
        reads: list[str] = []

        def read_manifest(image: str, manifest_digest: str) -> dict:
            reads.append(f"{image}@{manifest_digest}")
            answer = (manifests or {}).get(manifest_digest, SINGLE_MANIFEST)
            if isinstance(answer, Exception):
                raise answer
            return answer

        stdout = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(cleanup, "GitHub", return_value=api), \
                mock.patch.object(cleanup, "read_manifest", side_effect=read_manifest), \
                contextlib.redirect_stdout(stdout):
            exit_code = cleanup.main()
        summary = summary_file.read_text(encoding="utf-8") if summary_file.exists() else ""
        return CleanupResult(exit_code, stdout.getvalue(), summary, api, reads)

    # -- dry run by default ------------------------------------------------------

    def test_dry_run_by_default_deletes_nothing_and_lists_what_it_would_delete(self) -> None:
        routes = {f"GET {VERSIONS}": [self.v(1, [f"main-{sha(1)}"], 40), self.v(2, [f"main-{sha(2)}"], 2)]}

        result = self.run_cleanup(routes)

        self.assertEqual(0, result.exit_code)
        self.assertEqual([], result.api.deleted_ids())
        self.assertIn("Dry run", result.summary)
        self.assertIn(digest(1), result.summary)
        self.assertNotIn(digest(2), result.summary)

    def test_dry_run_true_deletes_nothing(self) -> None:
        routes = {f"GET {VERSIONS}": [self.v(1, [f"main-{sha(1)}"], 40)]}

        result = self.run_cleanup(routes, DRY_RUN="true")

        self.assertEqual(0, result.exit_code)
        self.assertEqual([], result.api.deleted_ids())

    def test_deletes_the_selected_versions_when_dry_run_is_false(self) -> None:
        old, young = self.v(1, [f"main-{sha(1)}"], 40), self.v(2, [f"main-{sha(2)}"], 2)
        routes = {
            f"GET {VERSIONS}": [old, young],
            f"DELETE {VERSIONS}/{old['id']}": None,
        }

        result = self.run_cleanup(routes, DRY_RUN="false")

        self.assertEqual(0, result.exit_code)
        self.assertEqual([old["id"]], result.api.deleted_ids())
        self.assertIn("Deleted 1", result.summary)

    # -- dev/healthy -------------------------------------------------------------

    def test_most_recent_healthy_image_is_kept_and_an_older_healthy_one_is_not(self) -> None:
        newer, older = self.v(1, [f"main-{sha(1)}"], 40), self.v(2, [f"main-{sha(2)}"], 50)
        routes = {
            f"GET {VERSIONS}": [older, newer],
            f"GET repos/{REPO}/commits/{sha(1)}/status": healthy(),
            f"GET repos/{REPO}/commits/{sha(2)}/status": healthy(),
            f"DELETE {VERSIONS}/{older['id']}": None,
        }

        result = self.run_cleanup(routes, DRY_RUN="false")

        self.assertEqual([older["id"]], result.api.deleted_ids())
        self.assertIn("dev/healthy", result.summary)
        self.assertIn(digest(1), result.summary)

    def test_only_a_successful_dev_healthy_status_protects(self) -> None:
        cases = {
            "dev/healthy failed": healthy(state="failure"),
            "dev/healthy pending": healthy(state="pending"),
            "another context succeeded": healthy(context="ci/validate"),
        }
        for name, status in cases.items():
            with self.subTest(name):
                old = self.v(1, [f"main-{sha(1)}"], 40)
                routes = {
                    f"GET {VERSIONS}": [old],
                    f"GET repos/{REPO}/commits/{sha(1)}/status": status,
                    f"DELETE {VERSIONS}/{old['id']}": None,
                }

                result = self.run_cleanup(routes, DRY_RUN="false")

                self.assertEqual([old["id"]], result.api.deleted_ids())

    def test_status_of_a_commit_github_no_longer_knows_does_not_stop_the_cleanup(self) -> None:
        gone, kept = self.v(1, [f"main-{sha(1)}"], 50), self.v(2, [f"main-{sha(2)}"], 40)
        routes = {
            f"GET {VERSIONS}": [gone, kept],
            f"GET repos/{REPO}/commits/{sha(1)}/status": cleanup.ApiError(422, "GET", "u", "No commit found"),
            f"GET repos/{REPO}/commits/{sha(2)}/status": healthy(),
            f"DELETE {VERSIONS}/{gone['id']}": None,
        }

        result = self.run_cleanup(routes, DRY_RUN="false")

        self.assertEqual(0, result.exit_code)
        self.assertEqual([gone["id"]], result.api.deleted_ids())

    def test_unknown_commit_of_the_only_version_fails_closed(self) -> None:
        # It may be the dev/healthy image: nothing proves it is not.
        only = self.v(1, [f"main-{sha(1)}"], 40)
        routes = {
            f"GET {VERSIONS}": [only],
            f"GET repos/{REPO}/commits/{sha(1)}/status": unknown_commit(422),
            f"DELETE {VERSIONS}/{only['id']}": None,
        }

        result = self.run_cleanup(routes, DRY_RUN="false")

        self.assertEqual(1, result.exit_code)
        self.assertEqual([], result.api.deleted_ids())
        self.assertIn("::error title=Registry cleanup failed::", result.stdout)
        self.assertIn(sha(1), result.summary)

    def test_unknown_commit_newer_than_the_healthy_image_fails_closed(self) -> None:
        newer, older = self.v(1, [f"main-{sha(1)}"], 40), self.v(2, [f"main-{sha(2)}"], 50)
        routes = {
            f"GET {VERSIONS}": [older, newer],
            f"GET repos/{REPO}/commits/{sha(1)}/status": unknown_commit(404),
            f"GET repos/{REPO}/commits/{sha(2)}/status": healthy(),
            f"DELETE {VERSIONS}/{newer['id']}": None,
        }

        result = self.run_cleanup(routes, DRY_RUN="false")

        self.assertEqual(1, result.exit_code)
        self.assertEqual([], result.api.deleted_ids())
        self.assertIn(sha(1), result.stdout)

    def test_unknown_commit_with_no_healthy_image_fails_closed(self) -> None:
        reported, unknown = self.v(1, [f"main-{sha(1)}"], 40), self.v(2, [f"main-{sha(2)}"], 50)
        routes = {
            f"GET {VERSIONS}": [reported, unknown],
            f"GET repos/{REPO}/commits/{sha(2)}/status": unknown_commit(422),
            f"DELETE {VERSIONS}/{reported['id']}": None,
            f"DELETE {VERSIONS}/{unknown['id']}": None,
        }

        result = self.run_cleanup(routes, DRY_RUN="false")

        self.assertEqual(1, result.exit_code)
        self.assertEqual([], result.api.deleted_ids())

    def test_unknown_commit_of_the_healthy_image_itself_does_not_stop_the_cleanup(self) -> None:
        # Re-tagged image: one of its commits is gone, the other is dev/healthy.
        chosen = self.v(1, [f"main-{sha(1)}", f"main-{sha(2)}"], 40)
        old = self.v(3, [f"main-{sha(3)}"], 50)
        routes = {
            f"GET {VERSIONS}": [chosen, old],
            f"GET repos/{REPO}/commits/{sha(1)}/status": unknown_commit(422),
            f"GET repos/{REPO}/commits/{sha(2)}/status": healthy(),
            f"DELETE {VERSIONS}/{old['id']}": None,
        }

        result = self.run_cleanup(routes, DRY_RUN="false")

        self.assertEqual(0, result.exit_code)
        self.assertEqual([old["id"]], result.api.deleted_ids())

    # -- timestamps and untrusted text -------------------------------------------------

    def test_timestamp_without_a_timezone_fails_with_an_error_not_a_traceback(self) -> None:
        naive = self.v(1, [f"main-{sha(1)}"], 40)
        naive["updated_at"] = "2026-10-01T00:00:00"
        routes = {f"GET {VERSIONS}": [naive], f"DELETE {VERSIONS}/{naive['id']}": None}

        result = self.run_cleanup(routes, DRY_RUN="false")

        self.assertEqual(1, result.exit_code)
        self.assertEqual([], result.api.deleted_ids())
        self.assertIn("::error title=Registry cleanup failed::", result.stdout)
        self.assertIn("2026-10-01T00:00:00", result.summary)

    def test_newlines_in_a_setting_cannot_start_a_workflow_command(self) -> None:
        result = self.run_cleanup({}, PACKAGE_NAME="x\n::warning::injected", DRY_RUN="false")

        self.assertEqual(1, result.exit_code)
        [command] = result.workflow_commands()
        self.assertTrue(command.startswith("::error title=Registry cleanup failed::"), command)

    # -- image indexes -----------------------------------------------------------

    def test_tagged_child_of_a_kept_index_is_kept(self) -> None:
        # No untagged version is selected, yet the release index needs its main-* child.
        release, child = self.v(1, ["v1.2.3"], 200), self.v(2, [f"main-{sha(2)}"], 200)
        routes = {f"GET {VERSIONS}": [release, child], f"DELETE {VERSIONS}/{child['id']}": None}

        result = self.run_cleanup(routes, DRY_RUN="false", manifests={digest(1): index(digest(2))})

        self.assertEqual(0, result.exit_code)
        self.assertEqual([], result.api.deleted_ids())
        self.assertIn(f"ghcr.io/{ORG}/{PACKAGE}@{digest(1)}", result.manifest_reads)

    def test_children_of_a_kept_untagged_index_are_kept(self) -> None:
        # A young index whose tags moved away still references an old manifest.
        young_index, old_child = self.v(1, [], 5), self.v(2, [], 200)
        routes = {f"GET {VERSIONS}": [young_index, old_child], f"DELETE {VERSIONS}/{old_child['id']}": None}

        result = self.run_cleanup(routes, DRY_RUN="false", manifests={digest(1): index(digest(2))})

        self.assertEqual([], result.api.deleted_ids())

    def test_no_index_is_read_when_nothing_would_be_deleted(self) -> None:
        routes = {f"GET {VERSIONS}": [self.v(1, ["v1.2.3"], 200), self.v(2, [f"main-{sha(2)}"], 3)]}

        result = self.run_cleanup(routes)

        self.assertEqual([], result.manifest_reads)


    def test_children_of_a_kept_index_are_kept(self) -> None:
        # A multi-platform or attested release: the index is tagged, its manifests are not.
        release = self.v(1, ["v1.2.3"], 200)
        platform, attestation, orphan = self.v(2, [], 200), self.v(3, [], 200), self.v(4, [], 200)
        routes = {
            f"GET {VERSIONS}": [release, platform, attestation, orphan],
            f"DELETE {VERSIONS}/{orphan['id']}": None,
        }

        result = self.run_cleanup(
            routes, DRY_RUN="false", manifests={digest(1): index(digest(2), digest(3))}
        )

        self.assertEqual([orphan["id"]], result.api.deleted_ids())
        self.assertIn(f"ghcr.io/{ORG}/{PACKAGE}@{digest(1)}", result.manifest_reads)

    def test_children_of_a_deleted_index_go_with_it(self) -> None:
        parent, child = self.v(1, [f"main-{sha(1)}"], 40), self.v(2, [], 40)
        routes = {
            f"GET {VERSIONS}": [parent, child],
            f"DELETE {VERSIONS}/{parent['id']}": None,
            f"DELETE {VERSIONS}/{child['id']}": None,
        }

        result = self.run_cleanup(routes, DRY_RUN="false", manifests={digest(1): index(digest(2))})

        self.assertEqual(sorted([parent["id"], child["id"]]), sorted(result.api.deleted_ids()))

    def test_an_index_is_deleted_before_its_manifests(self) -> None:
        # Stopped half-way, the run leaves orphan manifests, never a tagged image without them.
        child, parent = self.v(1, [], 40), self.v(2, [f"main-{sha(2)}"], 40)
        routes = {
            f"GET {VERSIONS}": [child, parent],
            f"DELETE {VERSIONS}/{parent['id']}": None,
            f"DELETE {VERSIONS}/{child['id']}": None,
        }

        result = self.run_cleanup(routes, DRY_RUN="false", manifests={digest(2): index(digest(1))})

        self.assertEqual([parent["id"], child["id"]], result.api.deleted_ids())

    def test_index_whose_tags_github_did_not_report_keeps_its_manifests(self) -> None:
        unknown, child = self.v(1, [], 40), self.v(2, [], 40)
        del unknown["metadata"]
        routes = {f"GET {VERSIONS}": [unknown, child]}

        result = self.run_cleanup(routes, DRY_RUN="false", manifests={digest(1): index(digest(2))})

        self.assertEqual(0, result.exit_code)
        self.assertEqual([], result.api.deleted_ids())

    def test_unreadable_index_fails_before_anything_is_deleted(self) -> None:
        release, orphan = self.v(1, ["v1.2.3"], 200), self.v(2, [], 200)
        routes = {f"GET {VERSIONS}": [release, orphan], f"DELETE {VERSIONS}/{orphan['id']}": None}

        result = self.run_cleanup(
            routes,
            DRY_RUN="false",
            manifests={digest(1): cleanup.CleanupError("cannot read the manifest")},
        )

        self.assertEqual(1, result.exit_code)
        self.assertEqual([], result.api.deleted_ids())
        self.assertIn("::error title=Registry cleanup failed::", result.stdout)

    # -- signatures ------------------------------------------------------------------

    def test_signature_of_a_deleted_image_goes_with_it_and_before_the_manifests(self) -> None:
        # Image, its signature index, the image's platform manifest and the signature's bundle.
        image, signature = self.v(1, [f"main-{sha(1)}"], 40), self.v(2, [signature_tag(1)], 40)
        platform, bundle = self.v(3, [], 40), self.v(4, [], 40)
        routes = {f"GET {VERSIONS}": [bundle, platform, signature, image]}
        routes.update({f"DELETE {VERSIONS}/{v['id']}": None for v in (image, signature, platform, bundle)})

        result = self.run_cleanup(
            routes,
            DRY_RUN="false",
            manifests={digest(1): index(digest(3)), digest(2): index(digest(4))},
        )

        deleted = result.api.deleted_ids()
        self.assertEqual({image["id"], signature["id"]}, set(deleted[:2]))
        self.assertEqual({platform["id"], bundle["id"]}, set(deleted[2:]))

    def test_a_signature_index_is_never_deleted_before_its_image_in_the_same_run(self) -> None:
        # Stopped half-way, a run that deleted the signature first would leave an unsigned image,
        # which looks like a publication that failed to sign; the other way round it leaves an
        # orphan signature, which the next run deletes. Whatever order GitHub lists them in.
        first, second = self.v(1, [f"main-{sha(1)}"], 40), self.v(2, [f"main-{sha(2)}"], 40)
        first_signature, second_signature = self.v(3, [signature_tag(1)], 40), self.v(4, [signature_tag(2)], 40)
        by_image = {
            first["id"]: first_signature["id"],
            second["id"]: second_signature["id"],
        }
        every = [first, second, first_signature, second_signature]
        routes = {f"DELETE {VERSIONS}/{v['id']}": None for v in every}

        for listing in itertools.permutations(every):
            with self.subTest(listing=[v["id"] for v in listing]):
                result = self.run_cleanup({**routes, f"GET {VERSIONS}": list(listing)}, DRY_RUN="false")

                deleted = result.api.deleted_ids()
                self.assertEqual(sorted(v["id"] for v in every), sorted(deleted))
                for image_id, signature_id in by_image.items():
                    self.assertLess(deleted.index(image_id), deleted.index(signature_id))

    def test_images_then_signature_indexes_then_untagged_manifests(self) -> None:
        image, signature = self.v(1, [f"main-{sha(1)}"], 40), self.v(2, [signature_tag(1)], 40)
        platform, bundle = self.v(3, [], 40), self.v(4, [], 40)
        routes = {f"GET {VERSIONS}": [bundle, signature, platform, image]}
        routes.update({f"DELETE {VERSIONS}/{v['id']}": None for v in (image, signature, platform, bundle)})

        result = self.run_cleanup(
            routes,
            DRY_RUN="false",
            manifests={digest(1): index(digest(3)), digest(2): index(digest(4))},
        )

        self.assertEqual(
            [image["id"], signature["id"], bundle["id"], platform["id"]], result.api.deleted_ids()
        )

    def test_a_signature_whose_image_is_gone_is_deleted_with_the_others(self) -> None:
        orphan, image = self.v(1, [signature_tag(9)], 40), self.v(2, [f"main-{sha(2)}"], 40)
        routes = {
            f"GET {VERSIONS}": [orphan, image],
            f"DELETE {VERSIONS}/{orphan['id']}": None,
            f"DELETE {VERSIONS}/{image['id']}": None,
        }

        result = self.run_cleanup(routes, DRY_RUN="false")

        self.assertEqual({orphan["id"], image["id"]}, set(result.api.deleted_ids()))

    def test_dev_healthy_image_keeps_its_signature(self) -> None:
        image, signature = self.v(1, [f"main-{sha(1)}"], 40), self.v(2, [signature_tag(1)], 40)
        bundle, orphan = self.v(3, [], 40), self.v(4, [], 40)
        routes = {
            f"GET {VERSIONS}": [orphan, bundle, signature, image],
            f"GET repos/{REPO}/commits/{sha(1)}/status": healthy(),
            f"DELETE {VERSIONS}/{signature['id']}": None,
            f"DELETE {VERSIONS}/{bundle['id']}": None,
            f"DELETE {VERSIONS}/{orphan['id']}": None,
        }

        result = self.run_cleanup(routes, DRY_RUN="false", manifests={digest(2): index(digest(3))})

        self.assertEqual([orphan["id"]], result.api.deleted_ids())

    def test_bundles_of_a_kept_signature_index_are_kept(self) -> None:
        release, signature = self.v(1, ["v1.2.3"], 200), self.v(2, [signature_tag(1)], 200)
        bundle, orphan = self.v(3, [], 200), self.v(4, [], 200)
        routes = {
            f"GET {VERSIONS}": [orphan, bundle, signature, release],
            f"DELETE {VERSIONS}/{bundle['id']}": None,
            f"DELETE {VERSIONS}/{orphan['id']}": None,
        }

        result = self.run_cleanup(routes, DRY_RUN="false", manifests={digest(2): index(digest(3))})

        self.assertEqual([orphan["id"]], result.api.deleted_ids())
        self.assertIn(f"ghcr.io/{ORG}/{PACKAGE}@{digest(2)}", result.manifest_reads)

    def test_signature_of_an_image_kept_as_a_child_is_kept(self) -> None:
        # The image is first selected, then found to be a child of the kept release index:
        # its signature must be un-selected with it, and its bundle protected in turn.
        release, image = self.v(1, ["v1.2.3"], 200), self.v(2, [f"main-{sha(2)}"], 200)
        signature, bundle = self.v(3, [signature_tag(2)], 200), self.v(4, [], 200)
        routes = {
            f"GET {VERSIONS}": [bundle, signature, image, release],
            f"DELETE {VERSIONS}/{image['id']}": None,
            f"DELETE {VERSIONS}/{signature['id']}": None,
            f"DELETE {VERSIONS}/{bundle['id']}": None,
        }

        result = self.run_cleanup(
            routes,
            DRY_RUN="false",
            manifests={digest(1): index(digest(2)), digest(3): index(digest(4))},
        )

        self.assertEqual(0, result.exit_code)
        self.assertEqual([], result.api.deleted_ids())

    def test_summary_lists_the_signature_it_would_delete(self) -> None:
        image, signature = self.v(1, [f"main-{sha(1)}"], 40), self.v(2, [signature_tag(1)], 40)
        routes = {f"GET {VERSIONS}": [signature, image]}

        result = self.run_cleanup(routes)

        self.assertEqual([], result.api.deleted_ids())
        self.assertIn(f"`{signature_tag(1)}`", result.summary)
        self.assertIn("signature", result.summary)

    # -- bad settings fail closed ----------------------------------------------------

    def test_bad_settings_fail_before_any_api_call(self) -> None:
        cases = {
            "dry-run not a boolean": {"DRY_RUN": "yes"},
            "dry-run misspelt": {"DRY_RUN": "flase"},
            "max age zero": {"MAX_AGE_DAYS": "0"},
            "max age negative": {"MAX_AGE_DAYS": "-5"},
            "max age not a number": {"MAX_AGE_DAYS": "thirty"},
            "package escapes its path": {"PACKAGE_NAME": "../other"},
            "package not lowercase": {"PACKAGE_NAME": "Batio-API"},
            "no package": {"PACKAGE_NAME": ""},
            "no token": {"GH_TOKEN": ""},
        }
        for name, settings in cases.items():
            with self.subTest(name):
                result = self.run_cleanup({}, **{"DRY_RUN": "false", **settings})

                self.assertEqual(1, result.exit_code)
                self.assertIn("::error title=Registry cleanup failed::", result.stdout)
                self.assertEqual([], result.api.calls)

    def test_refused_delete_explains_the_package_admin_role(self) -> None:
        old = self.v(1, [f"main-{sha(1)}"], 40)
        routes = {
            f"GET {VERSIONS}": [old],
            f"DELETE {VERSIONS}/{old['id']}": cleanup.ApiError(403, "DELETE", "u", "Forbidden"),
        }

        result = self.run_cleanup(routes, DRY_RUN="false")

        self.assertEqual(1, result.exit_code)
        self.assertIn("HTTP 403", result.stdout)
        self.assertIn("Admin", result.stdout)


class ChildDigestsTest(unittest.TestCase):
    def test_index_lists_its_manifests(self) -> None:
        self.assertEqual({digest(2), digest(3)}, cleanup.child_digests(index(digest(2), digest(3))))

    def test_single_image_manifest_has_none(self) -> None:
        self.assertEqual(set(), cleanup.child_digests(SINGLE_MANIFEST))


class FakeResponse:
    def __init__(self, body: object, link: str = "") -> None:
        self._raw = json.dumps(body).encode() if body is not None else b""
        self.headers = {"Link": link} if link else {}

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *exc: object) -> None:
        return None


class GitHubClientTest(unittest.TestCase):
    def test_get_list_follows_the_next_link(self) -> None:
        next_url = f"https://api.github.com/{VERSIONS}?page=2"
        pages = iter([FakeResponse([1, 2], f'<{next_url}>; rel="next"'), FakeResponse([3])])

        with mock.patch.object(cleanup.urllib.request, "urlopen", lambda request, timeout: next(pages)):
            items = cleanup.GitHub("ghs_test", "https://api.github.com").get_list(VERSIONS)

        self.assertEqual([1, 2, 3], items)

    def test_delete_sends_a_delete_and_accepts_an_empty_reply(self) -> None:
        requests = []

        def urlopen(request, timeout):
            requests.append(request)
            return FakeResponse(None)

        with mock.patch.object(cleanup.urllib.request, "urlopen", urlopen):
            cleanup.GitHub("ghs_test", "https://api.github.com").delete(f"{VERSIONS}/1001")

        self.assertEqual("DELETE", requests[0].get_method())
        self.assertEqual(f"https://api.github.com/{VERSIONS}/1001", requests[0].full_url)


if __name__ == "__main__":
    unittest.main()
