# Issue: checkout timeouts during the July sale

- Reported 2026-07-14 by the support desk; P1 because paying customers are blocked.
- Risk: the payment gateway times out after 30 seconds when the queue backs up.
- Risk: the retry job can charge a card twice if the first call actually succeeded.
- Action: Priya will add an idempotency key to the charge call.
- Decision: we agreed to cap the sale queue at 500 orders until the fix ships.
