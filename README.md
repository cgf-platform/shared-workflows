# shared-workflows

Reusable GitHub Actions workflows for CGF platform services. Product-neutral by
[ADR-001][adr]: this repo owns *how* a service is built, verified and published,
and nothing product-specific.

Public on purpose. A private repo on a free-plan organisation cannot expose a
reusable workflow to another organisation — `actions/permissions/access` reaches
only `organization` (same-org) or `enterprise` — and the failure surfaces as a
misleading *"workflow was not found"*. See ADR-001 Amendment 1.

**Because it is public, callers must pass secrets explicitly. Never
`secrets: inherit`.** The `workflow_call.secrets` block is the boundary: it is
what guarantees this repo sees two credentials rather than a caller's entire
secret set.

## Usage

A JVM service repo adds two caller workflows, split along a privilege boundary:
`validate` (pull requests, no write scope) and `release` (post-merge, publishes).
Promotion and Dockerfile apps use the other two reusable workflows, see
[Inputs](#inputs).

### `.github/workflows/validate.yml`

```yaml
name: Validate

on:
  pull_request:
    branches: [ master, feature/**, epic/** ]

jobs:
  validate:
    permissions:
      contents: read
      packages: read
      actions: read
    uses: cgf-platform/shared-workflows/.github/workflows/service-validate.yml@v3.10.0
    with:
      service-name: order-service
    secrets:
      GPR_USER: ${{ secrets.GPR_USER }}
      GPR_KEY: ${{ secrets.GPR_KEY }}
```

No write scope — `actions: read` is required by the SARIF upload and is
read-only. The one credential is `GPR_USER`/`GPR_KEY`, the same pair the release
uses, and it must be a **read-only** (`read:packages`) token: code that runs in
`./gradlew build` on a PR branch can read it. It is needed because the
`build-conventions` plugin lives in the `cgf-platform` organisation, which a
service's `GITHUB_TOKEN` cannot read — GitHub Packages answers it with a 404.

The secrets are optional: without them the job falls back to `GITHUB_TOKEN`, which
resolves `dineroo-event-contracts` but resolves the plugin only from a warm Gradle
cache, so a `build-conventions` version bump fails validation until a release has
run. Call this workflow from `pull_request` only, never `pull_request_target`.

### `.github/workflows/release.yml`

```yaml
name: Release

on:
  push:
    branches: [ master ]

jobs:
  release:
    permissions:
      contents: read
      packages: write
      security-events: write
      actions: read
    uses: cgf-platform/shared-workflows/.github/workflows/service-release.yml@v3.10.0
    with:
      image-name: order-service
    secrets:
      GPR_USER: ${{ secrets.GPR_USER }}
      GPR_KEY: ${{ secrets.GPR_KEY }}
```

Exposes `digest` and `image` as outputs. Consume the digest; never a tag.

### Publishing every push to `main`, without a version

A product that deploys every merge to a development environment, and releases later
by retagging a digest that already ran rather than by rebuilding, calls
`service-publish` on `main` instead of `service-release`:

```yaml
name: Main

on:
  push:
    branches: [ main ]

jobs:
  publish:
    permissions:
      contents: read
      packages: write
      id-token: write
      actions: write
    uses: cgf-platform/shared-workflows/.github/workflows/service-publish.yml@v4.1.0
    with:
      image-name: order-service
    secrets:
      GPR_USER: ${{ secrets.GPR_USER }}
      GPR_KEY: ${{ secrets.GPR_KEY }}
```

A Dockerfile app calls `docker-publish.yml` the same way, with no secrets, and may pass
`image-check: scripts/verify-image.sh`. Both build the image once, scan it, and only
then push it as `main-<sha>`, sign it and move the `main` alias. They expose `image` and
`digest`; consume the digest. They refuse to run from any ref but `refs/heads/main`.

The caller grants all four permissions above, as the ceiling of the called workflow's
jobs: `packages: write` pushes, `id-token: write` is for the keyless signing of the
pushed digest and the attestation of its SBOM (the push job only), and `actions: write`
lets the push job delete the hand-over artifact. A caller that grants less fails at
startup. Each workflow has two jobs. `build` holds `contents: read` and `packages: read`
and no registry login: the caller's Gradle build, Dockerfile and image check run there,
and the read-only `GPR_*` pair is given to that job only. It hands the scanned image over
as a run artifact (`image-<run id>-<attempt>`, one day), reports the artifact's ID, and
records the image ID. It also generates the SBOM of that image (SPDX JSON), keeps it as
the artifact `sbom-<image-name>.spdx.json` for 7 days, and reports its ID. `push` holds
the write scopes and no secret of the caller, and runs none of the caller's code: it
loads the artifact, refuses to log in unless the loaded image has the recorded ID,
pushes, signs the pushed digest, attests the SBOM to it, moves `main`, and deletes the
image's artifact (not the SBOM's). What is isolated is the registry credential: nothing
the caller's code starts can read it, because it exists only in a job that code never runs
in. The build job still decides what is scanned; the ID check catches an archive that is
not the image it recorded, not a compromised build job.

Every published digest is signed with cosign, keyless, and carries its SBOM as a signed
SPDX attestation. There is no signing key to store, leak or rotate: the push job's OIDC
token buys a short-lived certificate from Sigstore's public Fulcio. The cost is public and
permanent: each signature and each attestation is an entry in Sigstore's public
transparency log (Rekor), carrying the organisation and repository names, the workflow
path, the branch, the commit SHA and the time of publication. The images and the code stay
private. Signing runs after the push and before `main` moves, three attempts each, so
`main`, which the image updater deploys, only ever names a signed digest. A failure fails
the job with `main` still on the previous image (`main-<sha>` is pushed, unsigned;
"Re-run failed jobs" signs it and moves `main`), and verification refuses an unsigned
image. What a signature does not prove is that the code is good: review, `main-guard` and
SHA pinning stay in place.

To check a digest, call the `verify-signature` action with the digest, the repository that
published it (`cgf-dsi/<name>` or `cgf-studio/<name>`), the publish workflow
(`service-publish` or `docker-publish`) and the major (default `5`). It accepts only the
platform publish workflow at a release tag of that major, for that repository, on a push
to `main`, issued by GitHub's OIDC provider: an exact identity, not "any workflow of the
organisation", which would let any workflow sign an image that passes. The policy is
`.github/actions/verify-signature/policy.py`, with its tests, so that no product writes its
own. The caller logs in to `ghcr.io` first; the action takes no credential. With the optional
`sbom-output` (a path), it also writes the SPDX document of the verified attestation there:
the SBOM of the digest that was checked, not a file fetched beside it.

"Re-run failed jobs" works on a failed publication, a signing failure included: the push
job downloads the artifacts by the IDs the build job reported, which hold for the whole
run, not by name (the name carries the attempt number, which a re-run increments). The
image's artifact is deleted by the push job's last step, so a push that failed part-way
can be re-run until the artifact expires, one day after the build.

Both use the GitHub Actions cache (Gradle's, Buildx's `type=gha`). The cache is safe
only while no workflow that runs with the default branch's cache scope
(`pull_request_target`, `workflow_run`) executes untrusted code in the caller's repo.

Publications of one image queue in the order their calling jobs start. A caller whose
workflow runs other jobs before `publish` also sets `concurrency` on that workflow
(`group: main-${{ github.ref }}`, `cancel-in-progress: false`); otherwise an older
commit whose earlier jobs ran longer can publish last and move `main` backwards.

### Validating a Dockerfile app before the merge

`app-validate` is the pull-request stage of `docker-publish`: the same build, image check,
scan and gate, without the push, so a vulnerable image fails in the pull request and not
after the merge. It also runs the app's own verify command and the workflow audit.

```yaml
name: Validate

on:
  pull_request:
  schedule:
    - cron: '0 5 * * 1'   # new vulnerabilities are published without any change

jobs:
  validate:
    permissions:
      contents: read
    uses: cgf-platform/shared-workflows/.github/workflows/app-validate.yml@v4.1.0
    with:
      verify-command: npm run verify
      node-version: '24'
      image-check: scripts/verify-image.sh
      image-paths: |
        ^Dockerfile$
        ^src/
```

No secrets, and no write scope: nothing is pushed and no registry login is made. The image
is built when one `image-paths` pattern matches a path the pull request changes, and on
every scheduled run; without `image-paths` it is built every time. The caller sets its own
`concurrency`. Call it from `pull_request`, never `pull_request_target`.

### Guarding `main` on the free plan

GitHub's free plan has no branch protection in private repositories. A product that works
from forks, where only the CTO merges, adds `main-guard`, which checks after the fact:

```yaml
name: Main guard

on:
  push:
    branches: [ main ]
  workflow_dispatch:
    inputs:
      sha:
        description: Full SHA of the commit to check
        required: true

jobs:
  guard:
    permissions:
      contents: read
      pull-requests: read
      checks: read
      issues: write
    uses: cgf-platform/shared-workflows/.github/workflows/main-guard.yml@v4.1.0
    with:
      sha: ${{ inputs.sha }}
```

On a push it checks every commit in `before...after`: each must come from a pull request
merged into the branch, all of whose check runs completed without failing. The check
runs judged are the pull request's own, on its head commit; a pull request with no check
run (its path filters skipped every workflow) passes. A pull request merged while its
checks were still running is not let through: the guard waits up to 20 minutes for them
(the job's timeout is 30), then judges them, and flags the commit `PENDING_CHECKS` if one
is still running. Each commit that fails gets one issue labelled `main-guard` (the label
is created if missing; a commit with an open issue gets no second one), and the job
fails. Check names and pull request titles appear in the issue as code, so they can
neither format it nor mention anyone. After a force push every commit new to the branch
is checked, with a warning; a `before` commit GitHub does not know fails the job; a push
that deletes the branch checks nothing. A manual run checks the one commit given. It
reads the API only; nothing from the caller's repository runs.

### Keeping the registry within the free plan

```yaml
name: Registry cleanup

on:
  schedule:
    - cron: "23 4 * * 1"
  workflow_dispatch:

jobs:
  cleanup:
    permissions:
      packages: write
      statuses: read
    uses: cgf-platform/shared-workflows/.github/workflows/registry-cleanup.yml@v4.1.0
    with:
      package-name: order-service
```

`registry-cleanup` deletes the package versions last updated more than `max-age-days`
(30) ago whose tags are all `main-*`, or that have none, and the cosign signature and SBOM
attestation of an image it deletes (tag `sha256-<image digest>`, with `:` as `-`; the older
`.sig`, `.att` and `.sbom` tags too). The signature of an image that is kept, a release
included, stays. It is a dry run unless `dry-run: false`: the run summary lists what
would go and nothing is deleted. Switching to real deletion is a separate, later step,
once a dry run's summary has been read and the Admin role below checked:

```yaml
    with:
      package-name: order-service
      dry-run: false
```

Deleting
with the `GITHUB_TOKEN` also needs the calling repository to hold the **Admin** role on
the package (package settings, *Manage Actions access*). GitHub documents that a
repository whose workflow publishes a package is granted that role; with a reusable
publish workflow, check on the package's settings that the calling repository holds it
before the first `dry-run: false`. Without it the delete is refused and the job names the
setting. GitHub documents deletion with the `GITHUB_TOKEN` as a public preview.

### Releasing an image that ran healthy

`image-release` promotes an image that already ran healthy in development to `vX.Y.Z`,
without rebuilding it. It is first used once the cluster reports the commit status
`dev/healthy` on the commits of `main`; until then there is nothing for it to release. The
caller is a manual workflow, run from `main` by the person who releases:

```yaml
name: Release

on:
  workflow_dispatch:
    inputs:
      version: { description: "Version, 1.2.3", required: true }
      commit: { description: "Commit to release (empty: the newest that ran healthy)", required: false, default: "" }

jobs:
  release:
    permissions:
      contents: write
      packages: write
      statuses: read
    uses: cgf-platform/shared-workflows/.github/workflows/image-release.yml@v4.1.0
    with:
      image-name: order-service
      version: ${{ inputs.version }}
      commit: ${{ inputs.commit }}
      publish-workflow: service-publish
```

The `check` job, which writes nothing, finds the commit (the newest of the last 100 commits of
`main` whose latest `dev/healthy` status is `success`, or the full SHA given, which must be
one of them and healthy), reads the digest of `ghcr.io/<owner>/<image-name>:main-<sha>`, and
refuses the version if `refs/tags/vX.Y.Z` or the registry tag `vX.Y.Z` exists or the version
has a GitHub Release: a tag is never moved, and the `release` job asks again right before the
copy, for a tag created since. It then verifies the digest's signature and SBOM
attestation against the exact identity of the platform publish workflow for the calling
repository (the `verify-signature` action; the repository is never an input), scans the
digest again against today's vulnerability database, and gates (`high`, fixable findings only,
exceptions from the file `exceptions-file` names, read at the released commit through the API,
without a checkout: a missing file means no exceptions, any other API error fails the job). Only then does the `release` job, which alone holds the write scopes,
copy the tag registry-side (`docker buildx imagetools create`, so the tag names the very digest
that was signed, scanned and gated, which is read back and compared) and create the GitHub
Release `vX.Y.Z` at the chosen commit with the verified SBOM attached. Nothing is built.

Inputs: `image-name` (required, a package name as in `registry-cleanup`), `version` (required,
`1.2.3`, no leading `v`), `commit` (empty: the newest healthy commit), `publish-workflow`
(required, `service-publish` or `docker-publish`), `exceptions-file`
(`.github/vulnerability-exceptions.json`; the path given to the publish workflow). Outputs `digest` (the released
`sha256:...`, the deployment identity) and `tag`. No secrets. Callers grant `contents: write`,
`packages: write` and `statuses: read`, and nothing more; the workflow's own permissions are
empty and `check` takes the read scopes only. Releases of one repository run one at a time,
and none is cancelled. A run that fails before the tag copy can be re-run. If the `release`
job fails after the copy, the registry tag names the verified digest and a re-run is refused,
because the tag exists: create the GitHub Release `vX.Y.Z` by hand at the released commit
(the run's log names it), with the SBOM of that run's `sbom-release-*` artifact, or release
the next version.

## Inputs

**`service-validate`** — `service-name` (required), `java-version` (empty: read
`javaVersion` from the service's `gradle.properties`, fall back to `21`),
`timeout-minutes` (`30`), `zizmor-config` (empty: the default policy of `workflow-audit`,
below; otherwise a path in the caller's repo). Secrets (optional, read-only): `GPR_USER`,
`GPR_KEY`. Besides the build, it runs `workflow-audit` (below) over the caller's own
workflows and actions, so a service no longer keeps a copy of that job; the audit asks for
`contents: read`, already part of the grant.

**`service-release`** — `image-name` (required), `version` (required),
`java-version` (empty, as above), `severity-cutoff` (`high`),
`vulnerability-exceptions-file` (`.github/vulnerability-exceptions.json`),
`enable-code-scanning` (`false`), `generate-sbom` (`true`, informational, never
blocks), `publish-latest` (`false`), `timeout-minutes` (`45`).

**`service-promote`** — `image-name`, `version` (`1.2.3` or `v1.2.3`),
`environment` (`staging`, or `prod`: production is never the default),
`ledger-repo` (`cgf-studio/dineroo-deployment`). Writes
`environments/<environment>/<service>.yaml`. Secret: `LEDGER_TOKEN`.

**`docker-release`** — `image-name`, `version`, `build-args`, `context`, `platforms`.
For Dockerfile apps such as the Next.js frontends.

**`service-publish`** — `image-name` (required), `java-version` (empty, as above),
`builder` (the Paketo `builder-noble-java-tiny`, pinned by digest: two builds of one
commit use one builder, and Renovate bumps the pin), `severity-cutoff` (`high`),
`vulnerability-exceptions-file` (`.github/vulnerability-exceptions.json`),
`timeout-minutes` (`45`, the build job; the push job has 15). Secrets (optional,
read-only): `GPR_USER`, `GPR_KEY`. Outputs `image`, `digest`. Needs the Spring Boot
Gradle plugin 4.1 or later: the builder reaches `bootBuildImage` through `--builder`, and
the `org.opencontainers.image.source` and `.revision` labels reach Paketo's image-labels
buildpack through `bootBuildImage --environment` (`BP_OCI_SOURCE`, `BP_OCI_REVISION`);
the job fails if the image lacks them.

**`docker-publish`** — `image-name` (required), `context` (`.`), `image-check` (empty:
path of an executable script in the app repo, run before the scan and the push with
`IMAGE` set to the local image, which is also its first argument; the path must be
relative and resolve inside the checkout, so an absolute path or a `..` or symlink
escape fails the job before anything runs), `severity-cutoff`,
`vulnerability-exceptions-file`, `timeout-minutes` (`30`). Outputs `image`, `digest`.
No secrets.

**`app-validate`** — `verify-command` (empty: no verify job; otherwise a shell command run
from the repo root), `node-version` (empty: no Node setup; otherwise the verify job runs
`npm ci` first and writes a CycloneDX SBOM, artifact `sbom-client`, after the command),
`image-paths` (empty: the image job always runs; otherwise extended regular expressions,
one per line, matched with `grep -E` against the changed paths; write the anchors
yourself), `context` (`.`), `image-check`, `severity-cutoff` and
`vulnerability-exceptions-file` (as `docker-publish`), `zizmor-config` (as
`service-validate`). No secrets. Callers grant `contents: read`. The image job runs on a
scheduled call whatever `image-paths` says.

**`main-guard`** — `sha` (empty: every commit of the push; a full commit SHA on a manual
run, and only that commit). No secrets. Callers grant `contents: read`,
`pull-requests: read`, `checks: read`, `issues: write`.

**`registry-cleanup`** — `package-name` (required), `max-age-days` (`30`), `dry-run`
(`true`). No secrets. Callers grant `packages: write` and `statuses: read`; deleting also
needs the Admin role on the package (see [Usage](#keeping-the-registry-within-the-free-plan)).

**`image-release`** — `image-name`, `version`, `commit` (empty), `publish-workflow`
(`service-publish` or `docker-publish`), `exceptions-file`
(`.github/vulnerability-exceptions.json`). Outputs `digest`, `tag`. No secrets, never
`secrets: inherit`. Callers grant `contents: write`, `packages: write`, `statuses: read`; the
workflow refuses any run that is not on `main`, a pull request's included (see
[Usage](#releasing-an-image-that-ran-healthy)).

**`workflow-audit`** — `zizmor-config` (empty: the policy that ships beside the
[`workflow-audit`](.github/actions/workflow-audit/) action, which hash-pins third-party
actions and ref-pins this repo's own; otherwise a path in the caller's repo), `collect`
(`default`, zizmor's `--collect`). Runs actionlint, pinned by digest, then zizmor, over the
caller's workflows and actions; both report even when the first fails. No secrets.
Callers grant `contents: read`. The action is the same audit as a step, for a job that
already has its own checkout.

**`library-validate`** / **`library-publish`** — for Gradle libraries and plugins
published to GitHub Packages (`build-conventions`, `platform-starters`,
`platform-catalog`, `platform-migrations`). `library-validate` is read-only PR CI
(`library-name`, `java-version`, `timeout-minutes`). `library-publish` is the manual,
versioned release (`library-name`, `version`): build, publish, then tag, so a tag
never names an unpublished version. The library's build reads `releaseVersion` and
publishes with the `USERNAME`/`TOKEN` environment variables.

**Package credentials on a free plan.** `GITHUB_TOKEN` reaches only the calling repository's own
packages. A library whose build reads another repository's private package (`platform-catalog`
checking the starters, `build-conventions` reading the catalog) must pass `GPR_USER` / `GPR_KEY`:
two classic personal access tokens (fine-grained tokens do not support GitHub Packages): a read-only one
(`read:packages`, secret `GPR_KEY`) for validation, and a separate one with `write:packages` (secret
`GPR_PUBLISH_KEY`) for releases only, because a pull-request build runs branch code that can read its
secrets. Pass them explicitly, never `secrets: inherit`.

**One JDK source.** `java-version` is optional everywhere. Left empty, the
[`setup-jvm`](.github/actions/setup-jvm/) action reads `javaVersion` from
`gradle.properties`, the same property the `build-conventions` plugin uses for the
Gradle toolchain and the Paketo JRE, so a JDK upgrade is one line in the service.

### Accepting a finding for a limited time

When a finding is fixed upstream but the fix has not reached your image yet -- the
usual case is a Go stdlib CVE in the Paketo buildpack helpers, which stays red until
Paketo rebuilds -- record an exception in the service repo instead of lowering
`severity-cutoff`:

```json
[
  {
    "id": "GO-2026-6613-stdlib",
    "owner": "your-name",
    "reason": "Fixed in Go 1.27.2 (2026-10-08); Paketo has not rebuilt its buildpack helpers yet.",
    "expires": "2026-10-25"
  }
]
```

`id` is exactly the ID in the gate's table and matches that one finding (every
location of it). The run summary keeps listing accepted findings with owner and
expiry. After `expires` (inclusive) the finding blocks again; a malformed file fails
the release rather than being ignored. Delete the entry once the fix lands.

## Design rules

**Build once, promote many.** The release job runs `build` and `bootBuildImage`
in one Gradle invocation, so the image is packaged from the output that was just
tested. The published **digest** is the deployment identity; tags are aliases for
humans. Nothing downstream may rebuild.

**The validate path holds no write scope.** Its only credential is the read-only
`GPR_*` pair that resolves packages; nothing it holds can publish or deploy. This
rules out `dorny/test-reporter` and similar, which need `checks: write`;
results go to the run summary instead, rendered by
[`jvm-report`](.github/actions/jvm-report/).

**Assert, don't claim.** The release reads the buildpack's own metadata to report
whether the image contains a JDK or a JRE. Seven `-PBP_*` flags in a previous
version never reached the buildpack, so images shipped a full JDK under a step
named "JRE" and nothing caught it.

**A blocked release must explain itself.** The scan reports and the gate decides,
as separate steps. Grype's own failure is one line naming no CVE, and its findings
are only visible through code scanning -- so when the SARIF upload fails, a release
is blocked with no way to see why. The gate always writes the finding table to the
run summary first.

**Scan before push, and fail closed.** The publish workflows build into the runner's
engine, record the image ID, scan and gate in a `build` job that holds no write scope,
and hand the image over as a run artifact. Only then does a separate `push` job, the
only one with a registry credential, load it, check that the loaded image has the
recorded ID, log in and push it; `main` moves last, and only to the digest just pushed;
the artifact is then deleted. The gate fails closed by itself: a scan that left no
report, an unreadable one or one that is not SARIF fails it, so a scan that wrote nothing
cannot read as "nothing found". The registry credential is isolated by the job boundary
(see [Usage](#publishing-every-push-to-main-without-a-version)), not by the order of
steps within one job.
[`tests/test_publish_order.py`](tests/test_publish_order.py) parses the workflows and
fails if the push job stops needing the build job, if the build job gets a registry
login or a registry write it recognises (listed in the test) or more than read
permissions, if the push job writes to the registry other than by the push and then the
`main` alias, if the ID record, the scan, the gate and the hand-over leave that order, if
the scan or the gate carries an `if:`, if the load stops checking the recorded ID before
the login, if `main` could move before the digest is signed and its SBOM attested, or if
a step from the scan to the `main` alias could fail without stopping the job.
`docker-release` predates this rule and pushes without a scan; see the
[changelog](CHANGELOG.md).

**A cleanup deletes only what it can prove is disposable.** `registry-cleanup` deletes a
version only when it is older than the cutoff, every tag it carries is `main-*` or the
signature tag of an image that is not kept in the run (or it has none), it is not the
most recent image whose commit carries `dev/healthy`, and no kept image index references
it. A signature tag is exactly `sha256-` and 64 lowercase hex digits, optionally with
`.sig`, `.att` or `.sbom`; a lookalike is an unknown tag and keeps the version. The
signature of a kept image (a release, the `dev/healthy` image, an image too young to
delete) is never deleted, and deleting an image deletes its signature in the same run.
Any other tag (`v1.2.3`, `main`, `latest`) keeps the version, and so do tags GitHub did
not report. Whenever anything would be deleted, every kept version's manifest is read, so
a tagged child of a kept index is kept too. An image index it needs and cannot read, a
commit GitHub does not know that could be the `dev/healthy` one, or a timestamp it cannot
read stops the job before anything is deleted; indexes go before their manifests, so a
run stopped half-way leaves orphans, never a broken tagged image.

**Everything is pinned.** Third-party actions by commit SHA with a version
comment; consumers pin this repo by immutable tag. There is deliberately no
moving `v2` alias — a moving tag is `@master` with better manners.

## Repository layout

```
.github/
  actions/
    setup-jvm/                wrapper validation + JDK (from gradle.properties) + Gradle cache
    jvm-report/               JUnit + JaCoCo -> run summary; uploads HTML reports
    image-facts/              size, platform, run-as user, JDK-vs-JRE, buildpacks
    vulnerability-gate/       renders Grype SARIF, then gates on severity; no report fails it
    image-check/              runs an app's image check script, confined to its checkout
    main-guard/               classifies pushed commits, opens a `main-guard` issue per bad one
    registry-cleanup/         deletes old main-* package versions, keeps what may deploy
    find-healthy-commit/      the newest commit of main that carries dev/healthy, or the one asked for
    validate-release-version/ strict semver check + "release must be new", env-only
    verify-signature/         exact-identity check of a digest's cosign signature and SBOM attestation; can write the SBOM
    workflow-audit/           actionlint + zizmor over the checkout, with the default zizmor policy
  workflows/
    service-validate.yml      PR build and workflow audit, no write scope
    service-release.yml       build once, scan, SBOM, publish, GitHub Release
    service-promote.yml       write a released digest to the deploy ledger (staging or prod)
    docker-release.yml        the same release flow for Dockerfile apps
    service-publish.yml       every push to main: build once, scan, push main-<sha> and main
    docker-publish.yml        the same publication for Dockerfile apps
    app-validate.yml          PR build, check and scan of a Dockerfile app's image, no push
    main-guard.yml            every push to main: flag commits without a green, merged PR
    registry-cleanup.yml      scheduled: delete main-* images older than 30 days (dry run first)
    image-release.yml         manual: tag the digest that ran healthy as vX.Y.Z, verified, no rebuild
    library-validate.yml      PR build for a Gradle library
    library-publish.yml       manual versioned publish of a Gradle library
    workflow-audit.yml        actionlint + zizmor over the caller's workflows and actions
    ci.yml                    this repo's own CI (not reusable)
tests/                        behaviour tests: helper scripts, publish order, audit, validate paths, release refs
```

Composite actions are referenced as `cgf-platform/shared-workflows/.github/actions/<name>@<tag>`,
not `./.github/actions/<name>` — inside a reusable workflow a relative path
resolves against the *caller's* checkout, not this repo. [`ci.yml`](.github/workflows/ci.yml),
which nothing calls, is the exception: it audits with the local `workflow-audit`.

`jvm-report/summarize.py` is a real file rather than an embedded `run:` block so
it can be read, run and tested locally:

```bash
cd <service-repo> && SERVICE_NAME=order-service python3 path/to/summarize.py
```

## Checks on this repo

Every service runs code from here, so a mistake in a workflow is a fleet-wide
incident. [`ci.yml`](.github/workflows/ci.yml) runs on every pull request:

- `python3 -m unittest discover -s tests -v`, the behaviour tests for the helper scripts,
  the order of the publish steps, the pins of the audit, the read-only validate paths and
  the release script's refs. The workflow tests parse the files with Ruby's standard YAML
  library, which the runner image ships (Python's has none); without `ruby` they fail
  rather than skip.
- **actionlint** (which also runs shellcheck over every `run:` block), pinned by digest, and
  **zizmor**, a security audit of workflows and composite actions, both through the local
  [`workflow-audit`](.github/actions/workflow-audit/) action, so a change to the audit is
  audited by itself. Policy:
  [`zizmor.yml`](.github/actions/workflow-audit/zizmor.yml). Inputs, secrets and the actor
  reach scripts through `env:`, never `${{ }}` interpolation into a `run:` block.
- A check that every internal ref, to a composite action or to a reusable workflow, points
  at one version.

## Cutting a release

```bash
./scripts/release.sh v3.10.0          # rewrite internal refs, commit, tag
./scripts/release.sh v3.10.0 --check  # verify only
```

The reusable workflows reference their own composite actions and reusable workflows by
tag, and GitHub allows no expressions in `uses:`. So a release must rewrite those
references, and forgetting means the new workflow silently loads the *previous* release's
code — a failure with no error message. The script does the rewrite, proves it
landed, then tags. Do not tag by hand.

## Versioning

See [CHANGELOG.md](CHANGELOG.md). Semantics are the usual ones with one addition
worth stating plainly:

> **Tightening a gate is a MAJOR**, even though no input or signature changes.
> Moving the Grype cutoff from `critical` to `high` alters nothing in the
> interface and turns green builds red across every consumer.

[adr]: https://github.com/cgf-platform/platform-gitops/blob/main/docs/adr/ADR-001-platform-vs-product-repositories.md
