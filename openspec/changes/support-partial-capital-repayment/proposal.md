## Why

A Bourse Direct notice uses `AMORTISSEMENT PARTIEL` for a Prosus cash distribution paid as a capital repayment. The connector reports `unknown_operation`, and the daily run fails.

## What Changes

- Import the confirmed payment as a Ghostfolio `DIVIDEND` with a comment that identifies the payment form.
- Alert the operator when a validated payment exceeds EUR 10.00.
- Use the existing activity identity and duplicate checks for repeat runs.

| Scope | Operation | Treatment |
| --- | --- | --- |
| In | Prosus `AMORTISSEMENT PARTIEL` | Import the confirmed EUR credit as a dividend. |
| In | Ordinary coupon on the same notice | Verify that a repeat run keeps the existing coupon. |
| Out | Other capital repayments and share deliveries | Handle them under the current unsupported-operation rules. |

## Non-goals

Cost-basis changes, historical conversions, and share deliveries are outside this change.

## Capabilities

### Modified Capabilities

- `notice-import` adds support for the confirmed Prosus payment form and its alert.

## Impact

The change affects notice parsing, activity comments, and the existing run alert. It uses the current Ghostfolio import API.
