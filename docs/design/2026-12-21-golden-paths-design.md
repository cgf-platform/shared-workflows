# Golden paths for CI/CD — design

- **Status:** Draft, for approval
- **Date:** 2026-12-21
- **Decider:** Abou FOFANA
- **Decided in conversation (21/12/2026):** scope **B** (the target first, Batio applies it, Dineroo
  aligns when its services move to `platform-gitops`); approach **A** (golden paths in this repo).

## 1. Intent

CGF wants one way to build, check, publish and release software, shared by every product, built on
current practice and kept simple enough for one DevOps engineer working 20 hours a week to own.
A product uses it as it is. Anything a product adds locally must be specific to that product and say
why in the file.

Today the fleet has drifted into two shapes:

- **Two delivery models.** Dineroo rebuilds an image per version (`service-release`) and deploys it
  by writing a ledger that a host reconciler reads (`service-promote`). Batio publishes every merge
  (`service-publish`), lets Argo CD Image Updater pull the digest into development, and will release
  by retagging a digest that already ran. The second is the `platform-gitops` model; the Batio design
  itself lists "two ways on one platform" as an anti-goal.
- **Generic checks copied instead of shared.** The same actionlint and zizmor job is copied in this
  repo's `ci.yml`, in `platform-automation`'s `ci.yml` and in Batio's three repos. Batio also runs a
  Trivy source scan of its own, and `batio-app` a 120-line pull-request image build and scan.
- **Batio is outside the fleet Renovate.** `platform-automation` runs Renovate for `cgf-platform`
  and `cgf-studio` only; Batio's repos carry a `renovate.json` but no `cgf-managed` topic, and
  Renovate has never opened a pull request there. Its OSV vulnerability alerts therefore miss Batio,
  which is why Batio added Trivy.
- **No fleet alignment.** One Dineroo repo calls v3.11.0 and v4.0.1 at once.

### 1.1 What already exists and is reused, not rebuilt

| Need | Already in place | This design |
| --- | --- | --- |
| Dependency updates and known-vulnerable dependencies | Fleet Renovate in `platform-automation` (`osvVulnerabilityAlerts: true`, majors on dashboard approval, nothing auto-merged) | Extended to `cgf-dsi`; no new dependency scanner |
| Workflow audit | actionlint + zizmor, copied in three places | Extracted once into a reusable workflow |
| Image vulnerability gate, exceptions, SBOM on publish | `vulnerability-gate`, `.github/vulnerability-exceptions.json`, `anchore/sbom-action` in the publish workflows | Reused as they are; the gate fails closed |
| Guard and registry cleanup | `main-guard`, `registry-cleanup` (v4.1.0) | Unchanged |
| Signing, admission policy, secret scanning | Planned in `platform-gitops` roadmap §4.5 "Supply chain" (cosign in the reusable workflow, Kyverno, gitleaks) | The CI half of signing is done now (§7.2, §9); Kyverno and gitleaks stay in §4.5 |

## 2. Goals

1. **One golden path per product kind**, each with the same three stages:

   | Stage | Trigger | JVM service (Gradle, Spring Boot) | Container app (`Dockerfile`) |
   | --- | --- | --- | --- |
   | Validate | pull request, weekly | `service-validate` | `app-validate` (new) |
   | Publish | push to `main` | `service-publish` | `docker-publish` |
   | Release | human, `X.Y.Z` | `image-release` (new, kind-agnostic) | `image-release` |

2. **Every generic check lives once**, inside the path: workflow audit, image scan before any push
   (pull request included), main guard, registry cleanup. Dependency vulnerabilities stay with the
   fleet Renovate's OSV alerts.
3. **Short callers.** A product workflow is a call plus its product-specific jobs; target ≤ 30 lines
   per file before product jobs.
4. **Delivery is pulled by the cluster** (Argo CD, Image Updater). CI holds no cluster access and no
   write access to `platform-gitops`.
5. **The platform version and the dependencies are kept current across the fleet** by the fleet
   Renovate (ADR-007), extended to `cgf-dsi`.
6. **The workflow findings of Batio's ADR-050 (6 to 11) are closed**, and the build image is pinned
   (finding 3).

## 3. Non-goals

- A path for libraries and API contracts. `library-validate` and `library-publish` stay as they are;
  contract repos (`batio-contract`, Dineroo's `api-docs`, `event-contracts`) call the workflow audit
  only. A contract path is worth designing once two products need the same steps.
- Progressive delivery (Kargo) and signature verification at admission: platform phase 5, with the
  production cluster.
- Verifying signatures at admission in the cluster (Kyverno or equivalent): platform phase 5. Signing
  and verifying at release are in scope (§7.2, §7.3).
- A new dependency scanner: the fleet Renovate's OSV alerts cover it. Accepted cost: a vulnerable
  dependency added by a pull request of a JVM service is blocked at publication on `main` (the image
  gate), not before the merge.
- Secret scanning (gitleaks) and the admission policy (Kyverno): roadmap §4.5.
- Mobile CI (`dineroo_mobile`).
- Moving Dineroo's services now: each moves when it arrives on `platform-gitops`.
- Self-hosted runners: only past 60 % of the minutes quota, by a platform ADR.

## 4. Anti-goals

- Two delivery models living on `platform-gitops` beyond Dineroo's migration.
- Product-specific logic in this repo (ADR-001).
- A product copying a generic check because the path lacks it.
- A path that costs more CI minutes than Batio's workflows cost today.
- Breaking a Dineroo caller that has not chosen to move.

## 5. Constraints

- **GitHub Free.** 2,000 minutes a month on private repos, 500 MB of packages, no branch protection
  on private repos, and organisation secrets are not available to private repos: each product repo
  holds its own read-only `GPR_USER`/`GPR_KEY`.
- **This repo is public**: callers pass secrets explicitly, never `secrets: inherit`.
- **Fork pull requests** get a read-only `GITHUB_TOKEN` and the read-only `GPR_KEY`; no path may
  need more on a pull request.
- **Pinning**: third-party actions by commit SHA, platform workflows by release tag; this repo's
  releases are immutable.
- **One cluster node** (24 GB, shared with Dineroo) until phase 5.

## 6. Approaches considered

| | Approach | Trade-off | Outcome |
| --- | --- | --- | --- |
| A | Golden paths as reusable workflows in this repo, generic checks built in, delivery pulled by the cluster | Builds on what exists, no new tool; pipelines stay GitHub Actions YAML, while local runs already have one entry point (`./gradlew build`, `npm run verify`) | **Chosen** |
| B | Pipelines as code (Dagger), CI a thin call | Same pipeline on laptop and CI, not tied to GitHub; a new tool for the whole team, engine start-up costs free-plan minutes, small gain over Gradle/npm entry points | Rejected |
| C | A plus progressive delivery in the cluster (Kargo, admission policy) | Most complete; more components on a single shared node | Deferred to phase 5 |

## 7. Design

### 7.1 Validate

**`service-validate`** keeps its build-and-test job and gains one job:

- **`workflow-audit.yml`**: the actionlint and zizmor job that already exists in three places,
  extracted once (actionlint pinned by digest, which runs shellcheck over every `run:`; zizmor with
  offline audits, findings as annotations). Policy: today's `.github/zizmor.yml` of this repo becomes
  the default; a caller may pass `zizmor-config` to point at its own file. This repo's `ci.yml` and
  `platform-automation`'s `ci.yml` call it instead of their copies.

Batio's Trivy jobs are removed: once Batio's repos are under the fleet Renovate, its OSV alerts do
that work, as they do for Dineroo.

**`app-validate`** (new) does for a `Dockerfile` app what `docker-publish` does on `main`, without
pushing: build the image once, run the caller's `image-check` script, scan, gate. It also runs the
workflow audit. An `image-paths` input lists the files that change the image; when
a pull request touches none of them, the image job is skipped (today's `changes` job in `batio-app`).
It closes ADR-050 finding 10.

A product's own build (`npm run verify` for an app) stays the product's: `app-validate` takes a
`verify-command` input rather than knowing the stack.

**Weekly rescan.** A reusable workflow cannot carry a `schedule`, so a container app's caller keeps
`schedule: - cron: "0 5 * * 1"` next to `pull_request`; `app-validate` then rescans the image.

### 7.2 Publish

`service-publish` and `docker-publish` keep their contract (scan before push, push only the scanned
image ID, digest as output, `main-<sha>` plus the `main` alias). Changes:

- **A separate push job** holds `packages: write`; the build-and-scan job holds no write scope and
  hands over the image as a job artifact (OCI archive). Closes finding 9.
- **The gate fails closed by itself** when no report exists; `scan-report-check` folds into it.
  Closes finding 7.
- **Build records**: `DOCKER_BUILD_RECORD_RETENTION_DAYS: 7`. Closes finding 11.
- **Pinned builder** for `bootBuildImage` through an input with a pinned default (digest), so two
  builds of one commit produce the same image. Closes finding 3 at the CI end; `build-conventions`
  carries the same pin.
- **JRE check**: `image-facts` learns the current Paketo layer layout. Closes finding 8.
- **Keyless signing** (cosign, Sigstore public instance), the CI half of roadmap §4.5 brought
  forward, in the push job only, after the push:
  `cosign sign` on the digest, and `cosign attest` for the SBOM and the build provenance. The push
  job alone gets `id-token: write`; no pull request ever does. A signing failure fails the
  publication, after retries: an unsigned image would not pass the release anyway. GitHub's own
  artifact attestations are not used: on the Free, Pro and Team plans they cover public repositories
  only.

### 7.3 Release

**`image-release`** (new, kind-agnostic) implements the release step already decided for Batio:

1. takes a commit of `main` (default: the newest carrying the `dev/healthy` status) and the digest
   of its `main-<sha>` image;
2. refuses if that commit does not carry `dev/healthy`;
3. verifies the digest's signature against the **exact identity**: the platform publish workflow at a
   `v5` tag, the source repository (`cgf-dsi/<product>`), `refs/heads/main`, and the issuer
   `https://token.actions.githubusercontent.com`; never an organisation-wide pattern. The policy
   lives in this repo, with tests, so no product writes its own;
4. rescans the digest against today's vulnerability database, through the same gate;
5. adds the `vX.Y.Z` tag **without rebuilding** (registry-side tag copy);
6. cuts the GitHub Release `vX.Y.Z` with the SBOM and notes.

It is built with the paths but first used after `dev/healthy` exists (Batio F7).

`service-release`, `docker-release` and `service-promote` stay for Dineroo's current delivery, marked
**deprecated** in the README, and are removed in the major version that follows the last Dineroo
service's move. `docker-release` gets no scan of its own (finding 6): it is closed by retirement.

### 7.4 Guard and cleanup

`main-guard` and `registry-cleanup` stay as they are. The README presents them as part of every path
on the free plan.

### 7.5 Callers

The README carries one complete caller set per kind (`validate.yml`, `main.yml`, `release.yml`,
`guard.yml`, `registry-cleanup.yml`). The rule for anything else in a product workflow:

> A job that is not a call to this repo must be specific to the product, and starts with a comment
> `# Product-specific: <why>`.

Each product records its product-specific jobs in its own architecture decision (for Batio, a
« Écarts au socle » table in ADR-050). For Batio today, that is the contract copy check in
`batio-api` and `batio-app`, and `batio-contract`'s own lint, breaking-change and sync jobs.

### 7.6 Versioning and adoption

- **v5.0.0**: the paths. Major, because `service-validate` gains checks that can fail a pull request
  that passes today, and the gate becomes fail-closed. The deprecated workflows remain in v5.
- **The fleet Renovate reaches `cgf-dsi`** before Batio drops Trivy: `platform-automation` adds
  `cgf-dsi` to its organisations, the fleet App is installed there on Batio's repos, and those repos
  get the `cgf-managed` topic. Their `renovate.json` shrinks to what is specific to Batio: the shared
  policy already brings `config:recommended`, digest pinning and the tag pin of this repo.
- **Batio** moves first, in one pull request per repo, each proving the path on a fork pull request.
- **Dineroo**: the fleet Renovate opens the v5 bump; ADR-007 requires dashboard approval for a major,
  so nothing moves without a person. A service may adopt v5 validate before it moves its delivery.
- **A platform ADR** (`platform-gitops`, ADR-015 "Golden paths and the delivery model") records the
  target: publish on `main`, deploy by digest pulled by the cluster, release by retag. Dineroo's
  ledger model is the exception until its migration.

## 8. Success criteria

- Every image published on `main` carries a keyless signature and an SBOM attestation; `image-release`
  refuses an unsigned digest and one signed by any other identity (tests in `tests/`).

- Each generic check exists once, in this repo, with tests in `tests/` like the existing actions;
  this repo and `platform-automation` call `workflow-audit` instead of their copies.
- The fleet Renovate has opened its "Dependency updates" dashboard in each of Batio's repos.
- `batio-api`, `batio-app`, `batio-contract`: every job is a call to this repo or carries
  `# Product-specific`; no copied audit or scan remains.
- A pull request from a fork to `batio-api` and to `batio-app` is green end to end, and the run's
  token has no write scope.
- Monthly CI minutes for Batio's repos do not rise (December 2026 is the baseline).
- The README shows each path and its callers; the deprecated workflows say what replaces them.

## 9. Decided by the porteur

- **Keyless signing, accepted on 21/12/2026**, knowing its cost: every signature adds a permanent,
  public entry to Sigstore's transparency log (Rekor) carrying the organisation and repository names,
  the workflow path, the branch, the commit SHA and the time of publication. The code and the images
  stay private. In exchange there is no signing key to store, leak or rotate, which matters here
  because the organisation sends repository secrets to fork pull requests.
- **The safeguard that makes it sound** is the exact-identity verification of §7.3: a pattern as
  loose as "issued by GitHub" or "any repo of `cgf-dsi`" would let any workflow in the organisation
  sign an image that passes.
- **What a signature does not prove**: that the code is good. Review, `main-guard` and SHA pinning
  stay in place.

## 10. Calls made in this design (check them)

- No dependency scanner of our own: the fleet Renovate's OSV alerts, extended to `cgf-dsi`
  (porteur's review, 21/12/2026: improve what exists, do not rebuild it).
- `app-validate` runs the product's `verify-command` instead of knowing Node.
- The push job receives the image as an OCI archive artifact, kept 1 day and deleted after the push:
  on the free plan, artifacts and packages share one storage quota.
- Contract repos call `workflow-audit` only; no contract path in v5.
- v5.0.0 keeps the deprecated workflows; their removal waits for Dineroo.
