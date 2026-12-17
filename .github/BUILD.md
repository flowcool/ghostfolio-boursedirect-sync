# Build and release guarantees

## Pull request checks

Every pull request checks documentation links and whitespace. Code changes also
run the versioned offline Python suite. The container workflow builds,
smoke-checks and scans the native AMD64 image without publishing it. Both native
architectures are built and scanned in the RC release workflow. This defers
ARM64-specific failures, including the Supercronic checksum, to that gate.
Set the `DOCKERHUB_USERNAME` repository variable and the `DOCKERHUB_TOKEN` Actions secret to log in before Buildx setup and reduce pull rate-limit failures. Dependabot PRs use anonymous pulls unless you also set a `DOCKERHUB_TOKEN` Dependabot secret.

CodeQL and Dependency Review run when a PR opens ready for review or when a draft
becomes ready. Opening a draft skips these jobs.
CodeQL blocks errors and medium-or-higher security findings. Dependency Review
blocks new moderate-or-higher findings, including development dependencies.
Follow the [PR procedure](../CONTRIBUTING.md#pull-requests), also for bot PRs.
A later push needs a new draft-to-ready transition. Missing results on that head
block merge under the existing strict required checks. Documentation-only PRs
keep their scope exemption. Their required scope results still need an opening
or ready event.
All workflows use read-only repository access unless a specific job needs a
narrower permission grant.

CI tests use anonymized notice text, mocked requests and isolated state. They
never use broker credentials or production Ghostfolio. Shared lab tooling stays
in Infra. The importer has no broker collector, browser or vault client.

The offline job uses GitHub's Python build. The native image smoke uses the
shipped Docker build and requires C `_decimal`. Different Decimal backends are
accepted when both builds pass qualification. Run the full offline suite with
both builds when qualifying a Python release.
CI repeats the full suite with the GitHub build. Its image smoke checks exact
Decimal values from a real anonymized BUY with the shipped C backend. This
smoke check does not replace the full suite during runtime qualification.

## Dependency updates

GitHub's dependency graph and Dependabot alerts stay enabled. Renovate is the
ordinary update PR author, configured in [`renovate.json`](../renovate.json).
Dependabot version PR limits are zero; this does not disable security PRs.

Ordinary updates run before 9am on Monday in Europe/Zurich. Renovate opens at
most three concurrent pull requests and two per hour. Python
releases wait 14 days; GitHub Actions wait 3 days.
Container base image updates wait 3 days. Minor, patch and digest updates are
grouped by ecosystem; major updates stay separate and require Dependency
Dashboard approval. Exact Python versions, Action commit SHAs and existing
image digests stay pinned for reproducible checks. Follow the latest stable
Python, Node and base-image releases without version ceilings. Renovate proposes
updates; tests, security scans and required review gate integration. Python CI
and the native image use the same release. Docker tag suffixes retain the
selected image variant.
Compose references are local builds, so the docker-compose manager is excluded.
The collector npm manifests and browser/vault download watches are removed.

Dependabot security updates remain enabled in repository settings. Renovate's
`vulnerabilityAlerts` and `osvVulnerabilityAlerts` are disabled, so Dependabot
remains the security update PR author while Renovate handles ordinary updates.
Dependabot version PR limits are zero; this does not disable security PRs. All
merges remain manual. Follow the [review rules](../AGENTS.md#method-same-as-ibkr)
for Renovate PRs. Review filters include `renovate.json`.

Validate repository configuration with the official validator (Node 24.11+):

```sh
npx --yes --package renovate -- renovate-config-validator --strict
```

## Qualified release

The shared Infra release runner creates each GitHub release. `release-image.yml`
runs on each published release, after both security workflows pass on its source.

- RC prerelease `vX.Y.Z-rc.N`: it builds native AMD64 and ARM64 images by digest
  once, scans and smoke-checks them, assembles the index, signs it with this
  workflow identity and reads it back. It writes no stable version and no `latest`.
- Stable `vX.Y.Z` with an RC: it verifies the `lab-qualification.json` asset of the
  highest RC, the signature, source and native identity. It copies the exact RC
  index to `X.Y.Z` and reads back its digest. It never rebuilds. It updates and
  verifies `latest` only for the current stable release.
- Stable `vX.Y.Z` without an RC (n0): the workflow requires every change since the
  previous stable release to be a merged PR with only `release-tier:n0`. It builds,
  signs and publishes natively, then updates `latest` with a readback.

After promotion, the workflow builds the digest-pinned operator archive,
`IMAGE_DIGEST` and `SHA256SUMS` from the exact index and the public release notes.
It attaches them once and compares the downloaded bytes. It refuses to replace
assets. Source Compose retains its local build; bundled Compose uses the
qualified image. The archive includes public configuration examples and tracked
docs, plus the public GitHub release notes. It excludes application source,
build context and private files. A failed publication stops for inspection.
See the [release procedure](../docs/operations/releasing.md).

## Release notes and automation

`release.yml` groups GitHub-generated notes by label. `pr-release-labels.yml`
derives advisory labels from conventional PR titles. It runs on
`pull_request` when a PR opens or a label changes. It runs the script from the
base commit. Fork PRs get a read-only token and need manual labels. For a
breaking-change or compatibility PR, fill in the release-impact section of the
PR template.

## Rollback

Correct a released defect with a new versioned release and retain earlier image
tags and archives so operators can intentionally return to a prior version.
Revert maintenance changes through a reviewed pull request and required checks.
No GitHub workflow deploys to or writes financial activity in Ghostfolio.
