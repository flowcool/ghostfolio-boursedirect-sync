# Releasing

Release preparation and stable publication are separate actions. Neither action
establishes product readiness. Require the relevant service acceptance first.
No GitHub workflow writes financial activities to Ghostfolio.
This project delivers the qualified release and proof. Infra owns production
image pins, deployment, host/NAS files, schedules, backup and monitoring.

## Release tier

Each PR carries exactly one label `release-tier:n0`, `n1` or `n2`. The required
check `Release tier label` fails a PR with none or several. Doubt means n2. The
release tier is the highest tier merged since the last stable tag. The rule is
in [AGENTS.md](../../AGENTS.md#method-same-as-ibkr), "Release tier" and "Lab gate
at release". The shared release runner in Infra executes the gate.

| Tier | Changes | Release gate |
|---|---|---|
| `n0` | docs, CI, tests, release tooling | No RC, no lab. Stable release without the qualification asset. |
| `n1` | security or base-image patch, reads, timeouts, read retries, logging | RC, then the smoke test on the empty lab on the exact RC digest. |
| `n2` | financial rules, identity or deduplication, writes, state or journal format, authentication, major runtime or Ghostfolio version | RC, then the smoke test and the scenarios named in the PR. |

Use `--golden` for a major Ghostfolio upgrade, a data migration, or a state or
journal format change. It runs the full connector harness on both labs.

Renovate sets the label from `renovate.json`: GitHub Actions `n0`, patch, minor
and digest updates of Python, base image and scheduler `n1`, major updates `n2`.
Dependabot security PRs get no label automatically: the agent sets it by hand.
A lab run before merge is optional feedback. It does not block a merge.

## Run a release

The shared release runner in Infra releases this connector. It is `release_run.py` in
`scripts/ghostfolio/` of the Infra repository. Its guide is
`docs/runbooks/ghostfolio-release.md` there. The profile name is `boursedirect`.
The runner replaces the old manual steps (candidate workflow, hand-made
qualification file, draft release). Do not run them.

1. Review the final source. Require green CI and the completed Pullfrog review.
2. Choose the tier. `--tier auto` takes the highest `release-tier:` label of the PRs
   merged since the last stable release. A missing or duplicate label means n2.
   Set `--tier` by hand only to raise it. Never lower it.
3. Plan (read-only). Give the full SHA of the pinned Infra commit, `--version vX.Y.Z`
   and the reviewed `--commit`:

       python3 scripts/ghostfolio/release_run.py plan boursedirect --tier auto \
         --infra-commit <infra-sha> --version vX.Y.Z --commit <sha> > plan.json

   Add `--scenario folder` when an n2 change affects the real-document folder path.
   Read `tier`, `lab_mode`, `phases` and `tier_basis`. n0 has only the phase `stable`.
4. Start (live). Give Florent's GO, the operation reference, and the clean Infra
   and product checkouts. Use these five lab inputs for `folder` or `--golden`:

       python3 scripts/ghostfolio/release_run.py start plan.json <run-dir> \
         --approval "<ref>" --plan-sha256 $(sha256sum plan.json | cut -d' ' -f1) \
         --operation-ref <ref> --product-checkout <dir> --infra-checkout <dir> \
         --product-python <python> --lab-input mapping_file=<path> --lab-input mapping_sha256=<hex> \
         --lab-input originals=<path> --lab-input import_document_id=<id> --lab-input switch_document_id=<id>

   Use the Infra lab runbook to verify the originals and select two distinct BUY documents.
   The n0 and smoke-only paths need no lab inputs.

5. Follow with `status <run-dir>`. After an interruption or a held phase, run
   `resume <run-dir>`. The runner observes a pending phase first and never resends a write.
   A failed proof sets the status `held`; do not force it.

`--reuse reuse.json` carries the digest, mode, lab records and any scenario results
from an earlier run. Reuse it for the identical RC digest when it covers the
planned mode, labs and scenarios.

| Tier | Phases | Lab |
|---|---|---|
| n0 | `stable` | none. The workflow builds natively and checks every change is `release-tier:n0`. |
| n1 | `candidate`, `labs`, `attestation`, `stable` | smoke on the empty lab |
| n2 | same | smoke and named scenarios on the empty lab, plus both labs if the plan uses `--golden` |

The runner creates the RC prerelease `vX.Y.Z-rc.N`. `release-image.yml` builds, scans,
signs and pushes the RC. The labs qualify the exact RC digest. The runner verifies
that each lab it used has stopped and uploads `lab-qualification.json` to the RC. It then creates the
stable release on the same commit. The workflow promotes the exact qualified digest
to `X.Y.Z` and `latest`. It never rebuilds. The runner reads back both tags.
A candidate name is immutable. If the RC build fails after the index exists, stop:
retain the Action logs. A new RC needs a new source commit and a new qualification.

## Operator bundle

After promotion the workflow builds the Compose archive, `IMAGE_DIGEST` and
`SHA256SUMS` from the exact qualified index and the public release body. It attaches
them once and compares every downloaded byte. It never replaces an asset. The archive
uses the version and digest-pinned image. It contains public examples and tracked docs.
It excludes application source, build context and private files. Verify downloaded
assets with `sha256sum -c SHA256SUMS`.

Before the first pull of a new GHCR package, set its visibility to public when
needed. See [GitHub's registry visibility guidance](https://docs.github.com/en/packages/working-with-a-github-packages-registry/working-with-the-container-registry).

Never replace published assets or overwrite an existing version tag. A failed
write or readback stops publication. It can leave a partial release. Inspect
Action logs and registry state before any recovery. Keep prior images and proof.
Fix a released defect with a new version. Runtime rollback does not undo
financial activities. See the [build guarantees](../../.github/BUILD.md).

## Superseded per-repository tools

`scripts/prepare_release_image.py` and the former manual workflows
`prepare-release-image.yml` and `prepare-release-assets.yml` are superseded by the
runner. The script remains for history only. No workflow calls it.
