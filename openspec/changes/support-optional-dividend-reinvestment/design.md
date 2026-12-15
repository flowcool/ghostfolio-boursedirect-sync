## Context

The recorded evidence is one notice for one ISIN. It shows a `DIVIDENDE OPTIONNEL` row (+12 shares at EUR 4.54, zero debit) and an `ESPECES SUR OST REINVESTISSEMENT` row (EUR 54.48 debit). Both rows carry the option date. An ordinary `COUPONS` row of EUR 50.00 (250 x EUR 0.20) carries the payment date, which is later. The notice also holds an ETF purchase. The connector imported that purchase before this change. Keep the original and its evidence private.

The monthly statement that closed after the option date shows no EUR 54.48 movement. The posting date of the debit and of the shares is not proved by a ledger.

## Goals / Non-Goals

Support the evidenced pair. Keep other corporate actions, cost-basis changes and historical positions outside this change.

## Decisions

- Parse the pair in `notices.py` as one `BUY` trade with an operation label, as the capital repayment does. Reuse the BUY model of the IBKR connector's `ibkr.py` and the amount rule of the current BUY. Pair the rows by ISIN. Require exactly one reinvestment pair and exactly one same-ISIN `COUPONS` row in the notice. Compare the debit with quantity times price as exact `Decimal` values.
- Date the BUY with the printed date of the same-ISIN coupon row. This is an inference from the evidence. The payment date is when the shares are delivered and the debit posts. The cash balance counts notice movements that follow the latest statement closing. The statement closed after the option date and does not show the debit. The payment date counts the EUR 54.48 debit once. The option date would count it in no later movement set and would lose it. Task 1.2 confirms the posting date before the production write.
- Keep the identities of the existing rows. `ranked_trades` and `notice_namespace` in `sync.py` already exclude labelled rows from the namespace of ordinary rows. The capital repayment uses this. The new BUY carries an operation label and takes the same path. The ETF purchase and the ordinary coupon keep their namespace and rank. Test this with the identity of the ETF row before and after the change.
- Add the label to `trade_content` through the existing `operation_label` field. The label is the first comment line source, as for the capital repayment.
- Use the existing stop path for `unknown_operation` and `amount_check_failed`. A missing leg, a missing coupon or a second pair gives `unknown_operation` for the ISIN. A debit that differs from quantity times price gives `amount_check_failed`. Both codes withhold the activities of that security from the notice. Other securities continue.
- The cash balance reads the BUY net cash and the coupon by their dates through the existing rule. No new cash code is needed.

## Risks / Trade-offs

The dating rule is an inference. If the ledger shows another posting date, change the dating rule before production. The BUY changes the share count. The connector accepts this only for the proved pair. It does not infer a dividend, so Ghostfolio shows the EUR 54.48 as a purchase and the EUR 50.00 as the coupon. The cost basis equals the debit. Use the prior image for a code rollback. Keep confirmed activities and their exact readback evidence.
