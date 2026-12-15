## Why

A Bourse Direct notice can show an optional dividend paid in new shares. The notice has a `DIVIDENDE OPTIONNEL` row, an `ESPECES SUR OST REINVESTISSEMENT` row with a cash debit, and an ordinary `COUPONS` credit for the same ISIN. The connector reports `unknown_operation` and holds the security. The daily run fails. The same notice also holds an ETF purchase that is already imported.

## What Changes

- Import one reinvestment pair as one Ghostfolio `BUY`. The BUY has the delivered shares, the unit price, fee 0 and EUR. Its comment identifies the optional dividend reinvestment.
- Import the ordinary coupon of the same notice as the usual `DIVIDEND`. Infer no dividend from the cash debit.
- Date the BUY with the printed date of the same-ISIN coupon row.
- Stop on a pair that is incomplete, repeated, or has an amount mismatch.
- Keep the identity of every row already imported from the same notice.

| Scope | Operation | Treatment |
| --- | --- | --- |
| In | `DIVIDENDE OPTIONNEL` with its `ESPECES SUR OST REINVESTISSEMENT` debit | Import one BUY. |
| In | Ordinary coupon and other rows of the same notice | Keep the existing activities. |
| Out | Other corporate actions and share deliveries without the cash debit pair | Handle them under the current unsupported-operation rules. |

## Non-goals

Cost-basis changes, historical conversions, and other corporate actions are outside this change.

## Capabilities

### Modified Capabilities

- `notice-import` adds support for the optional dividend reinvestment and its stop rules.

## Impact

The change affects notice parsing, activity dating, activity comments and the opt-in cash balance. It uses the current Ghostfolio import API.
