## Why

Cash can omit movements after the last statement. A live run can also write cash when a simulation with the same errors blocks cash.

## What Changes

The operator approved option A on 2026-12-16. Block cash if a custody fee or a stopped operation is dated after the latest closing. Apply the same cash decision in both modes. Any run error or outcome that requires user action blocks cash, even when an independent activity can import.

| Scope | Operation | Cash treatment |
| --- | --- | --- |
| In | Custody fee or stopped operation, including an unknown operation | Compare the printed date with the latest closing. |
| In | BUY, SELL, coupon, capital repayment, optional dividend reinvestment and attributed TTF | Use the existing exact amounts when cash is eligible. |
| Out | Custody fee amount | Leave the amount unread. |

## Non-goals

Activity selection and activity exit rules stay as before.

## Capabilities

### Modified Capabilities

- `notice-import` checks cash eligibility before reading or writing the cash balance.
