## ADDED Requirements

### Requirement: Optional dividend reinvestment

The connector SHALL recognize one optional dividend reinvestment in a notice. It consists of a `DIVIDENDE OPTIONNEL` row with a positive share quantity, a unit price and a zero debit, and an `ESPECES SUR OST REINVESTISSEMENT` row with a cash debit, both for the same ISIN. The notice SHALL also contain exactly one `COUPONS` row for that ISIN. The debit SHALL equal the quantity times the unit price, as exact decimals in EUR. A missing required field SHALL give `notice_unreadable`.

The connector SHALL import a valid reinvestment as one `BUY`. Use the delivered quantity, the unit price, fee 0 and EUR. Date the BUY with the printed date of the same-ISIN `COUPONS` row. Put `DIVIDENDE OPTIONNEL` in the activity comment after the identity marker and blank separator. The connector SHALL NOT infer a dividend from the debit. The ordinary coupon SHALL remain a `DIVIDEND` under the current rules.

The connector SHALL report `unknown_operation` and hold that security under the existing stop rules when a leg is missing, the same-ISIN coupon is missing or repeated, or the notice has more than one reinvestment pair for the ISIN. The connector SHALL report `amount_check_failed` and write no activity for that security from that notice when the debit differs from the quantity times the unit price. Independent securities SHALL continue. A `DIVIDENDE OPTIONNEL` row without its `ESPECES SUR OST REINVESTISSEMENT` row SHALL NOT give an activity.

If the cash-balance calculation includes the BUY and the coupon, the calculation SHALL count their net cash once, with their dates, under the current cash-balance rules.

#### Scenario: Valid reinvestment with a coupon
- **WHEN** a notice has a reinvestment of 12 shares at EUR 4.54 with a EUR 54.48 debit, a same-ISIN coupon of EUR 50.00, and an unrelated ETF purchase
- **THEN** the run creates one BUY of 12 shares at EUR 4.54 with fee 0 on the coupon date, one coupon of EUR 50.00, and the ETF purchase, and reports success
- **AND** a repeat run creates no activities

#### Scenario: Debit differs from quantity times price
- **WHEN** the debit is not equal to the quantity times the unit price
- **THEN** the connector reports `amount_check_failed` and writes no activity for that security from that notice

#### Scenario: Missing coupon
- **WHEN** the notice has the reinvestment pair and no same-ISIN `COUPONS` row
- **THEN** the connector reports `unknown_operation` and holds that security

#### Scenario: Missing leg or second pair
- **WHEN** the notice has only one of the two reinvestment rows, or two reinvestment pairs for the same ISIN
- **THEN** the connector reports `unknown_operation` and holds that security
- **AND** the other securities of the notice continue

#### Scenario: Cash balance includes the reinvestment
- **WHEN** cash balance uses a statement that closes before the coupon date and reads the same notice twice
- **THEN** the calculation counts the BUY net cash and the coupon once

## MODIFIED Requirements

### Requirement: No duplicate activity

Duplicate: identical account/identity/date/type/security/currency/quantity/price/fee. Compare identity first lines; preserve notes. Moved/conflicting identities SHALL give `owned_activity_conflict`, except eligible corrections. Both modes match unchanged legacy/unowned trades by side/security(or ISIN)/quantity/price within two days: maximize one-to-one matches, minimize distance. Dividends match security/net within three days. Other nearby values give `possible_duplicate`. Never import review-held events. Malformed/unsupported reserved identities: `invalid_identity`, stop writes; read valid v1/v2 without migration ownership. Unproved optional migrations never make unchanged duplicates required actions. Recognizing a new operation row in a notice SHALL NOT change the identity of any activity already created from the other rows of that notice.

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

#### Scenario: Earlier rows of a notice with a reinvestment
- **WHEN** a repeat run reads a notice whose ETF purchase and ordinary coupon were imported before this operation was supported
- **THEN** the run keeps those activities, creates no duplicate of them, and creates only the reinvestment BUY
