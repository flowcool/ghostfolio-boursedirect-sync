# Design

Use the bounded transport retry pattern in IBKR `ibkr.py`, function
`_ibkr_get`. Wait 1, 2 and 4 seconds before the three retries. Retry only
timeouts and connection errors. Log the operation name and delay.

Apply the policy to account list, account detail, activities, symbol lookup
and anonymous token exchange. Ghostfolio checks the access token and signs
a session token without changing the portfolio. Keep the existing review
confirmation schedule with four reads. Do not stack two retry schedules.

Use a 120-second read limit on cash account detail, as in IBKR
`ghostfolio.py`, function `ghost_update_cash_balance`. Keep one request
per financial write. A missing row after a timeout does not prove that the
server abandoned the write.
