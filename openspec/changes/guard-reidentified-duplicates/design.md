## Context

The identity of a row is `BD#v3#<account>:<KIND>:<namespace>.<key>`. The namespace is a hash of all rows of the notice (`notice_namespace`). The key hashes the row content and its rank (`ranked_trades`). `ordinary_namespace` protects only the repayment case. Other row-set changes give new identities for the whole notice.

`select_account_activities` finds a duplicate in two ways. It matches the exact identity in the ledger. It also matches unowned rows by proximity (`_manual_rows`). `_manual_rows` skips every row whose comment starts with `BD#v3#`. A connector-owned row with a stale identity is therefore never found. The audit item R1 and an offline replay show: zero duplicates, zero errors, creation selected.

## Goals / Non-Goals

Stop the silent re-creation now, with no change to identities. Do not change the key. Do not migrate markers.

## Decisions

- Add the guard in `select_account_activities`, after the manual assignment and before the candidate joins the selected list. A candidate that a manual row consumed is a duplicate, and the guard does not apply to it. This keeps the manual resolution path working.
- Compare the existing connector-owned row with the candidate on type, security (symbol or ISIN, as `_same_security`), date, quantity, unit price and fee. Use exact Decimal equality. Use only active rows of the same account.
- Build the set of identities that the current run produces from every candidate marker, including markers that are already duplicates or conflicts. An existing row whose identity is in this set belongs to a current row. The guard ignores it.
- A match gives `possible_duplicate` and withholds only that candidate. Independent candidates continue. The existing exit table already lists `possible_duplicate` as exit 1.
- Rows with the same notice identity are not compared with each other. The rank logic stays as it is.
- Simulation and real mode share this function. They report the same code.
- The guard never writes, edits or deletes. For a distinct identical execution, the operator records the activity manually and the existing manual matching consumes it. For the same execution under a new identity (parser change), a manual record would double the position: the operator adds nothing and the maintainer ships identity preservation, as done for the capital repayment.

## Risks / Trade-offs

- A real second identical execution is rare. The operator must act once in that case. This cost is lower than a silent duplicate in a financial ledger.
- If an old notice leaves the source window, its rows no longer produce their identities. A later identical execution is then blocked until the operator records it. This is the safe direction.
- The guard reads rows that the run already loads. The coverage of the ledger read is unchanged.
- Rollback: use the previous image. The guard writes nothing.

## Open Points

None. The identity change stays a later change.
