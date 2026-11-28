# Exact invoice allocation

`allocate-invoice-kopecks.cjs` is a reference for the **single invoice issuer**. It is not called by the shop or installed in Robots365. It neither creates an invoice nor reads or debits a wallet. Never run it as a second pricing writer on a shared sales channel.

Provide the validated payable order revision, each line's post-promotion amount in integer kopecks, quantity, explicit eligibility and the independently authorized debit. Do not pass catalogue prices or an unreserved wallet balance. The reference distributes the debit by largest remainder on eligible lines only; a separate delivery line may be marked ineligible. It rejects inconsistent totals. It also reports when one line would require two different unit prices. An adapter must preserve VAT, traceability, assortment and any quantity/lot constraints, or decline the operation.

Run `node --test integrations/moysklad/allocate-invoice-kopecks.test.cjs` from the repository root. The tested order has goods of 42,272 and 170,928 kopecks (welcome award already deducted), delivery of 35,210 and an ordinary wallet debit of 1,000. The three final positions are 42,074; 170,126; 35,210. The invoice and the exact amoCRM cash field must both read back **247,410 kopecks**. Neither the native amoCRM budget nor its reporting order-budget field determines the payable amount.

A production rollout also requires single-writer routing, a cross-channel reservation and recoverable idempotency, cancellation/release and return handling. See [invoice ownership](../../backend/checkout-invoice-contract.md). A successful arithmetic test alone is not a release approval.
