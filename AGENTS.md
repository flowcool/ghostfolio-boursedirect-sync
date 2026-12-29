# Bourse Direct → Ghostfolio — agent guide

## Product

Community Docker connector. It imports Bourse Direct (PEA, PEA-PME) operations
into Ghostfolio. It is Docker-first. Every setting comes from ENV. It runs
unattended with `docker compose up -d`. The product is the public release; the
maintainer's own instance is one user of it, not the product. The target contract is the sibling fork
`../ghostfolio-ibkr-sync`: `CRON`, `DRY_RUN` on by default, `APPRISE_URLS`,
additive and deduplicated import. Before you add a mechanism, cite the line of
ibkr or degiro that does the same thing. If no sibling line exists, stop and ask, except for BD adaptations already
approved in the current spec.

Keep public files free of personal hosts, paths, account identifiers and private
work-tracker IDs.

## Product scope (v1, released)

- The v1 adopts the complete applicable common core from ibkr v3.0.0
  (Florent, 2026-10-22). Follow its modules and typed functions; classes describe
  data. Before coding, read the
  [archived design](openspec/changes/archive/2026-10-30-pdf-notice-importer/design.md)
  for the source commit, coverage and BD adaptations. Cover every applicable
  implemented runtime and release requirement. Review later source updates separately. No shared library or
  automatic core projection.
  The previous work stays in Git (tag `legacy-wip`). v0.1.1 is a preview-only
  legacy release.
- Collection is outside this project. `billcollector-recipes` owns the Bourse
  Direct recipe, `BillCollector` owns the engine, the broker login and the vault
  access, and Infra deploys the collector and the Paperless delivery.
- This project owns the importer. It reads the PDF notices ("avis d'opéré")
  from Paperless, read only.
- The connector imports only what Ghostfolio shows exactly: buy, sell, coupon.
  It stops on a security for each operation that changes the number of shares.
  It adds actually charged TTF to one BUY in the same source account, notice,
  date and ISIN. Ambiguity suspends affected BUYs. It ignores custody fees
  and shows a message. Follow the current spec and approved change for correction fields.
- The current behavior contract is
  [notice-import](openspec/specs/notice-import/spec.md). Completed changes under
  `openspec/changes/archive/` are history only.

## Project boundaries (Florent 2026-10-30)

Each scope has one owner agent. Work only in the repositories and runtime of
your own project. This project: `ghostfolio-boursedirect-sync`.

| Beads `project` | Agent | Owns |
| --- | --- | --- |
| `infra` | Infra owner agent | Production deployment (Komodo, GitOps `flowcool/mylittlemess`), image and catalog pins, schedules, collector task configuration, hosts and NAS outside the labs, Paperless configuration and permissions, SOPS secrets, backup, monitoring. |
| `BillCollector` | Codex | The engine only (`flowcool/BillCollector`): generic actions, scheduler, vault and TOTP, throttles, delivery, recipe schema, engine contract, upstream engine contributions. |
| `billcollector-recipes` | Codex | Every provider recipe end to end (`flowcool/billcollector-recipes`): portal exploration, selectors, history window, qualification on the exact engine revision, catalog release, upstream recipe contributions. |
| `ghostfolio-ibkr-sync`, `ghostfolio-degiro-sync`, `ghostfolio-boursedirect-sync` | Codex | Connector code, spec, lab tests, PRs and releases. The Ghostfolio financial operation, under Florent's GO. |

- **Routing.** For a need in another scope, search the open issues of the owner
  first. If no issue covers it, create one with
  `--metadata '{"project":"<owner>"}'`, the evidence, the exact need and its
  acceptance. Link it `related` to your issue. Never edit, deploy or test the
  code or runtime of another project.
- **Usual routes.** Portal, selector or history window: `billcollector-recipes`.
  Missing engine action, throttle, vault or delivery defect: `BillCollector`.
  Deployment, pin, schedule, task configuration, Komodo stack, NAS file,
  Paperless workflow or permission: `infra`. Importer behavior: the connector.
- **Release boundary.** A development project stops at a qualified release: an
  immutable image digest or catalog tag, with its proof. Infra deploys it.
- **Labs: free use on the configured lab host.** Create, configure, reset, restart, redeploy and
  scratch lab stacks under `stacks/a/` (Komodo server `a`). To add your own
  lab, open a `flowcool/mylittlemess` PR limited to `stacks/a/<lab>/` and its
  `komodo/sync.toml` entry; merge it on green CI. Separate authority remains for
  production, a login to a real broker or portal (Florent GO per provider),
  production secrets in a lab, and removal of proof. Reserve a shared lab and
  stop it after use (Infra runbook `docs/runbooks/ghostfolio-lab.md`).
- **Lab gate before merge.** No lab run blocks a merge (Florent 2026-12-17). A PR
  needs CI, the offline suite and Pullfrog. When it changes financial logic,
  deduplication or activity identity, Ghostfolio authentication, transport or
  writes, or the state or journal format, also replay the latest retained
  production report offline with the PR code (private copy, off git) and compare
  the decisions with the expected result. A pre-merge lab run is optional feedback.
- **Release tier (same rule in the three Ghostfolio connectors, Florent
  2026-12-17).** Each PR carries exactly one label. `release-tier:n0`: docs, CI,
  tests or release tooling. `release-tier:n1`: security or base-image patch,
  reads, timeouts, read retries, logging. `release-tier:n2`: financial rules,
  identity or deduplication, writes, state or journal format, authentication,
  major runtime or Ghostfolio version. Doubt means n2. Pullfrog checks the label.
- **Lab gate at release.** The release tier is the highest tier merged since the
  last stable release. n0: stable release without RC or lab. n1: RC, then the
  common smoke on the empty lab only, on the exact RC digest: the candidate
  against Ghostfolio `latest`, a self-seeded synthetic fixture with one row per
  activity type, exact readback, second pass with zero writes. n2: RC, the smoke,
  plus only the scenarios of the changed area, named in the PR (Florent
  2026-12-17). The Golden lab runs only for a major Ghostfolio upgrade, a data
  migration or a state or journal format change. Reuse proof for an identical
  digest. Promote the qualified digest without a rebuild. A new Ghostfolio
  release triggers an n1 compatibility smoke, independent of connector releases;
  labs follow Ghostfolio `latest`. The shared release runner in Infra executes
  this gate.

## Method (same as ibkr)

- **Spec first.** No code without an OpenSpec change that Florent approved. A
  delta spec has 1 800 words or fewer. The consolidated main spec has no word
  cap; keep it plain and direct, without padding (Florent, 2026-12-15). It
  describes visible behavior and error codes,
  never internal mechanisms. Do not specify recovery tools, lab tools, release
  process or docs layout. When reality is different from the spec, stop and
  report. Do not change the spec silently.
- **OpenSpec to work items.** After approval: one parent item for the change
  and one implementation item that lists all tasks (spec path, requirement,
  scenario, acceptance command, files to touch per task). `tasks.md` tracks the
  tasks; a task ticks its box in a commit, not in a new item. A task that needs
  an operation or a decision keeps its own item.
- **Continue authorized work.** Continue through the approved implementation,
  review and release preparation in the same session. Reuse the owning item and
  valid evidence. Split work only for an independent deliverable, a repository
  boundary or a new authorization. Hand off only with a concrete reason.
- **Done = the scenario replayed for real.** Put the command and its output in
  the closing note. Green unit tests alone are not done. Apply the
  rule below for an error case absent from the complete available archive.
  Keep review evidence in the owning bead.
  A decision bead never delivers code.
- **Tests:** offline pytest, one real anonymized notice for each operation type
  and each observed error code. After the complete available archive is checked,
  an absent error case does not block delivery. Keep its logged error, exit code
  and write protection. Verify these with explicit derived-data regressions;
  never claim a real financial observation or alter an original PDF.
  No synthetic protocol proofs. No tests that assert documentation prose or
  workflow YAML. Release and operator scripts (`scripts/`) are code: keep their
  tests (Florent 2026-12-16, infra-n8d8n.9).
- **Review:** Pullfrog is the only reviewer. No pre-PR review subagents.
  Apply `security-review` when its trigger matches the change.
  Require Pullfrog's complete review of the final head for code PRs.
  Renovate PRs with only commits from `renovate[bot]` skip Pullfrog and
  CodeRabbit and merge on green CI via `pr-ship`. If a Renovate PR contains
  any other commit, or GitHub cannot verify the full list, require Pullfrog
  review of the final head before running `pr-ship`. The lab proof still
  applies to base-image and major-dependency changes.
  For required reviews, read the general review body and all comment threads. Address each
  remark, including cleanup outside inline threads. Record the outcome and
  reviewed SHA. A green status alone is insufficient. After a new commit,
  repeat this review gate before running `pr-ship`.
- **Git:** one branch and one PR per change. Sub-items (beads), steps and review
  fixes are commits in that PR; never open separate or stacked PRs for them.
  Merge when CI is green and the applicable review is complete, or on
  Florent's explicit go. A PR that
  changes only `openspec/`, `docs/` or `*.md` runs only local-link and whitespace checks.
  Do not run application tests, image builds or scans, dependency review or CodeQL
  for such a PR. Code PRs retain those checks and the current CodeQL error and
  medium-or-higher security thresholds. The required `analyze` job enforces them. Open the PR
  as a draft. Mark it ready after the final push. Renovate pushes start the
  security checks automatically. For other PRs, run `gh pr ready <n> --undo`,
  then `gh pr ready <n>` after a later push. See [PR steps](CONTRIBUTING.md#pull-requests).
  The required CodeQL and Dependency Review results belong to that head.
  PR images build and scan AMD64; candidates keep AMD64 and ARM64.
  Then run `~/.agents/bin/pr-ship <n> --repo
  flowcool/ghostfolio-boursedirect-sync` in one call, never a `sleep` loop: it
  waits, merges on `ready` and hands back any other verdict (exit 2: re-run).
  Fix or answer each actionable comment, then re-run. Run the PR lifecycle in
  the main session. Publication and live-write authority remain separate.
- **Operation beads.** A bead that acts on real state (production Ghostfolio
  write) runs only from an `Operation plan:` in its design that Florent validated. In
  this repository, the production gate is the first production Ghostfolio write. A
  failed or uncertain step: record it and stop.
  Production host or NAS files for this service belong to Infra.
- **Ask Florent only for:** a Bourse Direct fact missing from the spec, a
  production Ghostfolio write, a scope change. One question at a time, in plain French,
  with your recommendation.

## Budgets

- Application code has no line-count budget. Reuse the applicable IBKR module
  boundaries and typed functions. Keep review, reconciliation, transport and
  orchestration in their own modules; do not compress them into one file.
- Use the labs under the Project boundaries rules above. A dedicated BD test
  container is allowed as an isolated lab.
- Build the candidate image once. Apply "Lab gate at release" above to its digest.
  Publish that exact image without rebuilding. Reuse applicable IBKR checks.
  Publication and production writes need Florent's go.
- Docs: README, one spec, AGENTS.md. History stays in Git. No new plan, review
  or contract files.
- Public front door: README.md (English) and README.fr.md (French) stay short and
  in sync: same quick start, same essential settings table, image `:latest`, no
  digest. llms.txt is the entry for an AI assistant that installs the tool; keep it
  aligned with the README quick start. AGENTS.md stays for contributors.

## Writing style

Use ASD-STE-100 (Simplified Technical English) in specs, README, bead first
lines and messages to Florent: short sentences, one idea per sentence, active
voice, no internal jargon.

## Safety invariants

- The importer has no broker login and no vault access. BillCollector owns the
  Bourse Direct login and its lock rule (stop after 2 consecutive failures).
- Secrets come from ENV only: the Ghostfolio token and the Paperless token.
  Never put a secret in Git, logs, Beads, tests or reports.
- Paperless is read only. The importer never writes to Paperless.
- Personal data stays off Git: `inputs/`, `outputs/`, `state/`, `tmp/`, `audit/`.
- Ghostfolio: `DRY_RUN=1` by default. Add new activities; never delete. Updates follow the current
  [notice-import spec](openspec/specs/notice-import/spec.md).
  Preserve every other field and logical identity. Confirm exact readback; stop on
  uncertainty without resend. Production writes need Florent's go. Shared labs
  use their permanent authority below.
- Money: `Decimal`, exact dates, EUR. An unknown operation is skipped and
  reported; the other operations continue.

## Durable work state

- [v2.5.1 is released](https://github.com/flowcool/ghostfolio-boursedirect-sync/releases/tag/v2.5.1)
  and is the live production version (2026-12-17). Releases run through the shared Infra
  release runner; see [releasing](docs/operations/releasing.md).
- Current behavior is in [notice-import](openspec/specs/notice-import/spec.md)
  and [connector-runtime](openspec/specs/connector-runtime/spec.md).
  Completed changes under `openspec/changes/archive/` are history.
- Beads owns active work and release evidence. Use
  `project=ghostfolio-boursedirect-sync` to select this project.
- Private pointers live in `CLAUDE.local.md`, which Git ignores.

## Code

The target is the installed Python package `ghostfolio_boursedirect_sync`.
Docker runs `python -m ghostfolio_boursedirect_sync`. Use typed module-level
functions. Frozen dataclasses and typed dictionaries describe data only.
Application code passes strict mypy and Ruff; tests keep relaxed typing.
Follow the latest stable Python, Node and base-image releases without version
ceilings. Renovate proposes updates. Keep image digests and Action SHAs for
reproducible checks. Integrate updates after compatibility tests, security scans
and the required review. Keep Python CI and the native image on the same release.
Keep `Decimal` for money and position decisions when adapting ibkr code.
See
[python conventions](.claude/rules/python-conventions.md),
[security rules](.claude/rules/security.md). The legacy implementation remains
in Git at `legacy-wip`.

## Shared Ghostfolio labs

Use the permanent lab authority in the global working agreement and the
canonical Infra lab runbook. It covers both labs, including test writes,
configuration and resets. Keep reservations, separate credentials, retained
proof, stop on uncertainty without automatic resend, and final stop verification.
Broker access, production, publication and removal of stack containers,
volumes, recovery copies or proof retain separate authority. One-shot test
containers are not proof: save their evidence to files and create them with
`--rm`. Remove any survivor by exact ID before session close. No garbage
collector removes them (Florent 2026-11-30). This scope overrides generic write-approval rules
for these two labs only.
