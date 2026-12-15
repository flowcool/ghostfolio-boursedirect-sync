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

#### Scenario: Earlier rows of a notice with a reinvestment
- **WHEN** a repeat run reads a notice whose ETF purchase and ordinary coupon were imported before this operation was supported
- **THEN** the run keeps those activities, creates no duplicate of them, and creates only the reinvestment BUY
