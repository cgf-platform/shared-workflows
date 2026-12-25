# Golden paths v5.0.0 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Ship `shared-workflows` v5.0.0 (one golden path per product kind, the existing workflow audit extracted once, keyless signing, ADR-050 workflow findings closed), bring Batio's repos under the fleet Renovate, move them onto v5, and record the target in the platform's ADR-015 and Batio's ADR-050.

**Architecture:** Reusable workflows in `cgf-platform/shared-workflows` call small composite actions whose logic lives in Python scripts tested with `unittest` (the repo's existing pattern). Product repos keep only calls to v5.0.0 plus jobs marked `# Product-specific: <why>`. Delivery stays pulled by the cluster; CI signs on publish and verifies on release.

**Tech Stack:** GitHub Actions (reusable workflows, composite actions), Python 3 stdlib, Ruby's YAML (tests only, as today), Grype/Syft (anchore actions, already used), actionlint, zizmor, cosign (Sigstore public instance), Docker Buildx, Spring Boot `bootBuildImage` (Paketo), self-hosted Renovate (`platform-automation`, Node tests).

**Spec:** `docs/design/2026-12-21-golden-paths-design.md` (approved 21/12/2026; revised the same day after the porteur's review: reuse the fleet Renovate, extract the existing audit, no new dependency scanner).

## Global Constraints

- Reuse before building: anything already done by `platform-automation` (Renovate, OSV alerts), the existing gate, SBOM and audit jobs is reused or extracted, never rewritten.
- Repos: `cgf-platform/shared-workflows` (branch `master`), `cgf-platform/platform-automation` (`master`), `cgf-platform/platform-gitops` (`main`), `cgf-dsi/batio-api`, `cgf-dsi/batio-app`, `cgf-dsi/batio-contract` (`main`, fork-based), `edifice-concept` (`main`).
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

1. A fork pull request calling `service-validate` or `app-validate` whose nested jobs request a permission the caller did not grant fails at startup → pinned by `test_validate_permissions_are_read_only` (Task 3).
2. The weekly scheduled run has no pull request, so path-based skipping must not skip the image scan → pinned by `test_image_job_runs_on_schedule` (Task 4).
3. An image with no fixable finding yields an empty but valid report, which must pass, while a missing report must fail → pinned by `test_empty_report_passes` and `test_missing_report_fails` (Task 1).
4. Releasing a version whose tag already exists must refuse rather than move it → pinned by `test_existing_tag_is_refused` (Task 7).
5. A signature from the same org but another repo, a v4 workflow, a branch other than `main` or a `pull_request` trigger must not verify → pinned by `test_policy_rejects_*` (Task 6).

---

## Phase 1 — `shared-workflows` v5.0.0 (branch `v5-golden-paths`)

### Task 1: The gate fails closed; `scan-report-check` folds into it (finding 7)

**Files:**
- Modify: `.github/actions/vulnerability-gate/gate.py`, `.github/actions/vulnerability-gate/action.yml`
- Delete: `.github/actions/scan-report-check/`, `tests/test_scan_report.py`
- Modify: `.github/workflows/service-publish.yml`, `docker-publish.yml`, `tests/test_publish_order.py` (order becomes ID record → scan → gate)
- Test: `tests/test_vulnerability_gate.py`

- [ ] **Step 1: Tests** — `test_missing_report_fails` (no file at `SARIF_FILE` → exit ≠ 0, summary says "no scan report"), `test_unreadable_report_fails` (not JSON), `test_report_without_runs_fails` (`{"runs": []}`), `test_empty_report_passes` (one run, zero results → exit 0, summary says "0 findings"), plus the existing Grype-shaped fixture helper `sarif()` for the passing case.
- [ ] **Step 2:** Run `python3 -m unittest tests.test_vulnerability_gate -v` → the four new tests fail.
- [ ] **Step 3:** In `main()`, replace the "no report → pass" branch with a failure carrying the report path; port the checks of `scan_report.py` that the tests name. Remove the report-check step from both publish workflows and from `is_report_check` in the order test.
- [ ] **Step 4:** Full suite green.
- [ ] **Step 5:** Commit `feat(vulnerability-gate)!: fail closed when the scan left no report`.

### Task 2: `workflow-audit` — extract the existing actionlint + zizmor job

**Files:**
- Create: `.github/actions/workflow-audit/action.yml`, `.github/workflows/workflow-audit.yml`
- Move: `.github/zizmor.yml` → `.github/actions/workflow-audit/zizmor.yml` (the existing policy becomes the default; `ci.yml` points at the new path)
- Test: `tests/test_workflow_audit.py`

**Interfaces:**
- Produces: reusable workflow `workflow-audit.yml`, input `zizmor-config` (string, default `""` = the action's own `zizmor.yml`), permissions `contents: read`.

- [ ] **Step 1: Tests** — parse with the existing `parse_yaml` helper (move it to `tests/yaml_helpers.py`): `test_actionlint_pinned_by_digest` (image ref contains `@sha256:` and equals the one in `ci.yml`), `test_zizmor_action_pinned_by_sha`, `test_default_policy_used_when_input_empty`, `test_default_policy_hash_pins_third_party` (`"*": hash-pin`, `cgf-platform/shared-workflows/*: ref-pin`), `test_workflow_has_no_write_permission`.
- [ ] **Step 2:** Run → fail (files missing).
- [ ] **Step 3:** Extract, do not rewrite: lift the `actionlint` and `zizmor` steps of this repo's `ci.yml` as they are into the composite action; checkout is the caller's; actionlint `1.7.12` by digest; `zizmorcore/zizmor-action` at the SHA `ci.yml` uses, `version: 1.31.1`, `online-audits: false`, `advanced-security: false`, `annotations: true`, `config` = input or `${{ github.action_path }}/zizmor.yml`. The reusable workflow: one job, `timeout-minutes: 10`, checkout with `persist-credentials: false`, then the action.
- [ ] **Step 4:** Tests green; `ci.yml` of this repo switches its `actionlint` and `zizmor` jobs to the composite action (dogfood), keeping `collect: all` via an input `collect` (default `default`).
- [ ] **Step 5:** Commit `feat(workflow-audit): reusable actionlint and zizmor audit`.

### Task 3: `service-validate` gains the workflow audit; release refs cover workflows

**Files:**
- Modify: `.github/workflows/service-validate.yml`, `scripts/release.sh`
- Test: `tests/test_validate_paths.py`, `tests/test_release_refs.py`

**Interfaces:**
- Consumes: `workflow-audit.yml` (Task 2).
- Produces: `service-validate` jobs `build-test` (existing), `workflow-audit`; new optional input `zizmor-config`, passed through.

- [ ] **Step 1: Tests** — `test_service_validate_calls_workflow_audit` (a job `uses:` `cgf-platform/shared-workflows/.github/workflows/workflow-audit.yml@v…`), `test_validate_permissions_are_read_only` (for `service-validate`, `app-validate`, `workflow-audit`: every `permissions` value ∈ {`read`, `none`} and keys ⊆ {`contents`, `packages`, `actions`}), `test_release_script_rewrites_workflow_refs` (run `release.sh vX.Y.Z --check` on a temp copy whose workflow ref is stale → non-zero).
- [ ] **Step 2:** Run → fail.
- [ ] **Step 3:** Add the job; extend `SELF_REF` in `release.sh` to match both `.github/actions` and `.github/workflows` refs.
- [ ] **Step 4:** Green. Commit `feat(service-validate)!: workflow audit on every pull request`.

### Task 4: `app-validate` for Dockerfile apps (finding 10)

**Files:**
- Create: `.github/workflows/app-validate.yml`
- Test: `tests/test_app_validate.py`

**Interfaces:**
- Produces: inputs `verify-command` (default `""` = no verify job), `node-version` (default `""` = no Node setup; ruling: the one stack hint accepted, since a verify command needs its toolchain), `image-check` (default `""`), `image-paths` (newline list, default `""` = image job always runs); jobs `verify`, `changes`, `image`, `workflow-audit`.

- [ ] **Step 1: Tests** — `test_image_job_runs_on_schedule` (its `if:` is true when `github.event_name == 'schedule'` whatever `changes` says), `test_image_scan_order` (build → record ID → image-check → scan → gate, gate without `if:`), `test_image_never_pushed` (no `docker push`, no login, no `packages: write`), `test_verify_skipped_when_command_empty`.
- [ ] **Step 2:** Run → fail.
- [ ] **Step 3:** Port `batio-app`'s `changes` and `image` jobs (paths from the input, via the same filter action it uses today), the `client` job without the contract step (product-specific), keeping its CycloneDX SBOM step (exact version `@cyclonedx/cyclonedx-npm@4.2.1`, artifact `sbom-client-<run id>-<attempt>`, 7 days) when `node-version` is set.
- [ ] **Step 4:** Green. Commit `feat(app-validate): build, check and scan a Dockerfile app's image on pull requests`.

### Task 5: Publish — separate push job, pinned builder, build records, JRE fact (findings 3, 8, 9, 11)

**Files:**
- Modify: `.github/workflows/service-publish.yml`, `.github/workflows/docker-publish.yml`, `.github/actions/image-facts/describe.py`
- Test: `tests/test_publish_order.py`, `tests/test_image_facts.py` (create)

**Interfaces:**
- Produces: each publish workflow has jobs `build` (`contents: read`, `packages: read`) and `push` (`contents: read`, `packages: write`, `id-token: write`, `actions: write`); hand-over artifact `image-${{ github.run_id }}-${{ github.run_attempt }}` (`docker save | gzip`, retention 1 day); `build` output `image-id`; `push` outputs `image`, `digest` (unchanged names). `service-publish` input `builder` (default: `paketobuildpacks/builder-noble-java-tiny@sha256:<digest resolved at implementation>`).

- [ ] **Step 1: Tests** — in `test_publish_order.py`: `test_build_job_has_no_write_scope`, `test_push_job_loads_and_checks_image_id` (the loaded ID equals `needs.build.outputs.image-id` before any login), `test_artifact_name_is_run_unique`, `test_push_job_deletes_handover_artifact`, `test_build_record_retention_7_days` (env `DOCKER_BUILD_RECORD_RETENTION_DAYS: "7"` on the build step), `test_builder_pinned_by_digest`; in `test_image_facts.py`: `test_jre_detected_from_current_paketo_metadata`, `test_jdk_detected` using fixtures taken from `ghcr.io/cgf-dsi/batio-api:main`'s labels.
- [ ] **Step 2:** Run → fail.
- [ ] **Step 3:** Split the jobs; keep "scan before push" and "push only the scanned ID" invariants; delete the artifact with `gh api -X DELETE` after the push. Pass the builder to `bootBuildImage` (confirm the Gradle option name in Spring Boot 4.1 docs before writing it). Update `describe.py` for the layout the fixture shows.
- [ ] **Step 4:** Green. Commit `feat(publish)!: push from a separate job holding the only write scope`.

### Task 6: Keyless signing on publish; exact-identity verification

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

### Task 7: `image-release` (kind-agnostic)

**Files:**
- Create: `.github/workflows/image-release.yml`, `.github/actions/find-healthy-commit/action.yml`, `.github/actions/find-healthy-commit/healthy.py`
- Test: `tests/test_find_healthy_commit.py`, `tests/test_image_release.py`

**Interfaces:**
- Consumes: `validate-release-version` (existing), `verify-signature` (Task 6), gate (Task 1).
- Produces: inputs `image-name`, `version` (`X.Y.Z`), `commit` (default `""` = newest `main` commit with status `dev/healthy` = `success`, searched in the last 100 commits), `publish-workflow`; permissions `contents: write`, `packages: write`, `statuses: read`; outputs `digest`, `tag`.
- `healthy.find(commits: list[str], statuses: dict[str, list[dict]], wanted: str | None) -> str` raises `LookupError` with a message naming the commit when `wanted` lacks `dev/healthy` success.

- [ ] **Step 1: Tests** — `test_newest_healthy_commit_chosen`, `test_given_commit_without_status_refused`, `test_failed_status_is_not_healthy`, `test_none_healthy_refused`; in `test_image_release.py`: `test_existing_tag_is_refused` (a step checks `refs/tags/vX.Y.Z` and the registry tag before any write), `test_order_verify_rescan_gate_then_tag_then_release`, `test_tag_copy_never_rebuilds` (no `docker build`, no `bootBuildImage`; retag by `docker buildx imagetools create`).
- [ ] **Step 2:** Run → fail.
- [ ] **Step 3:** Implement; the GitHub Release `vX.Y.Z` targets the chosen commit and attaches the SBOM read from the attestation.
- [ ] **Step 4:** Green. Commit `feat(image-release): release a digest that ran healthy, without rebuilding`.

### Task 8: README, deprecations, CHANGELOG; PR and release v5.0.0

**Files:**
- Modify: `README.md` (one complete caller set per kind; roadmap §4.5 named as the home of signing, Kyverno and gitleaks; the `# Product-specific: <why>` rule; deprecation notes on `service-release`, `docker-release`, `service-promote` naming their replacement), `CHANGELOG.md` (`## v5.0.0`, MAJOR reasons: fail-closed gate, workflow audit on every PR, new caller permissions `id-token: write` and `actions: write` on publish)

- [ ] **Step 1:** Write the docs; `python3 -m unittest discover -s tests -v` and a local actionlint run are green.
- [ ] **Step 2:** **Stop for approval:** push `v5-golden-paths`, open the PR to `master`.
- [ ] **Step 3:** After the porteur merges: **stop for approval**, then `./scripts/release.sh v5.0.0`, `--check`, push the commit and tag, create the GitHub Release (immutable).

## Phase 2 — The fleet Renovate reaches Batio, then Batio adopts v5.0.0

### Task 9: `platform-automation` — Renovate for `cgf-dsi`; audit through `workflow-audit`

**Files:**
- Modify: `.github/workflows/renovate.yml` (`matrix.owner: [cgf-platform, cgf-studio, cgf-dsi]`), `.github/workflows/ci.yml` (its `actionlint` and `zizmor` jobs replaced by `workflow-audit@v5.0.0`), `README.md`, `CHANGELOG.md`
- Test: `tests/test_renovate_workflow.py`

- [ ] **Step 1: Test** — `test_matrix_covers_the_three_organisations` (exactly `cgf-platform`, `cgf-studio`, `cgf-dsi`).
- [ ] **Step 2:** Run the repo's test command (README) → fail.
- [ ] **Step 3:** Change the matrix and `ci.yml`; README "Opting a repository in" names `cgf-dsi`.
- [ ] **Step 4:** Tests green. Commit `feat(renovate): run for cgf-dsi`.
- [ ] **Step 5:** **Stop for the porteur:** install the fleet App on `cgf-dsi` (selected repositories: `batio-api`, `batio-app`, `batio-contract`), with the permissions the App already has on `cgf-studio`; then approval to push and open the PR, and to add the `cgf-managed` topic to the three repos.
- [ ] **Step 6:** After merge, a manual dry run of `renovate.yml` for `cgf-dsi` lists the three repos; the next run opens the "Dependency updates" dashboard in each.


### Task 10: `batio-api`

**Files:** `.github/workflows/validate.yml`, `main.yml`, `guard.yml`, `registry-cleanup.yml`; create `release.yml`; delete `.github/zizmor.yml` if identical to the default policy; `renovate.json` reduced to Batio-specific rules (the shared policy already carries `config:recommended`, digest pinning and the tag pin of `shared-workflows`).

- [ ] **Step 1:** `validate.yml` = `contract` job (`# Product-specific: copie du contrat batio-contract`) + `service-validate@v5.0.0`; `schedule` removed (nothing left to rescan weekly: dependencies are Renovate's); Trivy and workflows jobs removed, only after Task 9's dashboard exists. `main.yml` = `contract` (+ `tagged: yes`) + `service-publish@v5.0.0` with the new permissions. `release.yml` = `image-release@v5.0.0` by `workflow_dispatch` (usable once `dev/healthy` exists, F7). Guard and cleanup bumped.
- [ ] **Step 2:** Local `actionlint`; each file ≤ 30 lines outside product jobs.
- [ ] **Step 3:** **Stop for approval:** branch `socle-v5`, push, PR; porteur's fork PR proof (a non-Markdown change) green with read-only token; after merge, the `main` run publishes a signed image: `cosign verify` with the policy succeeds from the workstation.

### Task 11: `batio-app`

- [ ] **Step 1:** `validate.yml` = `contract` (product-specific) + `app-validate@v5.0.0` (`verify-command: npm run verify`, `node-version: '24'`, `image-check: scripts/verify-image.sh`, `image-paths` = today's filter list); Trivy, workflows, client and image jobs removed (now in `app-validate`); `schedule` kept for the weekly image rescan; `renovate.json` reduced as in Task 10. `main.yml` → `docker-publish@v5.0.0`; `release.yml` added; guard, cleanup bumped.
- [ ] **Step 2–3:** As Task 10 (fork PR proof, signed image verified).

### Task 12: `batio-contract`

- [ ] **Step 1:** Replace the `workflows` job in `ci.yml` and `release.yml` by `workflow-audit@v5.0.0`; mark `check`, `breaking`, `publish`, `sync` with `# Product-specific: <why>`; bump guard; `renovate.json` reduced as in Task 10.
- [ ] **Step 2:** **Stop for approval:** PR; green.

## Phase 3 — Decisions on record

### Task 13: ADR-015, ADR-050 and the platform backlog

- [ ] **Step 1:** `platform-gitops/docs/adr/ADR-015-golden-paths-and-delivery-model.md` (English, Status Accepted, Deciders Abou FOFANA): target = publish on `main`, deploy by digest pulled by the cluster, release by retag, keyless signing with exact-identity verification; Dineroo's ledger model is the exception until its migration; admission verification, Kyverno and gitleaks stay in roadmap §4.5.
- [ ] **Step 2:** `edifice-concept` ADR-050: table « Écarts au socle » (contract copy check in `batio-api`/`batio-app`; `batio-contract`'s check, breaking, publish, sync), each with its reason; findings 3 (CI side), 6 to 11 marked closed by `shared-workflows` v5.0.0; finding 3's `build-conventions` side stays open.
- [ ] **Step 3:** `platform-gitops/docs/FLEET-PLATFORM-BACKLOG.md`, "Provenance, signing and scanning": image signing is done (v5.0.0, porteur's decision of 21/12/2026); attestations and code scanning still need a paid plan; gitleaks stays.
- [ ] **Step 4:** Record the December 2026 and first full month minutes for Batio's repos (billing usage API) in ADR-050; success means no rise.
- [ ] **Step 5:** Commit each locally; **stop for approval** before pushing any.
