## Context

The recorded notice evidence shows a cash credit equal to the broker's announced gross cash distribution. The broker identifies the capital repayment as the default payment form for this distribution. Obtain and replay the original before implementation to confirm the full row layout, exact date, and credit column. Keep the original and its evidence private.

## Goals / Non-Goals

Support the evidenced Prosus operation. Keep other corporate actions and historical positions outside this change.

## Decisions

- Use the existing notice parser and dividend path. The source rule is specific to Bourse Direct. Reuse the cash-dividend model in the IBKR connector's `ibkr.py`, `parse_cash_dividends`. Reuse the corroborated-cash check in the DEGIRO connector's `sync.py`, as the notice parser already does for trades.
- The connector includes the supported rows in each notice when it builds their identity. Use the original row set for existing activities, so that adding the repayment leaves the previous coupon identity intact. Build the repayment identity from the full supported row set and its source label. Use the first comment line to match identity on both sides. Verify the full payment comment on creation readback.
- Use `action_notifications.py` to group the nonblocking alert, as the IBKR connector does in `action_groups`. The proposed threshold is EUR 10 per row. It is above the observed EUR 3.08 payment and gives the operator a fixed review point for larger credits.

## Risks / Trade-offs

Ghostfolio records a dividend and does not change cost basis. The comment shows the broker's payment form. The ISIN guard limits the rule to the proved security. If the original shows any different amount fields or an ambiguous credit column, correct the proposal before implementation. Use the prior image for a code rollback. Keep confirmed activities and their exact readback evidence.
