# Golden paths v5.0.0 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Ship `shared-workflows` v5.0.0 (one golden path per product kind, generic checks built in, keyless signing, ADR-050 workflow findings closed), move Batio's three repos onto it, and record the target in the platform's ADR-015 and Batio's ADR-050.

**Architecture:** Reusable workflows in `cgf-platform/shared-workflows` call small composite actions whose logic lives in Python scripts tested with `unittest` (the repo's existing pattern). Product repos keep only calls to v5.0.0 plus jobs marked `# Product-specific: <why>`. Delivery stays pulled by the cluster; CI signs on publish and verifies on release.

**Tech Stack:** GitHub Actions (reusable workflows, composite actions), Python 3 stdlib, Ruby's YAML (tests only, as today), Grype/Syft (anchore actions), actionlint, zizmor, cosign (Sigstore public instance), Docker Buildx, Spring Boot `bootBuildImage` (Paketo).

**Spec:** `docs/design/2026-12-21-golden-paths-design.md` (approved 21/12/2026).

## Global Constraints

- Repos: `cgf-platform/shared-workflows` (branch `master`), `cgf-platform/platform-gitops` (`main`), `cgf-dsi/batio-api`, `cgf-dsi/batio-app`, `cgf-dsi/batio-contract` (`main`, fork-based), `edifice-concept` (`main`).
- Language: platform repos English, conventional commits; Batio repos code/comments English, commits/PRs/docs French; ADR-050 French.
- Commit author: `Abou FOFANA <aboufofana76@gmail.com>` only; no `Co-Authored-By`, no tool attribution in commits or PR bodies.
- No push, PR, merge, tag, release or setting change without the porteur's explicit approval, one approval per outward action.
- Third-party actions pinned by full commit SHA with a version comment; this repo's own actions and workflows referenced by `@vX.Y.Z`, rewritten by `scripts/release.sh`.
- Callers pass secrets explicitly; never `secrets: inherit`; never `pull_request_target`.
- Validate paths hold no write scope: any job reachable from a pull request grants at most `contents: read`, `packages: read`, `actions: read`.
- Only the publish push job gets `packages: write` and `id-token: write`.
- Vulnerability gate: `severity-cutoff: high`, `only-fixed: true`, exceptions file `.github/vulnerability-exceptions.json`.
- Signature identity (exact): SAN `https://github.com/cgf-platform/shared-workflows/.github/workflows/{service,docker}-publish.yml@refs/tags/v5.<minor>.<patch>`, issuer `https://token.actions.githubusercontent.com`, repository `cgf-dsi/<product>`, ref `refs/heads/main`, trigger `push`.
- Artifacts: retention 7 days; the publish image hand-over artifact 1 day and deleted by the push job; `DOCKER_BUILD_RECORD_RETENTION_DAYS: 7`.
- Version: v5.0.0 (MAJOR: gates tightened, new caller permissions). `service-release`, `docker-release`, `service-promote` stay in v5, marked deprecated.
- Every new script under `.github/actions/*/` has a `tests/test_<name>.py`; `python3 -m unittest discover -s tests -v` stays green.

## Review Focus

1. A fork pull request calling `service-validate` or `app-validate` whose nested jobs request a permission the caller did not grant fails at startup → pinned by `test_validate_permissions_are_read_only` (Task 5).
2. The weekly scheduled run has no pull request, so path-based skipping must not skip the image scan → pinned by `test_image_job_runs_on_schedule` (Task 6).
3. A repository with no lockfile yields an empty but valid report, which must pass, while a missing report must fail → pinned by `test_empty_report_passes` and `test_missing_report_fails` (Task 2).
4. Releasing a version whose tag already exists must refuse rather than move it → pinned by `test_existing_tag_is_refused` (Task 9).
5. A signature from the same org but another repo, a v4 workflow, a branch other than `main` or a `pull_request` trigger must not verify → pinned by `test_policy_rejects_*` (Task 8).

---

## Phase 1 — `shared-workflows` v5.0.0 (branch `v5-golden-paths`)

### Task 1: Spike — Grype reads Gradle and npm lockfiles

**Files:**
- Create: `tests/fixtures/grype-dir-gradle.sarif`, `tests/fixtures/grype-dir-npm.sarif`
- Modify: `docs/design/2026-12-21-golden-paths-design.md` §10 (record the result)

- [ ] **Step 1:** Run `anchore/grype` (pinned digest) with `dir:<checkout> -o sarif` on clean checkouts of `cgf-dsi/batio-api@main` and `cgf-dsi/batio-app@main`.
- [ ] **Step 2:** Expected: the Gradle run lists packages from `gradle.lockfile` (e.g. `tomcat-embed-core 11.0.30`), the npm run from `package-lock.json`. Save both SARIF files, trimmed to ≤ 20 results, as fixtures.
- [ ] **Step 3:** If either lockfile is not catalogued: stop and record a ruling to keep Trivy (`--format sarif`) and make the gate accept Trivy's SARIF; Tasks 2 and 4 then use Trivy fixtures.
- [ ] **Step 4:** Commit `test: grype directory-scan fixtures`.

### Task 2: The gate fails closed; `scan-report-check` folds into it (finding 7)

**Files:**
- Modify: `.github/actions/vulnerability-gate/gate.py`, `.github/actions/vulnerability-gate/action.yml`
- Delete: `.github/actions/scan-report-check/`, `tests/test_scan_report.py`
- Modify: `.github/workflows/service-publish.yml`, `docker-publish.yml`, `tests/test_publish_order.py` (order becomes ID record → scan → gate)
- Test: `tests/test_vulnerability_gate.py`

- [ ] **Step 1: Tests** — `test_missing_report_fails` (no file at `SARIF_FILE` → exit ≠ 0, summary says "no scan report"), `test_unreadable_report_fails` (not JSON), `test_report_without_runs_fails` (`{"runs": []}`), `test_empty_report_passes` (one run, zero results → exit 0, summary says "0 findings"), plus Task 1's fixtures pass with no exceptions when no finding ≥ high.
- [ ] **Step 2:** Run `python3 -m unittest tests.test_vulnerability_gate -v` → the four new tests fail.
- [ ] **Step 3:** In `main()`, replace the "no report → pass" branch with a failure carrying the report path; port the checks of `scan_report.py` that the tests name. Remove the report-check step from both publish workflows and from `is_report_check` in the order test.
- [ ] **Step 4:** Full suite green.
- [ ] **Step 5:** Commit `feat(vulnerability-gate)!: fail closed when the scan left no report`.

### Task 3: `workflow-audit` (actionlint + zizmor)

**Files:**
- Create: `.github/actions/workflow-audit/action.yml`, `.github/actions/workflow-audit/zizmor.yml` (default policy), `.github/workflows/workflow-audit.yml`
- Test: `tests/test_workflow_audit.py`

**Interfaces:**
- Produces: reusable workflow `workflow-audit.yml`, input `zizmor-config` (string, default `""` = the action's own `zizmor.yml`), permissions `contents: read`.

- [ ] **Step 1: Tests** — parse with the existing `parse_yaml` helper (move it to `tests/yaml_helpers.py`): `test_actionlint_pinned_by_digest` (image ref contains `@sha256:` and equals the one in `ci.yml`), `test_zizmor_action_pinned_by_sha`, `test_default_policy_used_when_input_empty`, `test_default_policy_hash_pins_third_party` (`"*": hash-pin`, `cgf-platform/shared-workflows/*: ref-pin`), `test_workflow_has_no_write_permission`.
- [ ] **Step 2:** Run → fail (files missing).
- [ ] **Step 3:** Composite action: checkout is the caller's; actionlint `1.7.12` by digest; `zizmorcore/zizmor-action` at the SHA `ci.yml` uses, `version: 1.31.1`, `online-audits: false`, `advanced-security: false`, `annotations: true`, `config` = input or `${{ github.action_path }}/zizmor.yml`. The reusable workflow: one job, `timeout-minutes: 10`, checkout with `persist-credentials: false`, then the action.
- [ ] **Step 4:** Tests green; `ci.yml` of this repo switches its `actionlint` and `zizmor` jobs to the composite action (dogfood), keeping `collect: all` via an input `collect` (default `default`).
- [ ] **Step 5:** Commit `feat(workflow-audit): reusable actionlint and zizmor audit`.

### Task 4: `dependency-scan` (Grype on lockfiles, same gate, SBOM artifact)

**Files:**
- Create: `.github/workflows/dependency-scan.yml`
- Test: `tests/test_dependency_scan.py`

**Interfaces:**
- Produces: reusable workflow `dependency-scan.yml`, inputs `exceptions-file` (default `.github/vulnerability-exceptions.json`), `severity-cutoff` (default `high`); uploads artifact `sbom-dependencies` (SPDX JSON, 7 days).

- [ ] **Step 1: Tests** — `test_scan_then_gate_order`, `test_gate_has_no_if`, `test_scan_does_not_fail_build` (`fail-build: false`), `test_only_fixed`, `test_sbom_retention_7_days`, `test_no_write_permission`.
- [ ] **Step 2:** Run → fail.
- [ ] **Step 3:** One job: checkout (`persist-credentials: false`), `anchore/scan-action` pinned as in `service-publish` with `path: .`, `output-format: sarif`, `only-fixed: true`, `fail-build: false`; `anchore/sbom-action` pinned as in `service-publish` on `path: .`; then the gate.
- [ ] **Step 4:** Green. Commit `feat(dependency-scan): lockfile scan through the vulnerability gate`.

### Task 5: `service-validate` gains the two checks; release refs cover workflows

**Files:**
- Modify: `.github/workflows/service-validate.yml`, `scripts/release.sh`
- Test: `tests/test_validate_paths.py`, `tests/test_release_refs.py`

**Interfaces:**
- Consumes: `workflow-audit.yml`, `dependency-scan.yml` (Tasks 3, 4).
- Produces: `service-validate` jobs `build-test` (existing), `dependency-scan`, `workflow-audit`; new optional inputs `exceptions-file`, `zizmor-config`, passed through.

- [ ] **Step 1: Tests** — `test_service_validate_calls_both_checks` (jobs `uses:` `cgf-platform/shared-workflows/.github/workflows/{dependency-scan,workflow-audit}.yml@v…`), `test_validate_permissions_are_read_only` (for `service-validate`, `app-validate`, `dependency-scan`, `workflow-audit`: every `permissions` value ∈ {`read`, `none`} and keys ⊆ {`contents`, `packages`, `actions`}), `test_release_script_rewrites_workflow_refs` (run `release.sh vX.Y.Z --check` on a temp copy whose workflow ref is stale → non-zero).
- [ ] **Step 2:** Run → fail.
- [ ] **Step 3:** Add the two jobs; extend `SELF_REF` in `release.sh` to match both `.github/actions` and `.github/workflows` refs.
- [ ] **Step 4:** Green. Commit `feat(service-validate)!: dependency scan and workflow audit on every pull request`.

### Task 6: `app-validate` for Dockerfile apps (finding 10)

**Files:**
- Create: `.github/workflows/app-validate.yml`
- Test: `tests/test_app_validate.py`

**Interfaces:**
- Produces: inputs `verify-command` (default `""` = no verify job), `node-version` (default `""` = no Node setup; ruling: the one stack hint accepted, since a verify command needs its toolchain), `image-check` (default `""`), `image-paths` (newline list, default `""` = image job always runs); jobs `verify`, `changes`, `image`, `dependency-scan`, `workflow-audit`.

- [ ] **Step 1: Tests** — `test_image_job_runs_on_schedule` (its `if:` is true when `github.event_name == 'schedule'` whatever `changes` says), `test_image_scan_order` (build → record ID → image-check → scan → gate, gate without `if:`), `test_image_never_pushed` (no `docker push`, no login, no `packages: write`), `test_verify_skipped_when_command_empty`.
- [ ] **Step 2:** Run → fail.
- [ ] **Step 3:** Port `batio-app`'s `changes` and `image` jobs (paths from the input, via the same filter action it uses today), the `client` job without the contract step and without the CycloneDX SBOM (replaced by `dependency-scan`'s artifact).
- [ ] **Step 4:** Green. Commit `feat(app-validate): build, check and scan a Dockerfile app's image on pull requests`.

### Task 7: Publish — separate push job, pinned builder, build records, JRE fact (findings 3, 8, 9, 11)

**Files:**
- Modify: `.github/workflows/service-publish.yml`, `.github/workflows/docker-publish.yml`, `.github/actions/image-facts/describe.py`
- Test: `tests/test_publish_order.py`, `tests/test_image_facts.py` (create)

**Interfaces:**
- Produces: each publish workflow has jobs `build` (`contents: read`, `packages: read`) and `push` (`contents: read`, `packages: write`, `id-token: write`, `actions: write`); hand-over artifact `image-${{ github.run_id }}-${{ github.run_attempt }}` (`docker save | gzip`, retention 1 day); `build` output `image-id`; `push` outputs `image`, `digest` (unchanged names). `service-publish` input `builder` (default: `paketobuildpacks/builder-noble-java-tiny@sha256:<digest resolved at implementation>`).

- [ ] **Step 1: Tests** — in `test_publish_order.py`: `test_build_job_has_no_write_scope`, `test_push_job_loads_and_checks_image_id` (the loaded ID equals `needs.build.outputs.image-id` before any login), `test_artifact_name_is_run_unique`, `test_push_job_deletes_handover_artifact`, `test_build_record_retention_7_days` (env `DOCKER_BUILD_RECORD_RETENTION_DAYS: "7"` on the build step), `test_builder_pinned_by_digest`; in `test_image_facts.py`: `test_jre_detected_from_current_paketo_metadata`, `test_jdk_detected` using fixtures taken from `ghcr.io/cgf-dsi/batio-api:main`'s labels.
- [ ] **Step 2:** Run → fail.
- [ ] **Step 3:** Split the jobs; keep "scan before push" and "push only the scanned ID" invariants; delete the artifact with `gh api -X DELETE` after the push. Pass the builder to `bootBuildImage` (confirm the Gradle option name in Spring Boot 4.1 docs before writing it). Update `describe.py` for the layout the fixture shows.
- [ ] **Step 4:** Green. Commit `feat(publish)!: push from a separate job holding the only write scope`.

### Task 8: Keyless signing on publish; exact-identity verification

**Files:**
- Create: `.github/actions/verify-signature/action.yml`, `.github/actions/verify-signature/policy.py`
- Modify: `service-publish.yml`, `docker-publish.yml` (push job: sign + SBOM attestation)
- Test: `tests/test_signature_policy.py`, `tests/test_publish_order.py`

**Interfaces:**
- Produces: `policy.verify_args(image: str, repository: str, publish_workflow: str, major: int) -> list[str]` returning the `cosign verify` flags; raises `ValueError` on a non-digest image, a repository not of the form `cgf-dsi/<name>` or `cgf-studio/<name>`, or a workflow other than `service-publish`/`docker-publish`. Action inputs `image` (`name@sha256:…`), `repository`, `publish-workflow`, `major` (default `5`).
- Ruling: provenance is carried by the signing certificate's GitHub claims (repository, workflow, SHA, trigger, run); a separate SLSA predicate is not generated.

- [ ] **Step 1: Tests** — `test_policy_exact_san` (anchored regexp equal to `^https://github\.com/cgf-platform/shared-workflows/\.github/workflows/service-publish\.yml@refs/tags/v5\.[0-9]+\.[0-9]+$`), `test_policy_pins_issuer_repo_ref_trigger`, `test_policy_rejects_tag_image`, `test_policy_rejects_wildcard_repository`, `test_policy_rejects_other_workflow`, `test_policy_rejects_major_4_identity`; in the order test: `test_sign_after_push_and_alias`, `test_only_push_job_has_id_token`.
- [ ] **Step 2:** Run → fail.
- [ ] **Step 3:** Push job: `sigstore/cosign-installer` (SHA-pinned), `cosign sign --yes "$IMAGE@$DIGEST"`, `cosign attest --yes --type spdxjson --predicate <sbom> "$IMAGE@$DIGEST"`, each with 3 retries; failure fails the job. Verify action runs `cosign verify` and `cosign verify-attestation --type spdxjson` with the policy's flags.
- [ ] **Step 4:** Green. Commit `feat(publish): keyless signing and SBOM attestation; exact-identity verification`.

### Task 9: `image-release` (kind-agnostic)

**Files:**
- Create: `.github/workflows/image-release.yml`, `.github/actions/find-healthy-commit/action.yml`, `.github/actions/find-healthy-commit/healthy.py`
- Test: `tests/test_find_healthy_commit.py`, `tests/test_image_release.py`

**Interfaces:**
- Consumes: `validate-release-version` (existing), `verify-signature` (Task 8), gate (Task 2).
- Produces: inputs `image-name`, `version` (`X.Y.Z`), `commit` (default `""` = newest `main` commit with status `dev/healthy` = `success`, searched in the last 100 commits), `publish-workflow`; permissions `contents: write`, `packages: write`, `statuses: read`; outputs `digest`, `tag`.
- `healthy.find(commits: list[str], statuses: dict[str, list[dict]], wanted: str | None) -> str` raises `LookupError` with a message naming the commit when `wanted` lacks `dev/healthy` success.

- [ ] **Step 1: Tests** — `test_newest_healthy_commit_chosen`, `test_given_commit_without_status_refused`, `test_failed_status_is_not_healthy`, `test_none_healthy_refused`; in `test_image_release.py`: `test_existing_tag_is_refused` (a step checks `refs/tags/vX.Y.Z` and the registry tag before any write), `test_order_verify_rescan_gate_then_tag_then_release`, `test_tag_copy_never_rebuilds` (no `docker build`, no `bootBuildImage`; retag by `docker buildx imagetools create`).
- [ ] **Step 2:** Run → fail.
- [ ] **Step 3:** Implement; the GitHub Release `vX.Y.Z` targets the chosen commit and attaches the SBOM read from the attestation.
- [ ] **Step 4:** Green. Commit `feat(image-release): release a digest that ran healthy, without rebuilding`.

### Task 10: README, deprecations, CHANGELOG; PR and release v5.0.0

**Files:**
- Modify: `README.md` (one complete caller set per kind; the `# Product-specific: <why>` rule; deprecation notes on `service-release`, `docker-release`, `service-promote` naming their replacement), `CHANGELOG.md` (`## v5.0.0`, MAJOR reasons: fail-closed gate, new PR checks, new caller permissions `id-token: write` and `actions: write` on publish)

- [ ] **Step 1:** Write the docs; `python3 -m unittest discover -s tests -v` and a local actionlint run are green.
- [ ] **Step 2:** **Stop for approval:** push `v5-golden-paths`, open the PR to `master`.
- [ ] **Step 3:** After the porteur merges: **stop for approval**, then `./scripts/release.sh v5.0.0`, `--check`, push the commit and tag, create the GitHub Release (immutable).

## Phase 2 — Batio adopts v5.0.0 (one PR per repo, French, each after its own approval)

### Task 11: `batio-api`

**Files:** `.github/workflows/validate.yml`, `main.yml`, `guard.yml`, `registry-cleanup.yml`; create `release.yml`; delete `.github/zizmor.yml` if identical to the default policy.

- [ ] **Step 1:** `validate.yml` = `contract` job (`# Product-specific: copie du contrat batio-contract`) + `service-validate@v5.0.0`; `schedule` kept; Trivy and workflows jobs removed. `main.yml` = `contract` (+ `tagged: yes`) + `service-publish@v5.0.0` with the new permissions. `release.yml` = `image-release@v5.0.0` by `workflow_dispatch` (usable once `dev/healthy` exists, F7). Guard and cleanup bumped.
- [ ] **Step 2:** Local `actionlint`; each file ≤ 30 lines outside product jobs.
- [ ] **Step 3:** **Stop for approval:** branch `socle-v5`, push, PR; porteur's fork PR proof (a non-Markdown change) green with read-only token; after merge, the `main` run publishes a signed image: `cosign verify` with the policy succeeds from the workstation.

### Task 12: `batio-app`

- [ ] **Step 1:** `validate.yml` = `contract` (product-specific) + `app-validate@v5.0.0` (`verify-command: npm run verify`, `node-version: '24'`, `image-check: scripts/verify-image.sh`, `image-paths` = today's filter list); CycloneDX step, Trivy, workflows and image jobs removed. `main.yml` → `docker-publish@v5.0.0`; `release.yml` added; guard, cleanup bumped.
- [ ] **Step 2–3:** As Task 11 (fork PR proof, signed image verified).

### Task 13: `batio-contract`

- [ ] **Step 1:** Replace the `workflows` job in `ci.yml` and `release.yml` by `workflow-audit@v5.0.0`; mark `check`, `breaking`, `publish`, `sync` with `# Product-specific: <why>`; bump guard.
- [ ] **Step 2:** **Stop for approval:** PR; green.

## Phase 3 — Decisions on record

### Task 14: ADR-015 and ADR-050

- [ ] **Step 1:** `platform-gitops/docs/adr/ADR-015-golden-paths-and-delivery-model.md` (English, Status Accepted, Deciders Abou FOFANA): target = publish on `main`, deploy by digest pulled by the cluster, release by retag, keyless signing with exact-identity verification; Dineroo's ledger model is the exception until its migration; admission verification in phase 5.
- [ ] **Step 2:** `edifice-concept` ADR-050: table « Écarts au socle » (contract copy check in `batio-api`/`batio-app`; `batio-contract`'s check, breaking, publish, sync), each with its reason; findings 3 (CI side), 6 to 11 marked closed by `shared-workflows` v5.0.0; finding 3's `build-conventions` side stays open.
- [ ] **Step 3:** Record the December 2026 and first full month minutes for Batio's repos (billing usage API) in ADR-050; success means no rise.
- [ ] **Step 4:** Commit each locally; **stop for approval** before pushing either.
