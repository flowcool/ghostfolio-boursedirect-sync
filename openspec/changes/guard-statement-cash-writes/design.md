## Cash eligibility

Reuse the account cash phase adapted from IBKR `ghostfolio.py:651–729`. Keep it after live activity confirmation. Apply one cash decision before either mode reads the destination cash balance.

Use the dates already read from Bourse Direct notices. Keep the custody row dates and discard the amounts. Use stop dates even when the activity rules waive or exclude the stop. Compare these dates with the latest closing for the source account.

Use existing run errors and outcomes that require user action for the other cash check. Keep the existing activity import conditions and exit rules. Use the same stored balance comparison in both modes.

Revert the code change to restore the previous cash decision. Keep the confirmed Ghostfolio state.
