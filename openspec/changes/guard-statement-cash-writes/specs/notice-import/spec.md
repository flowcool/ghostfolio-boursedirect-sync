## MODIFIED Requirements

### Requirement: Opt-in cash balance

`CASH_BALANCE` SHALL accept absent/0 (no amount read/write, `cash=not managed`) or 1; otherwise `invalid_configuration CASH_BALANCE` before service access.

Select `BD_ACCOUNT_REF` statements under notice rules; count/ignore others. Validate opening+movements=closing; consecutive opening=previous closing. Cash SHALL equal latest closing+later same-account BUY/SELL/coupon net, exact decimal EUR cents. Target SHALL be EUR.

Simulation and live runs SHALL use the same cash eligibility rules. Any run error or outcome that requires user action SHALL block cash regardless of activity selection. Report the reason for the block. Information messages do not block cash.

A custody fee or stopped operation dated strictly after the latest closing SHALL give `cash_unavailable`. This applies to stopped rows excluded or waived for activity import. A row on or before the closing does not block cash by date. A run error still blocks cash. Do not read custody fee amounts.

For eligible cash, log the closing date, later notice count and proposed amount. An equal stored balance gives `cash=unchanged` in both modes. Simulation SHALL report `cash=simulated` when live would write. Live SHALL write only the balance, once, and confirm readback before reporting `cash=updated`. A blocked balance gives `cash=unavailable`.

Unreadable Paperless documents block cash by date unless reliably dated strictly before latest closing; unreadable folder files block. No/malformed/inconsistent statements, broken chains, currency mismatch or unconfirmed write SHALL give `cash_unavailable`, exit 0 with user action if no other failure sets the exit status. Preserve activity selection and exit rules. Cash logs: dates/counts/amounts only; omit statement text/holder/address.

#### Scenario: Cash
- **WHEN** closing=348.66 EUR, later BUY=120.00 EUR net
- **THEN** simulate/store/readback 228.66 EUR.

#### Scenario: Off
- **WHEN** setting absent
- **THEN** no cash read/write; `cash=not managed`.

#### Scenario: Inconsistent statement
- **WHEN** reconciliation fails
- **THEN** `cash_unavailable`; activities unaffected.

#### Scenario: Invalid setting
- **WHEN** `CASH_BALANCE=yes`
- **THEN** `invalid_configuration CASH_BALANCE`, exit 1 before access.

#### Scenario: Old unreadable document
- **WHEN** Paperless date strictly precedes closing
- **THEN** the date does not block cash. Activity protections remain.

#### Scenario: Relevant unreadable document
- **WHEN** date unknown/at/after closing, or folder unreadable
- **THEN** cash blocked.

#### Scenario: Custody fee or stopped row after closing
- **WHEN** a custody fee or stopped row for the source account is dated after the latest closing
- **THEN** report `cash_unavailable` and write no cash. Exit 0 with user action if no other failure sets the exit status.

#### Scenario: Custody fee or stopped row covered by closing
- **WHEN** a custody fee or stopped row is dated on or before the latest closing and the run has no error or outcome that requires user action
- **THEN** the row does not block cash.

#### Scenario: Action required with an independent activity
- **WHEN** the same error or outcome that requires user action occurs in simulation and live runs, with or without a selected activity
- **THEN** both runs report the same cash block and write no cash.
