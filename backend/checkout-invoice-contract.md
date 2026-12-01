# Checkout invoice ownership

The mobile wire contract remains `ms_checkout_version: 2`, document export
version 1. A manager handoff is not payment: it requires a linked amoCRM deal
and a live verified MS customer order and stock reservation. A client that
accepts an unknown amount can receive `pending`, `amount_rubles: null` and
`awaiting_settlement: true` on an order without a frozen cash quote. With
`quoted_cash_rubles` the application may collect only the verified amount.
A handoff for manual review does not confirm that amount or mark the order paid.
A zero allowance alone is not evidence of a settled invoice.

For a quoted settlement the accounting order, invoice, and cash due must
match. For orders already owned by the backend, the existing verification of
the amoCRM cash-due field also applies. For an amgroup-owned order, the app
publishes the verified figures to the linked deal asynchronously. The deal
budget is a reporting field. Payment uses the amount verified in МойСклад.

## Ownership and routing with amgroup

`MOY_SKLAD_AMGROUP_CHECKOUT_ENABLED=true` selects this ownership for new app
orders. The API and checkout workers must run the same release. The order
snapshot fixes ownership at creation, so changing the flag applies to new
orders and preserves the owner of work in progress.

The application creates and verifies the order in МойСклад. It exports a new
order with the integration marker cleared. amgroup creates the deal and writes
the link back to the order. The app reads this link from the original order and
checks the CRM account, pipeline, and document IDs before saving the deal ID.
The QR can be issued while the deal is still being routed. Confirming transfer
to a manager requires a verified deal and its acknowledgement.

Map the МойСклад status «Новый заказ» to the neutral stage «Новый заказ» in
amoCRM. Only that stage runs the sales-channel router. «Сайт» goes to «САЙТ»,
iOS and Android to «Заказ с приложения», and Telegram to «ЗАКАЗ С ТГ».
The routing rule must evaluate after the field is present. The dedicated
SBP-only channels for zero and positive spend must reach the app stage as well. The app publishes the
original platform from its checkout snapshot for orders with a known platform.

## QR deadline for mobile SBP

New automatic SBP checkouts freeze a single UTC deadline at request ingress.
Retrying, closing the app, or restarting the worker does not reset it. The
first verified QR must be bound to the original provider invoice **before**
the deadline. At 150 seconds without that receipt, collection stops. A separate
SQL-backed worker delivers the same order to its CRM deal; it does not need a
robot invoice or a running Redis queue. If a bank submission may have happened,
the deal is marked for payment reconciliation, not a replacement payment.
Keep the original provider reference to reconcile paid callbacks.

An explicit manager order does not wait for an invoice. Normal delivery
requires a verified order and reservation, and an acknowledged CRM update.
If only the deal can be verified, send it to manual review without confirming
stock, cash due, or payment. When CRM is unavailable, persist and retry delivery;
the deadline cuts off QR issuance, not network delays or human response time.

## Posting confirmed IntellectMoney receipts

Set `MOY_SKLAD_APP_SBP_PAYMENT_ACCOUNT_ID` to the verified organization account
and `MOY_SKLAD_APP_SBP_PAYMENTS_FROM` to the activation timestamp including its
UTC offset. The worker posts payments for orders placed from that timestamp.
Both settings must be present. The same orders should use a single writer for
incoming payments across the application, MoySklad, and CRM widgets.

The job is queued after SBP reconciliation. Before creating a document it reads
both IntellectMoney payment state and invoice details. The merchant, order,
invoice, RUB amount, `Paid` invoice state, `Ok` bank step, zero remaining balance
and empty refund list must all agree. It verifies the MoySklad buyer,
organization, receiving account and document. A matching payment is reused and
conflicting payment or VAT information requires accounting review. The worker
uses one synchronization ID per bank invoice and confirms the reported paid
amount and document link after posting.

## Merchandise prices on export

New orders freeze `ms_position_pricing_version: 2`, catalog unit prices and
catalog discount rates at checkout. MS receives the catalog price and a
per-position percentage (up to eight decimal places). Ordinary merchandise
discounts are applied first; app welcome credit is allocated over those net
goods in whole kopecks. When necessary, units of one SKU are split between
two rates to reproduce the exact discounted total. Delivery keeps its price
and a zero discount. The original program rate, effective export rate and
allocated welcome credit are included in both customer-order comments and
CRM deal comments when they differ. Previous pricing snapshots keep their
original representation when replayed.

The external settlement wallet never enters these percentages: subtract it
only from the verified gross to obtain cash due. For example, 690.00 and
2790.00 at 10% off, followed by 1000.00 welcome credit, yield 422.72 and
1709.28. Delivery of 352.10 gives 2484.10 gross; a separate wallet debit of
10.00 leaves 2474.10 to collect.

## Full-price invoice issuer

`MOY_SKLAD_APP_INVOICE_CHANNEL_ID` is **unset by default**. It names a
dedicated MS sales channel, not an existing platform analytics channel.
Before setting it, the MS administrator must verify in a test company that
all other invoice issuers and order/invoice repricing rules (including robots
05/06) exclude that channel. If a widget action can change prices or issue
invoices, verify its behavior on the same channel. Keep amgroup deal creation,
fulfillment, shipment, and ordinary accounting enabled as appropriate. An app
lock cannot fence an external issuer. Configure the robots in МойСклад before
enabling this setting.

### Production channel: provisioned, not released (2026-11-28)

The dedicated sales channel «Приложение — QR без списания МС» has MS ID
`626728e1-eb42-11f1-0a80-1a2e0063fa86`. Leave the backend setting unset until
the release check passes.

* Robots 365 subscribes robot 05 to customer-order creation. Its entry guards
  check for no invoice, no processed-bonus flag and no shipment; they do not
  exclude the new channel. Robot 04 can resync invoice lines when order
  positions change. Robot 17 can restore a spent-balance field on update.
* In the amgroup widget, the sales-channel exclusion is for **creating deals**.
  It does not specify write protection on a deal already linked to an order.
  The displayed change-price and set-discount permissions are per user. Do
  not disable them for all users or disable deal creation as a substitute.
* Require an explicit channel exclusion for invoice issuance and repricing.
  Keep deal creation, the manager's access, the order reservation and
  fulfillment updates active. Confirm the ordinary-channel behavior.
* Before activation, use a labeled test order that amgroup links, with discounted
  merchandise, nonzero delivery and zero requested MS debit. Process the MS
  create and update events and save the linked deal in the widget. Require
  evidence the events were handled or explicitly skipped, not simply queued
  or dropped. Reread order lines, delivery, exact cash due, linked invoices and
  the deal. No invoice, repricing, debit or duplicate may appear. Only then
  test QR issue and retry against a non-charging payment provider.

Only new eligible snapshots freeze that channel. An eligible standard order
does not request a balance; an automatic zero order must have both a zero
quoted wallet and a zero allowance. The backend verifies the actual channel,
order/buyer/organization, RUB, totals, unpaid/unshipped status and reservation.
For the legacy app-owned invoice route with settlement enabled, it reads the
identified live card/report and requires an exact zero before issuing and
accepting its own full-price invoice. It
never writes a spent amount, a processed flag or a ledger payment to simulate
a robot result. A change of channel configuration invalidates old app-owned
intents rather than granting permission on a different channel.

New eligible orders freeze an explicit `direct_zero_checkout` quote on that
exclusive channel. The app verifies the exported order, buyer, reserve, exact
cash and zero balance without creating or awaiting an MS invoice. For SBP it
then requests the bank QR. In automatic SBP a debt has zero spendable balance.
A manager order never requests a QR. A missing
balance, changed identity or unexpected MS invoice is not treated as zero.

On shared channels the existing non-settlement SBP v2 protocol is unchanged:
adopt a linked invoice or issue one under the durable POST fence after checking
both the order and external code. A last live link check narrows the race but
is not a distributed lock against external writers. A shared-channel manager
or settlement order cannot use this SBP exception to issue a new invoice.
On the exclusive channel, persist the one-shot send intent before POST, use
the same external code and sync ID, then read the unique two-way document
link. After a lost reply recover the same document or reconcile; never erase
the marker. After an ambiguous gateway reply read the known invoice or stop.

## Positive external balance

Outside the isolated direct-SBP channel, 05/06 own the order-to-invoice
calculation. The app reads the unique linked, processed invoice and checks
exact cash, spend labels, current wallet and competing orders.

For legacy intents without a frozen one-minute deadline, after an actual
missing or unprocessed invoice is observed for positive MS
spend, the checkout worker schedules a new check 20 seconds later. On another
such observation it verifies the same order and stock, saves an irreversible
handoff decision, and tags the existing linked CRM deal for balance review.
Only a CRM read-back of the tag and payment method counts as acceptance.
No QR, second order, second deal, or additional debit is created. Recovery
after a lost response resumes that decision. A late invoice does not resume
automatic collection. Rate limits, repricing and ambiguous provider submissions
are not evidence of a slow robot and cannot trigger this switch.

For new automatic IntellectMoney orders with positive external balance,
`MOY_SKLAD_APP_BALANCE_CHANNEL_ID` enables a separate sales channel.
Exclude this channel from the same invoice and repricing rules as the zero
channel. Route it to the app stage in amoCRM and keep order, cash-receipt and
shipment accounting enabled. Verify those paths on a test-company order
before setting the channel in production. The ordinary MS account needs to
show the full amount shipped against the exact cash amount received.

After checking the order, stock and live balance, the app commits a hold per
MS counterparty with the IntellectMoney send intent. The held amount is exact
to the kopeck. App retries recover the same attempt and other app orders
cannot use the same balance while the hold is active. A confirmed bank
cancellation releases an unpaid hold. After a bank payment, the app checks
the order and wallet again before advancing it and preserves the bank amount
if the balance changed. A paid hold clears after the MS order shows the exact
shipment and cash receipt amounts. A failed reconciliation retains the hold
and requires review. Other sales channels can still change the MS balance
because this hold lives in the app.
