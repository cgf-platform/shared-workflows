# shared-workflows changelog

Consumers pin an immutable `vX.Y.Z` tag. There is no moving `v1` alias by design —
a moving tag is `@master` with better manners. Renovate opens the bump PRs.

**MAJOR** — an input or secret is removed or renamed; an optional input becomes
required; a caller must grant a new permission; **or a gate is tightened such that
a previously-passing build can now fail**. That last case is the one teams miss.
**MINOR** — a new optional input with a safe default, or a step that cannot fail an
existing green build. **PATCH** — a fix restoring intended behaviour.

---

## v6.3.0

**Added**
- **`image-promote` picks the version when none is typed on the default branch**: the one that
  `healthy-in` has now, staging for a Promote to prod, or else the highest published release. Such a
  run was refused before. From a release tag a blank version is still that tag, and from any other
  branch it is still refused. What is picked goes through the same checks as a typed version.
- **`validate-release-version` takes `default-branch`**, blank by default, for the same.

A caller changes only its tag. No input, secret or permission changes.

## v6.2.0

**Added**
- **`image-promote` takes `healthy-in`**, the environment in which a version must have been healthy
  before it goes to another: `staging` for a Promote to prod. The proof is the status that staging's
  Argo CD gives the commit of the GitOps repository (`gitops-healthy`). Blank by default, so nothing
  changes for a caller that does not ask. A caller that does needs *Commit statuses: read* on its
  tenant's Promote App.

## v6.1.0

**Added**
- **`image-release` and `verify-signature` accept the repositories of `cgf-platform`**, as they do
  those of `cgf-dsi` and `cgf-studio`. The platform publishes images too, `keycloak-platform`
  first, and its Release would have been refused. The identity stays exact: a signature is still
  checked against the one repository that released the image.

A caller changes only its tag. No input, secret or permission changes.

---

## v6.0.1

**Fixed**
- **`image-release` refused every image that the v6 publish workflows signed.** It verifies the
  signature through the `verify-signature` action, whose default `major` was still `5`: the
  identity it required was `service-publish.yml@refs/tags/v5.*`, while v6.0.0 signs as
  `@refs/tags/v6.0.0`. The default is now `6`. Found by event-stream-service's first Release on
  v6.0.0 (2026-12-26), which stopped at "no matching CertificateIdentity"; nothing was tagged
  or released.
- **`scripts/release.sh` now writes that default**, as the major of the version it releases, and
  `--check` refuses to tag a tree where it differs. A test holds the repository's own tree to
  it, so a major release cannot leave it behind again.

**After upgrading:** a Release verifies images signed by the v6 publish workflows only. An image
that `main` names and that a v5 workflow published must be published again under v6 first: any
push to the default branch does it.

A caller changes only its tag. No input, secret or permission changes.

---

## v6.0.0

Two lessons of dineroo-website's pilot on v5.5.1 (2026-12-25): a release went out as `v2.1.1`
after `v2.2.0`, from newer code, and *Promote to k3s* could not be run from the release tag the
way compose's *Promote* always could.

**Breaking — why this is MAJOR**
- **`image-release` refuses a version that is not above every published release** of the
  calling repository, compared as numbers (`2.10.0` is above `2.9.0`); tags that are not
  `vX.Y.Z` are left out, and a repository with no release takes any version. A release that
  passed on v5, a lower number cut after a higher one, now fails with `Version not newer`
  and names the highest release. No input or permission changes: the gate is tightened, so
  the release is MAJOR (see *Versioning*). In this fleet only a mistyped number is refused,
  as every product has one line of versions; a fix for an older line would now need a
  version above the newest.
- If GitHub cannot list the releases, the release is refused with what GitHub said: an
  outage is never read as "no release yet".

**Added**
- **`image-promote` takes the release tag the run started from when `version` is blank.**
  `version` becomes optional (default blank). Started from a tag picked in "Use workflow
  from", with no version typed, it promotes that tag; a typed version still wins; a blank
  version from a branch is refused with `No version`, saying how to pick one. A caller makes
  its own `version` input optional to use it (README, *Promote*); a caller that keeps it
  required is unaffected.
- **`validate-release-version` has two optional inputs:** `order` (`any`, the default, or
  `ascending`) and `fallback-ref` (blank, the default, or the run's `github.ref`). Their
  defaults keep its other callers as they were.

**Upgrading from v5:** move every `@v5.x.y` reference to `@v6.0.0`. Nothing else is needed.
To promote from a tag, make the caller's `version` input of *Promote to k3s* not required.

---

## v5.5.1

The first publication of a JVM service on v5.5.0 (mock-server, 2026-12-25) failed at the
vulnerability gate on two findings in glibc, which the run image of Paketo's builder 0.0.246
carries. Builder 0.0.248 names a run image that fixes them.

**Changed**
- **`service-publish` builds with Paketo `builder-noble-java-tiny` 0.0.248** (was 0.0.246),
  still pinned by digest, as the default of the input `builder`. Its run image,
  `ubuntu-noble-run-tiny` 0.0.181, fixes `CVE-2026-146837` and `CVE-2026-146838` (`libc6`
  2.39-0ubuntu8.13). It is the newest builder past the fleet's three-day `minimumReleaseAge`
  on 2026-12-27. A caller that passes `builder` itself is unaffected.

**Not fixed by any builder yet:** two findings in Paketo buildpack helpers that every builder
up to 0.0.250 carries, `GO-2026-7038-stdlib` (`ca-certificates` 3.14.8, Go 1.27.4) and
`GO-2026-7051-golang.org/x/net` (`jvm-vendors` 1.3.0, x/net 0.63.0). Until a builder fixes
them, a JVM service accepts them for a limited time in its
`.github/vulnerability-exceptions.json` (README, "Accepting a finding for a limited time").

**Migrating**

A caller changes only its tag. No input, secret or permission changes.

---

## v5.5.0

The golden paths publish and release from the repository's default branch, `main` or `master`,
whatever it is called. Until v5.4.0 they ran from `main` only, and refused a repository whose
default branch is `master`, as nine of Dineroo's eleven services are. A caller on `main` sees no
difference.

**Changed**
- **`service-publish` and `docker-publish` have a third job, `branch`**, which the build job needs.
  It holds `contents: read` alone, reads the default branch from the API and refuses any other
  ref, before any code of the caller runs. It replaces the build job's first step, which accepted
  `refs/heads/main` only. The build job still holds no token: reading the branch takes one, and
  the job boundary keeps it there.
- **`image-release` runs from the default branch**, searches the commit among the last 100 of
  that branch, and verifies the signature against it.
- **The identity of a signature names the default branch of its repository**, exactly:
  `--certificate-github-workflow-ref=refs/heads/<branch>`, one branch for one repository, never
  "`main` or `master`". `verify-signature` and `release-commit` take an optional `branch`
  (default `main`), which `image-release` passes.

**New**
- **`default-branch`**, the composite action that reads the default branch, refuses a run that is
  not on it, and gives back its name. A name that is not a plain branch name is refused before it
  is used.

**Not changed:** the image tags still say `main` (`main-<sha>`, the alias `main`): they name what
the default branch published, not the branch.

**Migrating**

A caller changes its tag. A repository whose default branch is `master` triggers its publication
on pushes to `master` (`branches: [ master ]`). A repository that changes its default branch can
no longer release the images it published before, since their signature names the old branch.

---

## v5.4.0

A release no longer waits for `dev/healthy` (`platform-gitops` ADR-018: staging proves a
release, before Promote takes it to prod). No cluster posts that status since ADR-019 removed
the development environment, so `image-release` could release nothing. It cannot fail a
release that passed before.

**Changed**
- **`image-release` releases the commit that the alias `main` names** when `commit` is empty:
  the newest image that was published, signed and attested, which `main` only reaches after
  that, and never backwards. A `commit` given must be one of the last 100 commits of `main`, as
  before, but carry no status. `main-<sha>` must still be published, and the signature, the
  attestation, the rescan and the gate are unchanged. The check job no longer asks
  `statuses: read`, and the GitHub Release no longer says that the commit ran healthy in
  development.
- **The `release-commit` action replaces `find-healthy-commit`**, which is removed with its
  tests: no workflow uses it any more. It reads what `main` names with `main-alias`'s own
  code, so that the two never disagree on it.

**Not changed:** `registry-cleanup` still keeps the most recent image whose commit carries
`dev/healthy`. With no such status, it keeps by its other rules, and the image that `main`
names keeps its tag, so it is never deleted.

**Migrating**

A caller changes its tag and may drop `statuses: read` from its `release.yml`; a caller that
keeps it is unaffected.

---

## v5.3.0

The fourth stage of the golden paths, Promote (`platform-gitops` ADR-018): a released version
is deployed by writing it to an environment of the tenant's GitOps repository, which Argo CD
syncs. Nothing changes for a workflow that a product already calls.

**New**
- **`image-promote`**, a reusable workflow that a product's manual `promote.yml` calls with
  `image-name`, `version`, `environment`, `gitops-repository` and `app-client-id`, and the
  secret `PROMOTE_APP_PRIVATE_KEY`. Its `check` job, read-only, refuses a version that is not
  a published GitHub Release of the calling repository, so a candidate `main-<sha>` is never
  promoted, and reads the digest that the release tag names. Its `promote` job has no scope of
  the `GITHUB_TOKEN`: with the key of the tenant's Promote App it mints a token for the GitOps
  repository only, with `contents: write` only (`actions/create-github-app-token` v3.5.0,
  pinned by commit), checks that repository out, and writes the version. Outputs `digest`,
  `tag` and `commit`. Callers grant `contents: read` and `packages: read`.
- **`gitops-promote`**, the composite action that writes
  `apps/<image-name>/envs/<environment>/version.yml` in the checkout: the one line that names
  the image becomes `<image>:vX.Y.Z@<digest>`, as one commit
  `deploy(<environment>): <image-name> vX.Y.Z` by the App's bot that names who ran Promote
  and the run, pushed to the checkout's branch. The version already there writes nothing; an
  environment with no folder is refused; a push refused because another commit got there
  first is rebased and pushed again, up to five times, with capped, jittered waits, and a
  rebase that conflicts stops with nothing pushed. Its script, `promote.py`, is tested
  against real git repositories.

**Migrating**

A caller of v5.2.0 changes only its tag. A product that deploys with Argo CD adds
`promote.yml` (README, "Promoting a release to an environment"), and its repository gets the
App's key as the secret `PROMOTE_APP_PRIVATE_KEY`. `service-promote` stays, deprecated and
unchanged, for the ledger of compose.

---

## v5.2.0

**Changed**
- **`service-publish` builds with Paketo `builder-noble-java-tiny` 0.0.246** (was 0.0.245),
  still pinned by digest, as the default of the input `builder` (#24). A caller that passes
  `builder` itself is unaffected.

**Migrating**

A caller changes only its tag. No input, secret or permission changes.

---

## v5.1.0

The workflow audit scans the checked-out tree for committed secrets. A product repo that
dropped its own Trivy file scan, the only secret scan on a pull request, keeps one: the
platform carries it, as planned in `platform-gitops` roadmap §4.5 ("Secret scanning in CI").

**New**
- **`workflow-audit` scans for secrets with gitleaks**, a third check after actionlint and
  zizmor, in the reusable workflow and in the composite action, so `service-validate` and
  `app-validate` run it on every pull request. It runs the gitleaks CLI from its official
  image `ghcr.io/gitleaks/gitleaks` (v8.30.1), pinned by tag and digest with the annotation
  the fleet Renovate reads, with no network and the checkout mounted read-only. It is not
  `gitleaks/gitleaks-action`, which needs a paid licence for an organisation. It reads the
  files as checked out, not the git history, and any finding fails the job. It reports even
  when actionlint or zizmor failed, so one run reports all three. A finding reaches the log
  as an error annotation with its rule, file, line and fingerprint, and nothing else: it is
  printed by a template that reads no secret, match or line field, and not by `--verbose`,
  which prints the text around a finding and redacts only that finding's own secret.
  `--redact` stays on besides.
- **A `.gitleaks.toml` at the root of the caller's repo is the scan's policy**, for
  allowlists of test fixtures. It must start with `[extend]` and `useDefault = true`: gitleaks
  reads a file without them as replacing its default rules, and the scan would find nothing.
  The audit refuses such a file before gitleaks runs, and a file that is not valid TOML
  too: the step fails with an error annotation on `.gitleaks.toml` that names the fix
  (`[extend]` with `useDefault = true`, or `secret-scan: false`). It refuses a second config
  beside it as well (`.gitleaks.json` and the other extensions of gitleaks' loader, which
  reads `.json` before `.toml`), and hands gitleaks the checked file with `--config`. The
  file is parsed with Python's `tomllib`, by a small script, `gitleaks_config.py`, beside
  the action; a repo with no `.gitleaks.toml` is scanned with the default rules and needs no
  particular Python. A `.gitleaksignore`
  (fingerprints) and `gitleaks:allow` comments work as gitleaks defines them. The README
  shows an example.
- **The optional input `secret-scan`** (default `true`) on `workflow-audit`, on
  `service-validate` and on `app-validate`, which pass it through; the composite action
  takes `true` or `false` as strings. `secret-scan: false` skips the scan and changes
  nothing else; any other value keeps it. No new permission: `contents: read`, as the audit
  already asks.

**Behaviour you will notice**
- **A pull request that passes today can fail.** A caller that moves from v5.0.0 to v5.1.0
  and has a committed secret, or something gitleaks takes for one, fails validation on its
  next pull request, and the failing check names the rule, file and line. Fix it, rotate
  the secret if it was real, allow a fixture in `.gitleaks.toml`, or opt out with
  `secret-scan: false`. What the scan does not see: the git history (a secret that was
  deleted from the tree stays in it), any file named `.gitleaks.toml`, archives, and the
  second of two same-rule findings on one line, which a `.gitleaksignore` entry allows with
  the first.
- **Why this is a MINOR and not a MAJOR**, against the rule above that a tightened gate is
  one: the scan takes over the secret scan that product repos ran themselves with Trivy
  and remove in the same move; it adds no permission and renames nothing; and one input
  switches it off. Read the first run after the bump all the same.

**Migrating**

A caller of `service-validate` or `app-validate` changes only its tag. To keep the scan off
until its findings are cleared:

```yaml
jobs:
  validate:
    uses: cgf-platform/shared-workflows/.github/workflows/service-validate.yml@v5.1.0
    with:
      service-name: order-service
      secret-scan: false   # temporary: remove once the findings are cleared
```

A product repo that ran a Trivy file scan removes that job.

---

## v5.0.0

One golden path for each kind of product, with the same three stages: validate on the pull
request, publish on every push to `main`, release a digest that already ran healthy. A JVM
service uses `service-validate`, `service-publish` and `image-release`; a Dockerfile app
uses `app-validate`, `docker-publish` and `image-release`. Every generic check lives once,
inside the path, and every published image is scanned before it is pushed, signed keyless
and accompanied by its SBOM as a signed attestation. `service-release`, `docker-release`
and `service-promote` stay for Dineroo's current delivery and are **deprecated**. The
README carries one complete set of callers for each kind.

**Breaking — why this is MAJOR**
- **The vulnerability gate fails closed.** A scan that left no report, a report that
  cannot be read or is not SARIF, one with no `runs`, or a run with no `results` list now
  fails the gate; until now the gate passed when it found no report. Every workflow that
  uses the gate is concerned, `service-release` included. A scan that found nothing
  writes a report whose `results` list is empty, which passes. The `scan-report-check`
  action, added in v4.1.0 for the publish workflows, is removed, and its checks live in
  the gate: a caller that used the action directly breaks.
- **`service-validate` runs the workflow audit on every pull request.** actionlint and
  zizmor now run over the caller's own workflows and actions, so a pull request that
  passes today can fail on a finding, and a new check run appears beside the build's. It
  asks for `contents: read`, already in the grant; a caller that wants another policy
  passes the new optional `zizmor-config`.
- **Callers of the publish workflows grant two new permissions**, `id-token: write` and
  `actions: write`, next to `contents: read` and `packages: write`. A called workflow's
  permissions are a ceiling, so a caller that grants less fails at startup.
  `id-token: write` is for the keyless signature and is held by the push job alone;
  `actions: write` lets that job delete the hand-over artifact.
- **`service-publish` builds with a pinned builder.** `bootBuildImage` is given `--builder`
  with the Paketo `builder-noble-java-tiny` pinned by digest (the new input `builder`),
  which overrides any builder the service's build script sets, so that two builds of one
  commit use one builder and its buildpacks. The run image is still resolved by tag when
  the image is built.
- **A publication that cannot sign or attest its image fails.** After three attempts the
  job fails, `main-<sha>` is pushed unsigned and `main` stays on the previous image.

**New**
- **`app-validate`** for Dockerfile apps: the pull-request stage of `docker-publish`. It
  builds the image once, runs the app's `image-check`, scans and gates it without any
  push, runs the app's own `verify-command` (with `node-version`, `npm ci` first and a
  CycloneDX SBOM, artifact `sbom-client-<run id>-<attempt>`), and runs the workflow audit.
  The image is built unless the event is a pull request whose changes miss `image-paths`
  (extended regular expressions, one per line): the weekly schedule, a merge group and a
  manual run always scan it. Callers grant `contents: read` and pass no secrets.
- **`workflow-audit`**, a reusable workflow and a composite action: actionlint, pinned by
  digest, then zizmor, both reporting even when the first fails. Inputs `zizmor-config`
  (default: the policy that ships with the action, which hash-pins third-party actions and
  ref-pins this repo's own) and `collect`. This repo's `ci.yml` runs it on itself.
- **`image-release`**: releases a digest that already ran healthy as `vX.Y.Z`, without
  rebuilding it. It takes a commit of `main` that carries the commit status `dev/healthy`
  as `success` (default: the newest of the last 100), refuses a version that has a git
  tag, a registry tag or a GitHub Release, verifies the digest's signature and SBOM
  attestation against the exact identity of the platform publish workflow, scans the
  digest again and gates it at `high`, whatever `severity-cutoff` the publication used.
  Then it copies the tag registry-side, reads it back and creates the GitHub Release at
  the chosen commit with the verified SBOM attached. Inputs `image-name`, `version`,
  `commit`, `publish-workflow` (`service-publish` or `docker-publish`) and
  `exceptions-file`; outputs `digest` and `tag`. Callers grant `contents: write`,
  `packages: write` and `statuses: read`. A re-run once the registry tag exists is
  refused: if the job fails after the copy, create the GitHub Release by hand, as the
  README says.
- **`verify-signature`** action: checks a digest's keyless signature and SPDX attestation
  against one exact identity, the platform publish workflow at a release tag of the given
  major, for the given repository (`cgf-dsi/<name>` or `cgf-studio/<name>`), on a push to
  `main`, issued by GitHub's OIDC provider. The policy is in `policy.py` with its tests, so
  that no product writes its own. `sbom-output` writes the verified SBOM to a file.
- **`find-healthy-commit`** action, used by `image-release`.
- **`main-alias`** action: `main` moves only forward (below).
- **Keyless signing and SBOM attestation** in both publish workflows: the push job signs
  the pushed digest with cosign and attests the SBOM of the scanned image to it, each
  with three attempts, before `main` moves, so `main`, which the image updater deploys,
  only names a signed digest. There is no key to store or rotate. The cost is public and
  permanent, accepted on 21/12/2026: every signature and attestation is an entry in
  Sigstore's public transparency log (Rekor) carrying the organisation and repository
  names, the workflow path, the branch, the commit SHA and the time of publication. The
  images and the code stay private. A signature proves who built an image, not that the
  code is good.
- **`registry-cleanup` deletes the signatures of the images it deletes**: the version
  tagged `sha256-<image digest>` (and the older `.sig`, `.att` and `.sbom` tags), in the
  same run, after the image, once it is old enough. The signature of an image that is kept
  stays. The dry run default is unchanged.
- **`scripts/release.sh`** rewrites and checks the internal references to the reusable
  workflows (`.github/workflows/<name>.yml@`) as well as to the composite actions.
- **Tests** for every new script and for the structure of the workflows, among them the
  order of the publish steps, the read-only validate paths and the signature identity.

**Changed**
- **The publish workflows push from a separate job.** `build` holds `contents: read` and
  `packages: read`, no registry login and no write scope: the caller's build, Dockerfile
  and image check run there, with the read-only `GPR_*` pair for the JVM build. It scans
  and gates the image, then hands it to `push` as a run artifact
  (`image-<run id>-<attempt>`, one day). `push`, the only job with a registry credential,
  runs none of the caller's code: it loads the artifact, refuses to log in unless the
  image has the ID recorded before the scan, pushes it, signs it, attests its SBOM, moves
  `main` and deletes the artifact. Outputs `image` and `digest` are unchanged.
  "Re-run failed jobs" works on a failed publication: `push` finds the artifacts by their
  IDs, not by name. The push job has 30 minutes.
- **`main` moves only forward.** Before it moves, the publication reads the commit that
  `main` names and asks GitHub how the commit it published relates to it. If it is ahead
  or the same, `main` moves; if it is behind or has diverged, the image is pushed and
  signed, `main` stays and the job succeeds. A run that finishes late, or is re-run after
  a newer publication, never puts older code on `main`. After a history rewrite of the
  default branch `main` may name a commit outside the new history: the publication then
  leaves it, or fails loudly, and `main` must be repaired by hand (see the README).
- **The SBOM artifacts are named for their run and attempt**, `sbom-<image-name>.spdx.json`
  with `-<run id>-<attempt>` appended, so that "Re-run failed jobs" can upload them again.
- **`docker-publish` and `app-validate` keep the build record 7 days**
  (`DOCKER_BUILD_RECORD_RETENTION_DAYS`).
- **Callers pin by release tag.** `service-publish` and `docker-publish` must be called as
  `@v5.x.y`, never by commit SHA or branch: the signature records the workflow ref as
  written, and `image-release` accepts only `@refs/tags/v5.<minor>.<patch>`. A SHA or
  branch gives a valid signature that fails at the first release.

**Fixed**
- **`image-facts` reads the Java runtime from the current Paketo layout.** It looked in a
  `bom` that the builder no longer writes, so the JDK-or-JRE row never appeared.

**Deprecated**
- **`service-release`** (replaced by `service-publish`, then `image-release`),
  **`docker-release`** (replaced by `docker-publish`, then `image-release`) and
  **`service-promote`** (replaced by the cluster pulling the digest, and `image-release`
  for the version). They keep working as in v4 and are removed in the major version that
  follows the last Dineroo service's move to `platform-gitops`.

**Removed**
- **`scan-report-check`**: folded into the gate (see Breaking).

**Known issue, unchanged: `docker-release` publishes without a scan.** It is closed by
retirement, not by a fix: `docker-publish` has the order it lacks.

**Migrating**

A caller of `service-publish` or `docker-publish` grants the two new permissions and
calls by tag:

```yaml
jobs:
  publish:
    permissions:
      contents: read
      packages: write
      id-token: write   # new: keyless signing of the pushed digest
      actions: write    # new: delete the hand-over artifact
    uses: cgf-platform/shared-workflows/.github/workflows/service-publish.yml@v5.0.0
```

A caller of `service-validate` changes only its tag; read the first run, since the audit
may report findings in its workflows. Images published by v4.1.0 are unsigned: the first
release through `image-release` is of an image published by v5. A Dockerfile app that
built and scanned its image in its own pull-request workflow replaces that job with
`app-validate`.

---

## v4.1.0

Two reusable workflows publish an image on every push to `main`, without a version:
`service-publish` for Spring Boot services and `docker-publish` for Dockerfile apps.
Each builds the image once, scans it, and only then pushes it as `main-<sha>` and moves
the `main` alias; the registry digest is the output and the deployment identity.
Neither cuts a version or a GitHub Release: they serve products that release later by
retagging a digest that already ran, never by rebuilding. No existing workflow changes,
so this is a MINOR.

Two more stand in for what GitHub's free plan lacks on private repositories: `main-guard`
flags the commits that reach `main` without a green, merged pull request, and
`registry-cleanup` deletes old `main-*` images to keep the package storage in bounds.

**New**
- **`service-publish`**: `./gradlew --no-daemon build bootBuildImage` in one invocation,
  image facts, scan, vulnerability gate, then push. Inputs `image-name` (required),
  `java-version`, `severity-cutoff` (`high`), `vulnerability-exceptions-file`,
  `timeout-minutes` (`45`). Optional secrets `GPR_USER` / `GPR_KEY`, read-only: they are
  the only credential the build step is given. Callers grant `contents: read` and
  `packages: write`. Needs the Spring Boot Gradle plugin 4.1 or later
  (`bootBuildImage --environment`).
- **`docker-publish`**: build with `load: true`, the app's own `image-check` script when
  given, scan, gate, then push. Inputs `image-name` (required), `context` (`.`),
  `image-check`, `severity-cutoff`, `vulnerability-exceptions-file`, `timeout-minutes`
  (`30`). No secrets; callers grant `contents: read` and `packages: write`.
- **Both** output `image` and `digest`, the digest read back from the registry after the
  push (no digest fails the job); push only the image ID recorded before the scan (a
  changed tag fails the job); keep the SBOM 7 days as a run artifact; label the image
  with `org.opencontainers.image.source` and `.revision`, so the GHCR package is linked to
  the calling repository and that repository's `GITHUB_TOKEN` can push to it; log in to
  the registry only after the gate, as defence in depth (the token is granted to the
  whole job); and refuse to run from any ref but `main`.
- **`image-check`** composite action: runs the app's image check script only if its path
  is relative and resolves inside the checkout (`..` and symlinks followed); an absolute
  path or an escape fails the job before anything runs.
- **`scan-report-check`** composite action: fails the job, naming the cause in the log
  and the run summary, when the scan left no report, an empty one, or one that is not
  SARIF (a JSON object whose `runs` each name their tool and list their results). Both
  publish workflows run it between the scan and the gate, so they fail closed: the
  vulnerability gate alone passes when it finds no report. The gate itself is unchanged.
- **`tests/test_publish_order.py`** parses both workflows (Ruby's standard YAML library)
  and pins: the image ID recorded before the scan; the report check after the scan and
  before the gate and the push; the push after the gate; the `main` alias after the push;
  the login after the gate; no `if:` on the scan, the check or the gate; no
  `continue-on-error` from the scan to the alias; and no registry write it recognises
  (listed in the test) other than the push and the alias. Each mistake it guards against
  is itself tested on an edited copy of the workflow.
- **`main-guard`**: on a push, classifies every commit in `before...after` (after a force
  push, every commit new to the branch, with a warning; on a manual run, the commit given
  as `sha`; a branch deletion, none) as `OK`, `NO_MERGED_PULL`, `FAILED_CHECKS` or
  `PENDING_CHECKS`, writes the verdicts to the run summary, and opens one issue labelled
  `main-guard` per flagged commit, never a second while one is open, then fails. The
  check runs judged are the merged pull request's head's, awaited up to 20 minutes; none
  at all passes, a completed one that is not success, neutral or skipped fails, one still
  running at the deadline is flagged. A `before` GitHub does not know fails the job.
  Input `sha`.
  No secrets; callers grant `contents: read`, `pull-requests: read`, `checks: read`,
  `issues: write`.
- **`registry-cleanup`**: deletes the versions of `ghcr.io/<owner>/<package-name>` last
  updated more than `max-age-days` (`30`) ago whose tags are all `main-*` or that have
  none; never a version with any other tag (`v*`, `main`, `latest`), the most recent image
  whose commit carries the `dev/healthy` commit status, or a manifest that a kept image
  index references. A commit GitHub does not know, newer than that image (or with no
  such image), fails the job before anything is deleted. `dry-run` is `true` by default. No secrets; callers grant
  `packages: write` and `statuses: read`, and deleting needs the calling repository to
  hold the Admin role on the package.
- **`tests/test_main_guard.py`** and **`tests/test_registry_cleanup.py`**: the verdicts,
  the push range, the issue and label handling, the selection and every kept case, the
  dry run, and the settings that fail closed.

**Known issue, not fixed here: `docker-release` publishes without a scan.** It builds
and pushes in one step and has no vulnerability scan or gate at all, so a Dockerfile
app's `v<version>` image reaches GHCR, and its GitHub Release is cut, whatever it
contains. Fixing it means scanning before the push, which can fail a release that is
green today: a MAJOR, to be scheduled with the frontends that call it. `docker-publish`
already has the order that fix needs.

---

## v4.0.1

**Use this version, not v4.0.0.** The `v4.0.0` tag and GitHub Release were created
directly on the merge commit of #12 instead of through `scripts/release.sh`, so its
workflows still load the composite actions at `@v3.11.0`. Its `service-promote` behaves
as documented below (`validate-release-version` is identical in both), but `setup-jvm` and
`jvm-report` miss the action pin updates merged since v3.11.0 (`actions/setup-java` v6.3.0,
`gradle/actions` v6.4.1, `actions/upload-artifact` v7.0.2).

v4.0.1 is the same code with every internal action reference at `@v4.0.1`. No behaviour
change from v4.0.0; read the v4.0.0 notes for the migration. v4.0.0 is left in place
because tags here are immutable.

---

## v4.0.0

`service-promote` can target **staging** as well as production, and **defaults to staging**.
The Dineroo deployment now runs two hosts from one ledger (`environments/prod/` and
`environments/staging/` in `cgf-studio/dineroo-deployment`); a release is validated on
staging before it is promoted to prod. The default is staging on purpose: reaching
production must be an explicit choice, never the result of a forgotten input.

**Breaking — why this is MAJOR**
- **A caller that bumps without changes now promotes to staging, not prod.** The ledger
  file written becomes `environments/staging/<service>.yaml` and the commit message
  `deploy(staging): <service> vX.Y.Z`.
- **A service with no staging ledger entry now fails by default.** The frontends
  (`dineroo-admin`, `dineroo-website`) are not deployed to staging (they bake production
  URLs at build time), so their Promote, green on v3.11.0, fails with "No ledger file"
  until they pass `environment: prod`.

**New**
- **`environment` input on `service-promote`** (`staging` | `prod`, default `staging`).
  Validated first: any other value, including an empty string, fails before anything is
  resolved or written. The job name and the run summary show the target environment.

**Migrating a backend service** — expose the choice in its `promote.yml`, defaulting to
staging, so a manual run must pick prod deliberately:

```yaml
on:
  workflow_dispatch:
    inputs:
      version:
        description: Version/tag to deploy (e.g. 1.2.3 or v1.2.3). Leave BLANK to deploy the tag picked in "Use workflow from".
        required: false
        type: string
      environment:
        description: Where to deploy. prod only after validation on staging.
        type: choice
        options: [staging, prod]
        default: staging

jobs:
  promote:
    permissions:
      contents: read
      packages: read
    uses: cgf-platform/shared-workflows/.github/workflows/service-promote.yml@v4.0.1
    with:
      image-name: order-service
      version: ${{ inputs.version || github.ref_name }}
      environment: ${{ inputs.environment }}
    secrets:
      LEDGER_TOKEN: ${{ secrets.LEDGER_TOKEN }}
```

**Migrating a frontend** (no staging deployment): pass `environment: prod` explicitly.

---

## v3.11.0

`library-publish` can use a personal access token. Found on the first real release of
`platform-catalog`: on GitHub's free plan the workflow's `GITHUB_TOKEN` can only reach the
repository's own packages, so resolving a sibling repository's private package (the catalog
checking the starters it lists, `build-conventions` reading the catalog) failed with
"Could not find ..." even though the package exists.

- **New optional secrets `GPR_USER` and `GPR_KEY` on `library-publish`.** A classic personal access
  token with `read:packages` (to resolve sibling packages) and `write:packages` (to publish). Fine-grained
  tokens do not support GitHub Packages. Without the secrets the build falls back to `GITHUB_TOKEN`
  exactly as before, so a library that only publishes its own package is unaffected.
- **`library-validate` documents the same rule.** It already accepted `GPR_USER` / `GPR_KEY`; a build
  that reads a sibling package must now pass them, with a read-only token.
- The `Manage Actions access` advice in the v3.10.0 header is gone: it does not work on a free plan.

Use two tokens, not one. A pull-request build runs branch code that can read its secrets, so the
read-only `GPR_KEY` goes to `library-validate` and the `write:packages` token (`GPR_PUBLISH_KEY`,
falling back to `GPR_KEY`) goes only to `library-publish`.

Callers of `library-publish` that resolve a sibling package pass the secrets explicitly:

```yaml
    secrets:
      GPR_USER: ${{ secrets.GPR_USER }}
      GPR_KEY: ${{ secrets.GPR_PUBLISH_KEY || secrets.GPR_KEY }}
```

---

## v3.10.0

Hardens the pipeline against script injection, gives the repo its own CI, and adds the
building blocks for fleet-wide automation. Nothing here can fail a build that is green
today, so this is a MINOR.

**Security**
- **Script injection closed.** `inputs.version`, `inputs.image-name`, step outputs,
  `github.actor` and `secrets.GITHUB_TOKEN` were interpolated straight into `run:`
  scripts in `service-release`, `service-promote` and `docker-release`. Anyone able to
  start a release with a crafted version (`1.2.3"; curl ... | sh`) controlled a step
  that holds `packages: write`. They now reach scripts through `env:` only, and the
  version is validated as strict `MAJOR.MINOR.PATCH` first.
- Checkouts that never push now set `persist-credentials: false`. The promote workflow's
  ledger checkout keeps the token on purpose, because the next step pushes with it.
- zizmor reported 34 findings before this change (11 of them template injection) and
  none after. Policy is in `.github/zizmor.yml`.

**New**
- **`generate-sbom` on `service-release`** (default `true`). An SPDX SBOM of the exact
  image about to be published is attached as a run artifact. Informational: it can never
  fail a release.
- **`ledger-repo` on `service-promote`**, defaulting to today's
  `cgf-studio/dineroo-deployment`. The ledger can move without forking the workflow.
- **`java-version` is now optional everywhere and defaults to empty.** `setup-jvm` then
  reads `javaVersion` from the service's `gradle.properties` (the property
  `build-conventions` already uses for the toolchain and the Paketo JRE), falling back to
  21. A JDK upgrade becomes one line in the service. Every service sets `javaVersion=21`
  today, so behaviour is unchanged. A malformed value fails loudly instead of silently
  falling back.
- **`library-validate` and `library-publish`** reusable workflows for Gradle libraries and
  plugins published to GitHub Packages. They replace four near-identical manual
  `release.yml` files and add PR CI where there was none.
- **`validate-release-version`** composite action: one tested implementation of the
  semver and "release must be new" check that was copy-pasted into three workflows.
- **`ci.yml`**: this repo now lints itself (actionlint, zizmor, shellcheck, the Python
  tests, and a check that internal action refs agree on one version).

Callers need no change beyond bumping the tag.

---

## v3.2.0 to v3.8.0 (reconstructed from git history)

These releases were tagged without changelog entries. From the commit log:

- **v3.2.0** (2026-09-13): semantic versioning. The release takes a human-supplied
  `version` and tags the image `v<version>`.
- **v3.3.0** (2026-09-13): the released semver is stamped into the Gradle build, so the
  artifact reports `vX.Y.Z` instead of a SNAPSHOT.
- **v3.4.0** (2026-09-13): release no longer writes the deploy ledger. Promotion is a
  separate step.
- **v3.5.0** (2026-09-13): new reusable `service-promote` workflow.
- **v3.6.0** (2026-09-13): promote accepts a version or a `vX.Y.Z` tag.
- **v3.7.0** (2026-09-14): new reusable `docker-release` for Dockerfile apps.
- **v3.8.0** (2026-10-09): the PAT is the default secret.

A stray tag `3.8.0` (no `v`) points at the same commit as `v3.8.0`; it can be deleted.

---

## v3.9.0

Adds a way to accept a single finding for a limited time, without lowering
`severity-cutoff` for everything else.

Motivation: a Go stdlib CVE is fixed upstream (so Grype's `only-fixed` counts it as
fixable) days before Paketo rebuilds the buildpack helpers that ship in every
Spring Boot image. During that window no builder, pin or dependency bump can clear
the finding, and the release is blocked on something the service team cannot change.

- **New input `vulnerability-exceptions-file` on `service-release`**, default
  `.github/vulnerability-exceptions.json`; the gate action takes the same as
  `exceptions-file`. A JSON list of `{id, owner, reason, expires}` where `id` is the
  finding ID from the gate table and `expires` is `YYYY-MM-DD`, inclusive.
- Accepted findings are still listed in the run summary, with owner and expiry.
- An **expired** exception stops applying: the finding blocks again and the summary
  says which exception lapsed.
- A **malformed** file fails the gate (it is never skipped), so a typo cannot turn
  into a silent bypass. A **missing** file means no exceptions, so existing callers
  behave exactly as before.
- Behaviour tests for the gate: `python3 -m unittest discover -s tests`.

No caller change is required; a service that has no exceptions file is unaffected.

---

## v3.1.0

Fixes a latent failure found on the first `mock-server` release run: on a private
free-plan repository, GitHub code scanning (Advanced Security) is unavailable, so
`upload-sarif` errored -- and with no `continue-on-error` it would have failed
even a clean release, not just this vulnerable one.

- **New input `enable-code-scanning`, default `false`.** The SARIF upload is
  skipped unless a repo can actually use code scanning (public, or GHAS). The
  vulnerability gate never depended on it: findings are rendered in the run
  summary regardless, which is why this run still showed the full CVE table.
- **`continue-on-error` on the upload step**, so even where code scanning is
  enabled a transient outage cannot fail a release.

No caller change beyond bumping the tag. `security-events: write` stays granted
but dormant until `enable-code-scanning: true`.

---


## v3.0.0

**Breaking. Callers must grant `actions: read` in addition to their existing
permissions.** A called workflow's `permissions:` block *replaces* rather than
extends, so granting it in the caller alone is not enough and vice versa -- both
sides move together. That is what makes this MAJOR rather than a patch.

Cut after the first canary run of `v2.0.0` on `mock-server`, which surfaced four
problems. `v2.0.0` remains tagged and immutable; it never produced a successful
release.

### Fixes

- **`actions: read` added.** `codeql-action/upload-sarif` calls
  `GET /actions/runs/{id}`; without it the upload failed with *"Resource not
  accessible by integration"*, so a blocked release left no findings behind.
  Callers must grant it on both workflows.
- **Runtime probe corrected.** `docker run --entrypoint java` can never work on a
  Paketo image — the launcher is what puts the JVM on `PATH`. Replaced by reading
  the buildpack metadata label, which states JDK vs JRE definitively.
- **Action pins bumped to current majors.** The first pins were to
  checkout v4 / setup-java v4 / upload-artifact v4 / gradle v4 / login v3, all of
  which run on Node 20 — now forced to Node 24 by the runner. Now v7 / v6 / v7 /
  v6 / v4, and CodeQL v3 → v4 ahead of its December 2026 deprecation.
- **Scan split into report and gate.** Grype's failure names no CVE, and its
  findings were only visible through code scanning. `fail-build` is now `false`
  and a separate gate step renders the finding table into the run summary before
  failing, so a blocked release always says what blocked it.

### Also in this release

- **Scan split into report and gate.** `fail-build` is now `false` on the scan;
  a separate `vulnerability-gate` action renders the finding table into the run
  summary and *then* fails. Grype's own failure names no CVE, and its findings
  were only visible through code scanning -- so when the SARIF upload failed, the
  release was blocked with no way to see why.
- **`image-facts` action added**, reading the buildpack metadata label to report
  JDK-vs-JRE definitively.
- **`severity-cutoff` is an input**, so a service with an unresolvable finding can
  be unblocked without forking the workflow.

### Migration from v2.0.0

1. Add `actions: read` to both callers.
2. Bump both `uses:` references to `@v3.0.0`.

**Branch protection:** required check names are `validate` and `release`
(previously `ci`). Update protection rules in the same change or merges block on
a check that no longer runs.

**Expect the first bumped service to go red.** The `high` + `only-fixed` gate on
an image that still ships a full JDK will surface findings that were previously
invisible. The gate now lists them, so this is triage rather than guesswork.

---

## v2.0.0

**Breaking. Callers must be rewritten and must adopt deliberately, per service.**

`service-ci.yml` is replaced by two workflows:

| Was | Now |
|---|---|
| `service-ci.yml` (pull_request + push) | `service-validate.yml` (pull_request) and `service-release.yml` (push) |

**Why:** the single workflow forced every caller to grant `packages: write` and
`security-events: write` to *both* paths, so pull-request runs held write
credentials they never used. The validate workflow now receives **no secrets at
all** and holds `contents: read` + `packages: read`.

Named for the work rather than the trigger, so it stays correct if a merge queue is
added later and the same checks must run on `merge_group` events.

### Changes

- **Validate path takes no PAT.** Dependencies resolve from GitHub Packages with the
  caller's `GITHUB_TOKEN`, which works because service repos and
  `dineroo-event-contracts` share an organisation.
- **Release builds once.** `build` and `bootBuildImage` run in one job, so the
  image is packaged from the output that was just tested. The previous two-job
  shape recompiled everything in the packaging job.
- **Image scan tightened:** `severity-cutoff: critical` → `high`, plus
  `only-fixed: true`. This is the change that can newly fail a passing build; it is
  why this release is MAJOR. `only-fixed` is what makes the tighter cutoff
  survivable — without it the first unfixable finding halts publishing with no
  override path.
- **Scan results reach the Security tab.** Output is SARIF and uploaded, consuming
  the `security-events: write` that callers already granted and nothing used.
- **Inert source scan removed.** It ran before the build, so no resolved dependency
  JARs existed to catalog, and `fail-build: false` meant it could not act on a
  finding. Measured cost: ~54s per service per run, ~8 min across the fleet.
- **`:latest` is opt-in** via `publish-latest`, default `false`. It must never be a
  deployment reference.
- **Release manifest published** as an artifact, naming the immutable digest,
  commit, and run URL. This is the deployment contract; promotion reads the digest
  and never rebuilds.
- **Digest exposed** as a workflow output.
- **Runtime asserted:** the release logs `java -version` from inside the built
  image, so a claim like "JRE 21" is verified rather than asserted.
- **Wrapper validation added** on both paths; `gradle/actions/setup-gradle`
  replaces `cache: gradle`.
- **Coverage summary fixed.** It summed columns 4/5 (instructions) and labelled the
  result "Lines", contradicting the `counter = "LINE"` gate in the build files. Now
  reads columns 8/9.
- **Concurrency:** PR runs cancel on supersede; releases queue and never cancel
  mid-flight.

### Migration

Replace `.github/workflows/ci.yml` with `validate.yml` and `release.yml`. Callers pinned at `v1.0.0` are unaffected until they bump.

**Expect the first bumped service to go red.** Raising the cutoff to `high` on an
image that currently ships a full JDK will surface fixable findings that were
previously invisible. Bump one low-risk service first and budget triage time.

**Branch protection:** the required check name changes from `ci` to `validate`.
Update protection rules in the same change or merges will block on a check that no
longer runs.

---

## v1.0.0

First pinned release. Declares `GPR_USER` and `GPR_KEY` explicitly in
`workflow_call.secrets`, so callers stop using `secrets: inherit`.
