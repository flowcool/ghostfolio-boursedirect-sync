## MODIFIED Requirements

### Requirement: No duplicate activity

Duplicate: identical account/identity/date/type/security/currency/quantity/price/fee. Compare identity first lines; preserve notes. Moved/conflicting identities SHALL give `owned_activity_conflict`, except eligible corrections. Both modes match unchanged legacy/unowned trades by side/security(or ISIN)/quantity/price within two days: maximize one-to-one matches, minimize distance. Dividends match security/net within three days. Other nearby values give `possible_duplicate`. Never import review-held events. Malformed/unsupported reserved identities: `invalid_identity`, stop writes; read valid v1/v2 without migration ownership. Unproved optional migrations never make unchanged duplicates required actions.

Before the connector creates an activity that no existing activity matches, it SHALL look for an active connector-owned activity (comment starts `BD#v3#`) in the same account with the same type, security (symbol or ISIN), date, quantity, unit price and fee. The guard SHALL NOT apply if that activity has an identity that the current run produces for any row. If the guard finds such an activity, the connector SHALL report `possible_duplicate`, create nothing for that row, keep independent rows, and exit 1 under the existing notification rules. Both modes SHALL report the same code. Rows that share one notice identity SHALL keep their occurrence-rank behavior. The connector SHALL NOT delete or edit the existing activity. When the existing activity is the same execution, the operator SHALL NOT add an activity; the code stays until a connector release keeps its identity. When the notice proves a second identical execution, the operator records it manually in Ghostfolio. The existing matching of unowned activities then consumes it.

#### Scenario: Regeneration
- **WHEN** copies regenerated
- **THEN** same identities, no duplicates.

#### Scenario: Movement
- **WHEN** identity moved
- **THEN** `owned_activity_conflict`, no recreation.

#### Scenario: Invalidity
- **WHEN** identity malformed
- **THEN** `invalid_identity`, no writes.

#### Scenario: Repeat
- **WHEN** inputs repeated
- **THEN** only duplicates, zero creations.

#### Scenario: Duplicate coupon
- **WHEN** legacy coupon matches
- **THEN** duplicate, no DIVIDEND creation.

#### Scenario: Notice parsed with a changed row set
- **WHEN** an imported notice is parsed again with one more row, and its rows get new identities
- **THEN** the connector reports `possible_duplicate` for each row that matches an imported activity, creates nothing for it, imports the independent new row, and exits 1
- **AND** simulation reports the same code

#### Scenario: Identical rows in one notice
- **WHEN** one notice holds two identical rows and both are imported
- **THEN** a repeat run counts both as duplicates and reports no error

#### Scenario: Manual record resolves the case
- **WHEN** the operator records the matching activity manually in Ghostfolio
- **THEN** the next run counts the row as a duplicate, creates nothing and reports no `possible_duplicate`
