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

CGF builds, checks, publishes, releases and promotes software one way, shared by every
product: a golden path for each kind of product, each with the same four stages. A product
calls its path as it is.

| Stage | Trigger | JVM service (Gradle, Spring Boot) | Container app (`Dockerfile`) |
| --- | --- | --- | --- |
| Validate | pull request; weekly, for an app | `service-validate` | `app-validate` |
| Publish | push to the default branch | `service-publish` | `docker-publish` |
| Release | a person, `X.Y.Z` | `image-release` | `image-release` |
| Promote | a person, a version and an environment | `image-promote` | `image-promote` |

Every generic check lives once, inside the path: the workflow audit (actionlint and
zizmor) and the [scan for committed secrets](#scanning-for-committed-secrets) (gitleaks) in
both validate workflows, and the image scan before any push, which `app-validate` runs on
the pull request and the publish workflows run before the push.
[`main-guard`](#guarding-main-on-the-free-plan) and
[`registry-cleanup`](#keeping-the-registry-within-the-free-plan) complete every path on
GitHub's free plan. Dependency vulnerabilities stay with the fleet Renovate's OSV alerts.
Published images are signed, and checked at release. Verifying signatures at admission in
the cluster (Kyverno) is not done here: it is [roadmap §4.5, "Supply chain"][roadmap] of
`platform-gitops`.

**Use a path as it is.** A job in a product's workflow that is not a call to this repo
must be specific to the product, and starts with a comment that says why:

```yaml
jobs:
  # Product-specific: the copy of the API contract must match the contract repository
  contract:
    runs-on: ubuntu-latest
```

A check that a path lacks belongs in this repo, not copied into the product.

**Call every workflow by its release tag, `@v6.3.0`, never by branch or commit SHA.** For
`service-publish` and `docker-publish` this is a contract, not a style. The keyless
signature records the workflow ref exactly as the caller wrote it, and `image-release`
accepts only `@refs/tags/v5.<minor>.<patch>`. An image published by a workflow called at
`@main` or at a commit SHA carries a valid signature that `image-release` refuses, and the
failure shows at the first release, weeks later. A tool that rewrites `uses:` refs to
commit SHAs must leave these two alone. This repo's releases are immutable, so a tag is as
fixed as a SHA.

**`main` or `master`: the repository's default branch.** The paths publish and release from
the default branch, whatever it is called. `service-publish`, `docker-publish` and
`image-release` read it from the API (the
[`default-branch`](.github/actions/default-branch/) action) and refuse any other ref, and
the signature names it, exactly, for each repository. The examples below say `main`; a
repository whose default branch is `master` writes `master` in their `branches:`. The image
tags say `main` either way (`main-<sha>`, the alias `main`): they name what the default
branch published, not the branch. A repository that changes its default branch can no
longer release the images it published before, since their signature names the old branch.

### A JVM service

Six caller workflows. Their first four are the path; the last two stand in for what the
free plan lacks on a private repository.

`.github/workflows/validate.yml`, on every pull request, with no write scope:

```yaml
name: Validate

on:
  pull_request:

jobs:
  validate:
    permissions:
      contents: read
      packages: read
      actions: read
    uses: cgf-platform/shared-workflows/.github/workflows/service-validate.yml@v6.3.0
    with:
      service-name: order-service
    secrets:
      GPR_USER: ${{ secrets.GPR_USER }}
      GPR_KEY: ${{ secrets.GPR_KEY }}
```

`.github/workflows/main.yml`, on every push to `main`:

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
    uses: cgf-platform/shared-workflows/.github/workflows/service-publish.yml@v6.3.0
    with:
      image-name: order-service
    secrets:
      GPR_USER: ${{ secrets.GPR_USER }}
      GPR_KEY: ${{ secrets.GPR_KEY }}
```

`.github/workflows/release.yml`, run by hand from the default branch by the person who
releases (see [Releasing a published image](#releasing-a-published-image)):

```yaml
name: Release

on:
  workflow_dispatch:
    inputs:
      version: { description: "Version, 1.2.3", required: true }
      commit: { description: "Commit to release (empty: the one that main names)", required: false, default: "" }

jobs:
  release:
    permissions:
      contents: write
      packages: write
    uses: cgf-platform/shared-workflows/.github/workflows/image-release.yml@v6.3.0
    with:
      image-name: order-service
      version: ${{ inputs.version }}
      commit: ${{ inputs.commit }}
      publish-workflow: service-publish
```

`.github/workflows/promote.yml`, run by hand by the person who deploys (see
[Promoting a release to an environment](#promoting-a-release-to-an-environment)). The
environments are those that the GitOps repository has a folder for:

```yaml
name: Promote

on:
  workflow_dispatch:
    inputs:
      version: { description: "Released version, 1.2.3 or v1.2.3. Blank: picked for you, see Promoting a release", required: false }
      environment: { description: "Environment", type: choice, options: [ prod ] }

jobs:
  promote:
    permissions:
      contents: read
      packages: read
    uses: cgf-platform/shared-workflows/.github/workflows/image-promote.yml@v6.3.0
    with:
      image-name: order-service
      version: ${{ inputs.version }}
      environment: ${{ inputs.environment }}
      gitops-repository: cgf-studio/dineroo-gitops
      app-client-id: ${{ vars.PROMOTE_APP_CLIENT_ID }}
    secrets:
      PROMOTE_APP_PRIVATE_KEY: ${{ secrets.PROMOTE_APP_PRIVATE_KEY }}
```

`.github/workflows/guard.yml` (see [Guarding `main`](#guarding-main-on-the-free-plan)):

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
    uses: cgf-platform/shared-workflows/.github/workflows/main-guard.yml@v6.3.0
    with:
      sha: ${{ inputs.sha }}
```

`.github/workflows/registry-cleanup.yml` (see
[Keeping the registry within the free plan](#keeping-the-registry-within-the-free-plan)):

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
    uses: cgf-platform/shared-workflows/.github/workflows/registry-cleanup.yml@v6.3.0
    with:
      package-name: order-service
```

### A container app

The same six files. `guard.yml`, `registry-cleanup.yml` and `promote.yml` are the JVM
service's, with the app's own `package-name` and `image-name`. The other three differ.

`.github/workflows/validate.yml`, on every pull request and weekly, with no write scope:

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
    uses: cgf-platform/shared-workflows/.github/workflows/app-validate.yml@v6.3.0
    with:
      verify-command: npm run verify
      node-version: '24'
      image-check: scripts/verify-image.sh
      image-paths: |
        ^Dockerfile$
        ^src/
```

`.github/workflows/main.yml`, on every push to `main`, with no secrets:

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
    uses: cgf-platform/shared-workflows/.github/workflows/docker-publish.yml@v6.3.0
    with:
      image-name: web-app
      image-check: scripts/verify-image.sh
```

`.github/workflows/release.yml`, run by hand from the default branch by the person who
releases, with no secrets:

```yaml
name: Release

on:
  workflow_dispatch:
    inputs:
      version: { description: "Version, 1.2.3", required: true }
      commit: { description: "Commit to release (empty: the one that main names)", required: false, default: "" }

jobs:
  release:
    permissions:
      contents: write
      packages: write
    uses: cgf-platform/shared-workflows/.github/workflows/image-release.yml@v6.3.0
    with:
      image-name: web-app
      version: ${{ inputs.version }}
      commit: ${{ inputs.commit }}
      publish-workflow: docker-publish
```

## The paths in detail

### Validating a JVM service

`service-validate` builds and tests the service with no write scope — `actions: read` is
required by the SARIF upload and is read-only. The one credential is `GPR_USER`/`GPR_KEY`,
the same pair a publication uses, and it must be a **read-only** (`read:packages`) token:
code that runs in `./gradlew build` on a PR branch can read it. It is needed because the
`build-conventions` plugin lives in the `cgf-platform` organisation, which a service's
`GITHUB_TOKEN` cannot read — GitHub Packages answers it with a 404.

The secrets are optional: without them the job falls back to `GITHUB_TOKEN`, which
resolves `dineroo-event-contracts` but resolves the plugin only from a warm Gradle
cache, so a `build-conventions` version bump fails validation until a publication has
run. Call this workflow from `pull_request` only, never `pull_request_target`.

Beside the build it runs the [workflow audit](#inputs) over the caller's own workflows and
actions, on every pull request, so a service keeps no copy of that job. A pull request that
introduces an actionlint or zizmor finding fails validation. The audit also
[scans the tree for committed secrets](#scanning-for-committed-secrets). It asks for
`contents: read`, already part of the grant.

### Publishing every push to `main`, without a version

`service-publish` for a Spring Boot service and `docker-publish` for a Dockerfile app run
on every push to `main` and publish the image as `main-<sha>`, without a version. A
product releases later by retagging a published digest, never by rebuilding
([`image-release`](#releasing-a-published-image)).

`docker-publish` takes no secrets, and may be given an `image-check` script such as
`scripts/verify-image.sh`. Both build the image once, scan it, and only then push it as
`main-<sha>`, sign it and move the `main` alias. They expose `image` and `digest`; consume
the digest. They refuse to run from any ref but the repository's default branch.

The caller grants all four permissions above, as the ceiling of the called workflow's
jobs: `packages: write` pushes, `id-token: write` is for the keyless signing of the
pushed digest and the attestation of its SBOM (the push job only), and `actions: write`
lets the push job delete the hand-over artifact. A caller that grants less fails at
startup. Each workflow has three jobs. `branch` holds `contents: read` alone and refuses a
run that is not on the default branch, before any code of the caller runs: it reads the
branch with the job's token, which never reaches the build job. `build`, which needs it,
holds `contents: read` and `packages: read`
and no registry login: the caller's Gradle build, Dockerfile and image check run there,
and the read-only `GPR_*` pair is given to that job only. It hands the scanned image
over as a run artifact (`image-<run id>-<attempt>`, one day), reports the artifact's ID,
and records the image ID. It also generates the SBOM of that image (SPDX JSON), keeps it
as the artifact `sbom-<image-name>.spdx.json-<run id>-<attempt>` for 7 days, and reports
its ID: the name carries the attempt so that a re-run of the job can upload it again.
`push` holds the write scopes and no secret of the caller, and runs none of the caller's
code: it loads the artifact, refuses to log in unless the loaded image has the recorded
ID, pushes, signs the pushed digest, attests the SBOM to it, moves `main`, and deletes
the image's artifact (not the SBOM's). What is isolated is the registry credential:
nothing the caller's code starts can read it, because it exists only in a job that code
never runs in. The build job still decides what is scanned; the ID check catches an
archive that is not the image it recorded, not a compromised build job.

Every published digest is signed with cosign, keyless, and carries its SBOM as a signed
SPDX attestation. There is no signing key to store, leak or rotate: the push job's OIDC
token buys a short-lived certificate from Sigstore's public Fulcio. The cost is public and
permanent: each signature and each attestation is an entry in Sigstore's public
transparency log (Rekor), carrying the organisation and repository names, the workflow
path, the branch, the commit SHA and the time of publication. The images and the code stay
private. Signing runs after the push and before `main` moves, three attempts each, so
`main`, which the image updater deploys, only ever names a signed digest. A failure fails
the job with `main` still on the previous image (`main-<sha>` is pushed, unsigned;
"Re-run failed jobs" signs it, and moves `main` only forward, see below), and
verification refuses an unsigned image. What a signature does not prove is that the code is
good: review, `main-guard` and SHA pinning stay in place.

`main` only moves forward. Before it moves, the push job reads the commit that `main`
names now (the `org.opencontainers.image.revision` label of its image) and asks GitHub how
the commit just published relates to it. If that commit is ahead of it, or the same, `main`
moves. If it is behind, or the two have diverged, the image is pushed and signed, `main`
stays where it is, a notice says so, and the job succeeds: a run that finishes late, or a
failed run that is re-run after a newer commit has published, never puts older code back on
`main`. With no `main` yet, or one that names no commit, `main` moves. An error from the
registry or from GitHub fails the job, rather than move `main` blindly.

After a history rewrite on the default branch (a force push, a purge), the `main` alias may
name a commit that is outside the new history. A publication then leaves `main` in place
(the two have diverged), or fails loudly when GitHub no longer knows that commit, and so
does every later one: `main` must be repaired by hand. Point it at the digest of a current
`main-<sha>` image, for example with
`docker buildx imagetools create --prefer-index=false --tag <image>:main <image>@<digest>`.

To check a digest, call the `verify-signature` action with the digest, the repository that
published it (`cgf-dsi/<name>`, `cgf-studio/<name>` or `cgf-platform/<name>`), the publish
workflow (`service-publish` or `docker-publish`) and the major (default `6`, this
release's). It accepts only the platform publish workflow at a release tag of that major,
for that repository, on a push to its default branch (`branch`, `main` unless given;
`image-release` passes the one it read), issued by GitHub's OIDC provider: an exact
identity, not "any workflow of the organisation", which would let any workflow sign an image
that passes. This is why the publish workflows must be called by release tag (see
[Usage](#usage)). The policy is `.github/actions/verify-signature/policy.py`, with its
tests, so that no product writes its own. The caller logs in to `ghcr.io` first; the action
takes no credential. With the optional `sbom-output` (a path), it also writes the SPDX
document of the verified attestation there: the SBOM of the digest that was checked, not a
file fetched beside it.

"Re-run failed jobs" works on a failed publication, a signing failure included: the push
job downloads the artifacts by the IDs the build job reported, which hold for the whole
run, not by name (the name carries the attempt number, which a re-run increments). The
image's artifact is deleted by the push job's last step, so a push that failed part-way
can be re-run until the artifact expires, one day after the build.

Both use the GitHub Actions cache (Gradle's, Buildx's `type=gha`). The cache is safe
only while no workflow that runs with the default branch's cache scope
(`pull_request_target`, `workflow_run`) executes untrusted code in the caller's repo.

Publications of one image queue in the order their calling jobs start, and a publication
that is running is never cancelled. GitHub keeps one queued run behind a running one: when
a newer publication arrives, the queued one is dropped, and the newer commit is the one
published. A caller whose workflow runs other jobs before `publish` also sets `concurrency`
on that workflow (`group: main-${{ github.ref }}`, `cancel-in-progress: false`);
otherwise an older commit whose earlier jobs ran longer can publish last. `main` then
stays on the newer commit, by the rule above, and the older image is pushed and signed but
not deployed.

### Validating a Dockerfile app before the merge

`app-validate` is the pull-request stage of `docker-publish`: the same build, image check,
scan and gate, without the push, so a vulnerable image fails in the pull request and not
after the merge. It also runs the app's own verify command and the workflow audit, which
includes the [scan for committed secrets](#scanning-for-committed-secrets). See
[A container app](#a-container-app) for its caller.

No secrets, and no write scope: nothing is pushed and no registry login is made. The image
is built, checked, scanned and gated on every event except a pull request whose changes
match no `image-paths` pattern. The weekly run, a merge group and a manual run therefore
always scan it, since new vulnerabilities are published without any change, and without
`image-paths` it is built every time. The caller sets its own `concurrency`. Call it from
`pull_request`, never `pull_request_target`.

### Scanning for committed secrets

The workflow audit of both validate workflows scans the checked-out tree for passwords,
keys and tokens with [gitleaks](https://github.com/gitleaks/gitleaks), a third check
beside actionlint and zizmor. It runs on every pull request, even when an earlier check
failed, so one run reports all of them, and any finding fails the job. GitHub's free plan
has no secret scanning on a private repo, and this scan is what stands in for it.

- **What it reads**: the files as checked out, as the Trivy filesystem scan did, not the
  git history. A secret that was committed and then deleted is not found, and is not safe:
  rotate it. Each finding is printed as one error annotation from its rule, file, line and
  fingerprint, and from nothing else: `::error file=src/Settings.java,line=12,title=gitleaks
  github-pat::`. A template that reads no `Secret`, `Match` or `Line` field prints it, and
  `--redact` stays on besides. The scan does not use `--verbose`, which prints the text
  around a finding and redacts only that finding's own secret, so a neighbouring password or
  token would reach the log.
- **How it runs**: the CLI, from its official image `ghcr.io/gitleaks/gitleaks` pinned by
  tag and digest (the fleet Renovate bumps it), with no network and the checkout mounted
  read-only. It is not `gitleaks/gitleaks-action`, which needs a paid licence for an
  organisation. It asks for no permission beyond `contents: read`.
- **A false positive**, such as a test fixture: put a `.gitleaks.toml` at the root of the
  repo, and the scan uses it. **It must start with `[extend]` and `useDefault = true`**: a
  `.gitleaks.toml` without them replaces gitleaks' default rules, which then find nothing,
  and the scan would pass on a repo full of secrets. So the audit refuses such a file, and
  a file it cannot parse, before gitleaks runs: the step fails with an error on
  `.gitleaks.toml` that says how to fix it (or opt out, below). It refuses a second config
  beside it too (`.gitleaks.json`, `.gitleaks.yaml` and the other extensions gitleaks'
  loader tries, which reads `.json` before `.toml`), and it gives gitleaks the checked file
  with `--config`, so no other file and no environment variable of the runner can change the
  policy. Allow the path:

  ```toml
  [extend]
  useDefault = true

  [[allowlists]]
  description = "fake credentials of the parser tests"
  paths = ['''src/test/resources/fixtures/''']
  ```

  For one finding, a `.gitleaksignore` at the root lists the fingerprint named in its
  annotation (`src/test/Fixture.java:generic-api-key:12`), and a `gitleaks:allow` comment on
  the line allows that line. These files are reviewed with the rest of the pull request, so an
  exception is a visible decision.
- **What it does not see**, as gitleaks is set up:
  - a file named `.gitleaks.toml`, in any directory, is never scanned, so a secret can sit
    there unseen;
  - two findings of one rule on one line share a fingerprint, so one `.gitleaksignore` entry
    allows both;
  - archives (`.zip`, `.tar`) are not opened;
  - the git history is not scanned, only the tree.
- **Opt out**: `secret-scan: false` on the call of `service-validate`, `app-validate` or
  `workflow-audit` skips the scan. Nothing else of the audit changes. Any other value keeps
  the scan.

### Guarding `main` on the free plan

GitHub's free plan has no branch protection in private repositories. A product that works
from forks, where only the CTO merges, adds `main-guard`, which checks after the fact
(its caller is `guard.yml`, above).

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

`registry-cleanup` (its caller is `registry-cleanup.yml`, above) deletes a package version
only when it was last updated more than `max-age-days` (30) ago and it is one of two
things. The first is a version whose tags are all `main-*`, or that has none. The second is
the cosign signature and SBOM attestation of an image that is not kept: tagged
`sha256-<image digest>`, with `:` as `-` (the older `.sig`, `.att` and `.sbom` tags too).
An image it deletes takes its signature with it in the same run, after the image. The
signature of an image that is no longer in the package at all is deleted in the same run
too. A signature too young to delete waits for a later run, and the signature of an image
that is kept, a release included, stays. It is
a dry run unless `dry-run: false`: the run summary lists what would go and nothing is
deleted. Switching to real deletion is a separate, later step, once a dry run's summary
has been read and the Admin role below checked:

```yaml
    with:
      package-name: order-service
      dry-run: false
```

Deleting with the `GITHUB_TOKEN` also needs the calling repository to hold the **Admin**
role on the package (package settings, *Manage Actions access*). GitHub documents that a
repository whose workflow publishes a package is granted that role; with a reusable
publish workflow, check on the package's settings that the calling repository holds it
before the first `dry-run: false`. Without it the delete is refused and the job names the
setting. GitHub documents deletion with the `GITHUB_TOKEN` as a public preview.

### Releasing a published image

`image-release` promotes an image that was published from the default branch to `vX.Y.Z`,
without rebuilding it. The caller is a manual workflow, run from the default branch by the
person who releases (`release.yml`, above; `publish-workflow` names the workflow that
published the image).
It asks no commit status: since `platform-gitops` ADR-018 a release no longer waits for an
environment to report the commit healthy, as staging proves a release before Promote
takes it to prod.

The `check` job, which writes nothing, finds the commit (the
[`release-commit`](.github/actions/release-commit/) action): the full SHA given, which
must be one of the last 100 commits of the default branch, or by default the commit that
the alias `main` names, the newest image that was published, signed and attested, read the way
[`main-alias`](.github/actions/main-alias/) reads it. With no commit given, a `main` that
names no commit, or one outside those 100, is refused. It then reads the digest of
`ghcr.io/<owner>/<image-name>:main-<sha>`, and refuses the version if `refs/tags/vX.Y.Z`
or the registry tag `vX.Y.Z` exists or the version has a GitHub Release: a tag is never
moved, and the `release` job asks again right before the copy, for a tag created since.
It also refuses a version that is not above every published release, compared as numbers
(`2.10.0` is above `2.9.0`; tags that are not `vX.Y.Z` are left out): a number never says
older than the code it releases. A repository with no release yet takes any version.
It then verifies the digest's signature and SBOM attestation against the exact identity of
the platform publish workflow for the calling repository (the `verify-signature` action;
the repository is never an input), scans the digest again against today's vulnerability
database, and gates it: `high`, fixable findings only, with the exceptions from the file
`exceptions-file` names, read at the released commit through the API, without a checkout
(a missing file means no exceptions, any other API error fails the job).

The release gate is fixed at `high`, whatever `severity-cutoff` the publication used, so a
release is never more lenient than a publication at the default. An image published at
`critical` can be refused here for a fixable `high` finding.

Only then does the `release` job, which alone holds the write scopes, check that the SBOM
it will attach is an SPDX document (a release that cannot attach its SBOM does not start),
copy the tag registry-side (`docker buildx imagetools create`, so the tag names the very
digest that was signed, scanned and gated, which is read back and compared) and create
the GitHub Release `vX.Y.Z` at the chosen commit with the verified SBOM attached. Nothing
is built.

Inputs: `image-name` (required, a package name as in `registry-cleanup`), `version`
(required, `1.2.3`, no leading `v`), `commit` (empty: the one that `main` names),
`publish-workflow` (required, `service-publish` or `docker-publish`), `exceptions-file`
(`.github/vulnerability-exceptions.json`; the path given to the publish workflow).
Outputs `digest` (the released `sha256:...`, the deployment identity) and `tag`. No
secrets. Callers grant `contents: write` and `packages: write`, and nothing more; the workflow's own permissions are empty and `check` takes the read scopes
only.

Releases of one repository run one at a time. A release that is running is never
cancelled, but GitHub drops a release that is still queued behind it when a newer one is
started, so start the next release once the previous one has finished. A run that fails
before the tag copy can be re-run. If the `release` job fails after the copy, the registry
tag names the verified digest and a re-run is refused, because the tag exists. Recover by
hand: create the GitHub Release at the released commit (the `check` job's log names the
commit and the digest), with the SBOM of that run's `sbom-release-<run id>-<attempt>`
artifact (kept 7 days), or release the next version:

```bash
gh release create vX.Y.Z path/to/sbom.spdx.json \
  --target <commit> --title vX.Y.Z --generate-notes
```

### Promoting a release to an environment

`image-promote` deploys a released version to one environment by writing it to the
tenant's GitOps repository, which Argo CD syncs (`platform-gitops` ADR-018). It builds
nothing and tags nothing. The caller is a manual workflow (`promote.yml`, above), run by
the person who deploys.

The `check` job, which writes nothing, checks the names, takes the version as `1.2.3` or as
the tag `v1.2.3`, and refuses a version that is not a published GitHub Release of the
calling repository: a candidate `main-<sha>` never is one. It then reads the digest that the
release tag names in the registry.

Left blank, the version is picked:

| Run from | The version is |
|---|---|
| the default branch, with `healthy-in` | the one that environment has now, staging for prod |
| the default branch, without it | the highest published release |
| a release tag, picked in "Use workflow from" (the Tags tab) | that tag |
| another branch | refused |

A run from a tag uses the workflow file as it was at that tag, so a tag cut before the
repository had this Promote runs the one of its time: run from the default branch instead. To
read the version another environment has, and only then, `check` uses the key of the tenant's
Promote App, for a token that reads the GitOps repository.

The `promote` job needs `check`, holds no scope of the
`GITHUB_TOKEN`, and alone writes with the key of the tenant's Promote App. It mints a token for the
GitOps repository only, with `contents: write` only, which expires within the hour and is
revoked when the job ends, checks that repository out with it, and writes
`apps/<image-name>/envs/<environment>/version.yml` through the
[`gitops-promote`](.github/actions/gitops-promote/) action. The one line of that file that
names the image becomes `<image>:vX.Y.Z@<digest>`, and every other byte is kept. The commit,
`deploy(<environment>): <image-name> vX.Y.Z`, is the App's bot's, and names who ran Promote
and the run.

- **Promoting the version already there writes nothing**, and the run succeeds.
- **An environment with no folder for the service is refused**: a Promote never creates one.
  It is opened by a change to the GitOps repository.
- **The services of a tenant push to the same branch.** A push refused because another commit
  got there first is rebased and tried again, up to five times, waiting longer each time. A
  rebase that conflicts, because another commit changed the same file, stops with nothing
  pushed. Any other refusal stops at once.
- **Rollback** is a Promote of the earlier version.
- **With `healthy-in`, the version must have been healthy in that environment first**: a commit of the
  GitOps repository named its digest there, and has the status `<healthy-in>/healthy/<image-name>`,
  which that environment's Argo CD gives. The [`gitops-healthy`](.github/actions/gitops-healthy/)
  action reads it. A version that the target environment already had passes: going back never waits.
  A Promote with a choice of environments asks it for prod only:
  `healthy-in: ${{ inputs.environment == 'prod' && 'staging' || '' }}`.

**The tenant's Promote App.** One per tenant, owned by the tenant's organisation and
installed on its GitOps repository only, with the repository permission *Contents: read and
write*, plus *Commit statuses: read* for callers that give `healthy-in`, nothing else, and no
webhook. Its private key is a repository secret,
`PROMOTE_APP_PRIVATE_KEY`, of each calling repository: on GitHub's free plan a private
repository reads no organisation secret. Its Client ID is not a secret; a repository
variable, or the ID itself, will do. Whoever can push to a calling repository can use the
key and write any folder of the GitOps repository: the lock is write access to the calling
repositories. GitHub's workload federation, which mints the token without a key, is not
used yet: it is in public preview, and an App takes at most 10 of its policies, one per
calling repository.

Inputs: `image-name` (required, a package name of one segment, which is also the service's
folder `apps/<image-name>`), `version` (optional, `1.2.3` or `v1.2.3`; blank, see above), `environment`
(required, no default), `healthy-in` (optional, an environment), `gitops-repository` (required, `owner/name`), `app-client-id`
(required). Secret: `PROMOTE_APP_PRIVATE_KEY`. Outputs `digest`, `tag` and `commit` (the
commit pushed to the GitOps repository, empty when nothing was written). Callers grant
`contents: read` and `packages: read`, and nothing more; the workflow's own permissions are
empty, and the `promote` job's too.

Promotes of one environment of a repository run one at a time. A Promote that is running is
never cancelled, but GitHub drops one that is still queued behind it when a newer one is
started. A failed run can be re-run: it writes nothing that is already there.

## Deprecated: delivery by rebuilding

Three workflows serve Dineroo's current delivery, which rebuilds an image for each version
and deploys it by writing a ledger that a host reconciler reads. They stay in v5, unchanged
in behaviour, and are **deprecated**: they are removed in the major version that follows
the last Dineroo service's move to `platform-gitops`. A caller that has not chosen to move
keeps working: none of the three changes in v5, except that the vulnerability gate
`service-release` shares with the paths now fails when the scan left no report. A product
that is new, or moves, uses the golden path above instead.

| Deprecated | Replaced by |
| --- | --- |
| `service-release` (build, scan, publish `vX.Y.Z`, GitHub Release) | `service-publish` on every push to `main`, then `image-release` |
| `docker-release` (the same for a Dockerfile app) | `docker-publish`, then `image-release`; it also pushes with no scan, which retirement closes |
| `service-promote` (writes the deploy ledger) | `image-promote`, which writes the version to the tenant's GitOps repository, which Argo CD syncs |

The callers of these three are Dineroo's and keep the form they have in v4. The
permissions, inputs and secrets each one needs are in the "Callers must grant" comment at
the head of its workflow file (for `service-release`,
`.github/workflows/service-release.yml`), not repeated here: a product that adopts a path
calls `service-publish` and `image-release` instead. `service-release` exposes `digest` and
`image` as outputs; consume the digest, never a tag.

## Inputs

**`service-validate`** — `service-name` (required), `java-version` (empty: read
`javaVersion` from the service's `gradle.properties`, fall back to `21`),
`timeout-minutes` (`30`), `zizmor-config` (empty: the default policy of `workflow-audit`,
below; otherwise a path in the caller's repo), `secret-scan` (`true`; `false` skips the
[scan for committed secrets](#scanning-for-committed-secrets) of the audit). Secrets
(optional, read-only): `GPR_USER`, `GPR_KEY`. Besides the build, it runs `workflow-audit`
(below) over the caller's own workflows and actions, so a service no longer keeps a copy of
that job; the audit asks for `contents: read`, already part of the grant. Callers grant
`contents: read`, `packages: read` and `actions: read`.

**`service-release`** (deprecated) — `image-name` (required), `version` (required),
`java-version` (empty, as above), `severity-cutoff` (`high`),
`vulnerability-exceptions-file` (`.github/vulnerability-exceptions.json`),
`enable-code-scanning` (`false`), `generate-sbom` (`true`, informational, never
blocks), `publish-latest` (`false`), `timeout-minutes` (`45`).

**`service-promote`** (deprecated) — `image-name`, `version` (`1.2.3` or `v1.2.3`),
`environment` (`staging`, or `prod`: production is never the default),
`ledger-repo` (`cgf-studio/dineroo-deployment`). Writes
`environments/<environment>/<service>.yaml`. Secret: `LEDGER_TOKEN`.

**`docker-release`** (deprecated) — `image-name`, `version`, `build-args`, `context`,
`platforms`. For Dockerfile apps such as the Next.js frontends.

**`service-publish`** — `image-name` (required), `java-version` (empty, as above),
`builder` (the Paketo `builder-noble-java-tiny`, pinned by digest: two builds of one
commit use one builder and its buildpacks, and Renovate bumps the pin; the run image is
resolved by tag when the image is built, not pinned; `--builder` overrides any builder the
service's build script sets), `severity-cutoff` (`high`),
`vulnerability-exceptions-file` (`.github/vulnerability-exceptions.json`),
`timeout-minutes` (`45`, the build job; the push job has 30). Secrets (optional,
read-only): `GPR_USER`, `GPR_KEY`. Outputs `image`, `digest`. Callers grant
`contents: read`, `packages: write`, `id-token: write` and `actions: write`. Needs the
Spring Boot Gradle plugin 4.1 or later: the builder reaches `bootBuildImage` through
`--builder`, and the `org.opencontainers.image.source` and `.revision` labels reach
Paketo's image-labels buildpack through `bootBuildImage --environment` (`BP_OCI_SOURCE`,
`BP_OCI_REVISION`); the job fails if the image lacks them.

**`docker-publish`** — `image-name` (required), `context` (`.`), `image-check` (empty:
path of an executable script in the app repo, run before the scan and the push with
`IMAGE` set to the local image, which is also its first argument; the path must be
relative and resolve inside the checkout, so an absolute path or a `..` or symlink
escape fails the job before anything runs), `severity-cutoff`,
`vulnerability-exceptions-file`, `timeout-minutes` (`30`, the build job; the push job's
is fixed at 30 too). Outputs `image`, `digest`. No secrets. Callers grant `contents: read`,
`packages: write`, `id-token: write` and `actions: write`.

**`app-validate`** — `verify-command` (empty: no verify job; otherwise a shell command run
from the repo root), `node-version` (empty: no Node setup; otherwise the verify job runs
`npm ci` first and writes a CycloneDX SBOM, artifact `sbom-client-<run id>-<attempt>`,
after the command), `image-paths` (empty: the image job always runs; otherwise extended
regular expressions, one per line, matched with `grep -E` against the changed paths; write
the anchors yourself), `context` (`.`), `image-check`, `severity-cutoff` and
`vulnerability-exceptions-file` (as `docker-publish`), `zizmor-config` and `secret-scan`
(as `service-validate`). No secrets. Callers grant `contents: read`. The image job runs on
every event except a pull request whose changes miss `image-paths`: a scheduled call, a
merge group or a manual run builds and scans the image whatever `image-paths` says.

**`main-guard`** — `sha` (empty: every commit of the push; a full commit SHA on a manual
run, and only that commit). No secrets. Callers grant `contents: read`,
`pull-requests: read`, `checks: read`, `issues: write`.

**`registry-cleanup`** — `package-name` (required), `max-age-days` (`30`), `dry-run`
(`true`). No secrets. Callers grant `packages: write` and `statuses: read`; deleting also
needs the Admin role on the package (see
[Keeping the registry](#keeping-the-registry-within-the-free-plan)).

**`image-release`** — `image-name`, `version`, `commit` (empty), `publish-workflow`
(`service-publish` or `docker-publish`), `exceptions-file`
(`.github/vulnerability-exceptions.json`). Outputs `digest`, `tag`. No secrets, never
`secrets: inherit`. Callers grant `contents: write` and `packages: write`; the workflow
refuses any run that is not on the default branch, a pull request's included. The gate is
`high`, with no input to change it (see
[Releasing a published image](#releasing-a-published-image)).

**`workflow-audit`** — `zizmor-config` (empty: the policy that ships beside the
[`workflow-audit`](.github/actions/workflow-audit/) action, which hash-pins third-party
actions and ref-pins this repo's own; otherwise a path in the caller's repo), `collect`
(`default`, zizmor's `--collect`), `secret-scan` (`true`: after the two, scan the checked-out
tree for committed secrets with gitleaks, see
[Scanning for committed secrets](#scanning-for-committed-secrets); `false` skips it; the
action takes the strings `true` and `false`). Runs actionlint, pinned by digest, then
zizmor, over the caller's workflows and actions, then the secret scan; each reports even
when an earlier one failed. No secrets. Callers grant `contents: read`. The action is the
same audit as a step, for a job that already has its own checkout.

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
recorded ID, log in and push it; `main` moves last, only to the digest just pushed and
signed, and only forward; the artifact is then deleted. The gate fails closed by itself:
a scan that left no report, an unreadable one or one that is not SARIF fails it, so a
scan that wrote nothing cannot read as "nothing found". The registry credential is
isolated by the job boundary (see
[Publishing every push to `main`](#publishing-every-push-to-main-without-a-version)),
not by the order of steps within one job.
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
    main-alias/               decides whether `main` may move: forward only, never behind
    registry-cleanup/         deletes old main-* package versions, keeps what may deploy
    default-branch/           refuses a run off the repository's default branch, main or master
    release-commit/           the commit to release: the one asked for, or the one `main` names
    validate-release-version/ strict semver check + "release must be new", env-only
    verify-signature/         exact-identity check of a digest's cosign signature and SBOM attestation; can write the SBOM
    gitops-promote/           writes one version in a GitOps checkout, commits and pushes it, rebasing on a race
    gitops-healthy/           refuses a version that was never healthy in the environment before
    workflow-audit/           actionlint + zizmor + gitleaks over the checkout, with the default zizmor policy
  workflows/
    service-validate.yml      PR build and workflow audit, no write scope
    service-publish.yml       every push to the default branch: build, scan, push main-<sha>, sign, move main
    docker-publish.yml        the same publication for Dockerfile apps
    app-validate.yml          PR build, check and scan of a Dockerfile app's image, no push
    image-release.yml         manual: tag a published digest as vX.Y.Z, verified, no rebuild
    image-promote.yml         manual: write a released vX.Y.Z@digest to an environment of the GitOps repository
    main-guard.yml            every push to main: flag commits without a green, merged PR
    registry-cleanup.yml      scheduled: delete main-* images older than 30 days (dry run first)
    workflow-audit.yml        actionlint + zizmor over the caller's workflows and actions, and a secret scan
    library-validate.yml      PR build for a Gradle library
    library-publish.yml       manual versioned publish of a Gradle library
    service-release.yml       deprecated: build once, scan, SBOM, publish, GitHub Release
    service-promote.yml       deprecated: write a released digest to the deploy ledger (staging or prod)
    docker-release.yml        deprecated: the same release flow for Dockerfile apps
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
  reach scripts through `env:`, never `${{ }}` interpolation into a `run:` block. The same
  action also scans this repo's tree for committed secrets with gitleaks, so the tests
  that hold a made-up token write it in two pieces.
- A check that every internal ref, to a composite action or to a reusable workflow, points
  at one version.

## Cutting a release

```bash
./scripts/release.sh v6.1.0          # rewrite internal refs, commit, tag
./scripts/release.sh v6.1.0 --check  # verify only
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
[roadmap]: https://github.com/cgf-platform/platform-gitops/blob/main/docs/platform-roadmap.md#45--supply-chain
