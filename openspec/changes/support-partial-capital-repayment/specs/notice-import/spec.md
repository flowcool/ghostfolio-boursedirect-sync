## ADDED Requirements

### Requirement: Prosus cash distribution paid as a capital repayment

The connector SHALL recognize the exact operation label `AMORTISSEMENT PARTIEL` for Prosus ISIN `NL0013654783`. The source SHALL show a positive EUR credit. The absolute reported quantity times the gross unit price, rounded half up to cents, SHALL equal the gross amount. The gross amount SHALL equal the credit. Commission and any printed tax or tax credit SHALL be zero. A missing required field SHALL give `notice_unreadable`. An inconsistent amount SHALL give `amount_check_failed`. The connector SHALL withhold the invalid payment.

The connector SHALL import a valid payment as `DIVIDEND` on the printed date. Use quantity 1, the exact EUR credit as the unit price, and fee 0. Put `AMORTISSEMENT PARTIEL` in the activity comment after the identity marker and blank separator. Deduplicate the payment on repeat runs. Treat the reported source quantity as evidence for the credit calculation. The payment SHALL have zero effect on share count. If the cash-balance calculation includes the payment, count its credit once under the current cash-balance rules.

For each payment above EUR 10.00 selected for creation, the connector SHALL report `capital_repayment_review` as an operator action. The existing grouped alert SHALL ask the operator to verify the payment form against the notice. This finding alone SHALL permit import and give exit 0 with user action required. The alert SHALL omit the security and financial amounts. Once the payment is confirmed in Ghostfolio, repeat runs SHALL clear this action under the existing grouped alert rules.

#### Scenario: Confirmed payment with an ordinary coupon
- **WHEN** a run reads the retained notice with the Prosus cash distribution and the target already contains its ordinary coupon
- **THEN** the run adds exactly one Prosus dividend for the printed date and credit, confirms the exact activity, retains one ordinary coupon, and reports success
- **AND** a repeat run creates no activities

#### Scenario: Different operation or security
- **WHEN** a current notice uses a different, unsupported label or uses `AMORTISSEMENT PARTIEL` for another ISIN
- **THEN** the connector reports `unknown_operation` and withholds activities for the affected security under the existing stop rules

#### Scenario: Inconsistent payment evidence
- **WHEN** the Prosus row has a debit, nonzero commission or tax, or a credit that fails the amount checks
- **THEN** the connector reports `amount_check_failed` and writes no activity for that payment

#### Scenario: Payment above the review threshold
- **WHEN** otherwise valid payments are tested at EUR 10.00 and EUR 10.01 in separate runs
- **THEN** only the second run reports `capital_repayment_review`, follows the grouped alert rules, and exits 0 with user action required
- **AND** after confirmed creation, a repeat run no longer reports that action

#### Scenario: Cash balance includes the payment
- **WHEN** cash balance uses a statement that ends before the payment date and reads the same payment twice
- **THEN** the calculation adds the confirmed credit once
