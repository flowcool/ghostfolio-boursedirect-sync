## ADDED Requirements

### Requirement: Ghostfolio transport recovery

For a Ghostfolio read or token exchange, the connector SHALL retry a timeout
or connection error up to three times. Wait longer before each retry. Keep
the existing review confirmation schedule. An HTTP response follows the
normal response rules. Never resend a financial write after an uncertain result.

The cash account read SHALL allow 120 seconds for a response after connection.
If access fails in the cash phase, report the phase. Do not attach a notice
identifier to that failure.

#### Scenario: Transient read failure
- **WHEN** a Ghostfolio read times out, then returns valid data on a retry
- **THEN** the run uses the returned data and continues.

#### Scenario: Cash read retries fail
- **WHEN** the cash account read and its three retries time out
- **THEN** report `ghostfolio_unreachable` during the cash phase, exit 1, and send no cash write.
