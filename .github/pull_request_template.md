## Behavior

Describe the problem and resulting behavior. Keep this PR focused on one change.

## Release impact

<!-- Version bump (none/patch/minor/major), breaking or operational change,
migration steps, rollback. Write "None" if there is no impact. Required, in
plain words, when the PR is labeled breaking-change or compat. -->

## Release tier

<!-- Set exactly one label: release-tier:n0 (docs, CI, tests, tooling), n1
(security or base-image patch, reads, timeouts, logging) or n2 (financial rules,
identity, writes, state format, authentication, major runtime). Doubt means n2.
Write the tier and one line of reason. -->

Tier: n? - reason:

## Verification

- Command:
- Expected result:
- Observed result:

Use synthetic inputs and isolated state. Do not attach secrets, statements or
contract notes.

## AI assistance

State whether AI assisted this change and what the author verified.

## Review

Pullfrog is the only reviewer. Add the security note when `security-review`
applies. Record the lab gate proof when AGENTS.md requires it.

- [ ] Merge `main` into the branch before the first push.
- [ ] Open as a draft. Mark ready after the final push to run the required CodeQL
      and Dependency Review checks. Renovate PRs start these checks on push. For other
      PRs, run `gh pr ready <n> --undo`, then `gh pr ready <n>` after a later push.
- [ ] Require green CI and apply the [review rules](../AGENTS.md#method-same-as-ibkr).
- [ ] For required reviews, read the general review and all threads. Address every remark, including
      cleanup, as required by AGENTS.md, and record the review link and
      reviewed head SHA. Repeat after each new commit.

Run `pr-ship` from the main session after these review checks. Keep publication
and live-write authority separate. Docs-only PRs require local-link and whitespace checks only. They do not run
application tests, image builds or scans, dependency review or CodeQL. Code PRs
retain those checks, including CodeQL errors and medium-or-higher security findings.

Review evidence: <!-- completed review URL and reviewed commit SHA -->
