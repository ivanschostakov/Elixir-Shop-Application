# Order synchronization: first rollout

By default the new rollout stays off. It does not register subscriptions
or replay historical events. A shadow worker can capture a comparison
without updating the three order records. Only an explicitly allowlisted
payment canary can update the local payment status. A separate customer
view canary can publish a verified MoySklad order revision to the app.

From the backend working directory:

```sh
python -m src.workers.order_sync_audit --order EP-ALASDJE2
python -m src.workers.order_sync_audit --limit 55
python -m src.workers.order_sync_audit --payment <paymentin-uuid>
python -m src.workers.order_sync_audit --composition EP-ALASDJE2
```

The second command selects recent orders with a rejected CRM stage event.
It uses a PostgreSQL read-only transaction for selection, then verifies the
current CRM deal, MoySklad payment documents, and, where relevant, the old
IntellectMoney invoice. It does not replay the event or update the order.

- The new manager-payment path starts from the posted `paymentin` document.
  `--payment` follows its invoice/order reference, requires a unique linked
  native app order, and tests the exact receipt. CRM stage changes are
  reported for comparison and are not a new payment trigger.
- `ORDER_SYNC_MIXED_MANAGER_ENABLED`: on by default for verified native app orders. Recognizes mixed
  manager payments only when the exact local cash and authorized spend
  match both documents and the actual linked payment. The local reservation
  is marked applied, not released for reuse. It will not apply a mixed receipt
  while the previous QR can still accept payment.
  An IntellectMoney `Refund` state is never accepted automatically. An
  operator can supply a verified dashboard cancellation for the exact
  invoice after confirming its only operation was canceled and no funds
  were taken. The reconciliation keeps that operation ID in the audit log.
- `ORDER_SYNC_MS_WEBHOOK_SECRET` and `ORDER_SYNC_MS_ACCOUNT_ID`: unset by
  default. The shadow receiver at `POST /webhooks/moysklad` expects the
  vendor's `requestId` query parameter and an `X-Order-Sync-Secret` header
  inserted by a trusted receiver proxy. It stores normalized entity
  references in `webhook_deliveries` under `moysklad_order_shadow`. No
  payload URL is followed. Do not put the backend credential in a
  subscription URL or access logs.
- For a separate MoySklad subscription without a trusted proxy, use the
  HTTPS path `/api/v1/webhooks/moysklad/direct?key=<random-32-byte-hex>`.
  Keep this separate, inbox-only key out of chat, shell arguments, reverse
  proxy access logs and Git; configure only its SHA-256 digest as
  `ORDER_SYNC_MS_DIRECT_KEY_SHA256` together with `ORDER_SYNC_MS_ACCOUNT_ID`.
  Uvicorn skips access logs for this route. Order UPDATE and paymentin
  CREATE/UPDATE are accepted by default. Start with payment mode `shadow`
  and an explicit `ORDER_SYNC_MS_PAYMENT_CANARY_CODES` list.
- `ORDER_SYNC_MS_PAYMENT_MODE=shadow`: process normalized `paymentin` CREATE
  and UPDATE events at most once per worker tick. Accept either a direct order
  allocation or an invoice allocation, and retain the outcome. This mode
  cannot update the order. `apply` only updates orders explicitly listed in
  `ORDER_SYNC_MS_PAYMENT_CANARY_CODES`, after those receipts are verified.
  Legacy polling and CRM paid transitions cannot settle the allowlisted orders.
- `ORDER_SYNC_MS_PAYMENT_ALL_ENABLED=true` with payment mode `apply` replaces
  the explicit allowlist with verified native app manager handoffs. A CRM
  status can queue the same document check if a callback is missed, but is
  not proof of payment. The fallback also checks that an old bank QR is
  closed before applying manual payment. It does not create invoices,
  move money, change the handling of normal SBP or trigger delivery creation.
- `ORDER_SYNC_COMPOSITION_SHADOW_ENABLED`: compare a scoped native app order
  after its linked amoCRM update or a MoySklad order event. Uses amoCRM
  External ID, MoySklad assortment UUID, and quantity. Delivery rows are
  excluded from the merchandise comparison and list prices are not imported. Outputs
  directions as candidates, never writes a composition to either system.
- `ORDER_SYNC_CUSTOMER_VIEW_CANARY_CODES`: empty by default. The comparison
  and order workers can publish the verified MS number, product lines, quantities, unit
  prices, discounts, delivery, tracking number, accounting total and cash
  recorded in MS. It accepts neither a different buyer nor a different
  organization or currency. It does not update a delivery address once a
  shipment or carrier request exists. Checkout items and payable amounts are
  retained separately. If a new amount differs, the API withholds the QR
  and opens an order review; the existing provider invoice is not canceled
  or overwritten. A CRM budget or a display amount never proves payment.
- The order worker refreshes up to 20 explicitly named orders, with one
  refresh per worker tick and a deduplicated 15-minute catch-up per order.
  It handles `customerorder`, `demand`, `salesreturn`, `paymentout` and `cashout`
  events when the authenticated receiver is configured. It verifies the
  complete chain of document IDs, payee, organization and currency before
  displaying posted shipments, goods returns and allocated outgoing payments.
  It does not issue a refund, change payment state, or create a shipment.
- `ORDER_SYNC_MS_FULFILLMENT_WEBHOOK_ENABLED=true` also accepts CREATE,
  UPDATE and DELETE of `demand`, `salesreturn`, `paymentout`, and `cashout`
  on the direct route. Register those subscriptions at the same direct
  endpoint as the order and paymentin events, without altering other
  integrations' subscriptions. Start on the customer-view allowlist,
  verify event traffic and linkage, then expand the view rollout. A deleted
  or moved document rechecks orders already referencing it; returning goods
  is not proof of a refund.
- `ORDER_SYNC_CUSTOMER_VIEW_EVENT_ENABLED`: off by default. After validating
  the authenticated receiver on the allowlist, this flag applies verified
  order-view events to other linked orders without polling them individually.
  The 15-minute fallback still only covers the explicit allowlist. Unlinked
  `customerorder` events are discarded before reaching the worker: the initial
  order contents already come from checkout. Do not repoint existing company
  subscriptions to the shop; use a trusted fan-out or a separate subscription.
- Configure `MOY_SKLAD_ORDER_RECIPIENT_NAME_ATTRIBUTE_ID` and
  `MOY_SKLAD_ORDER_RECIPIENT_PHONE_ATTRIBUTE_ID` only after the two string
  order attributes have been identified and mapped in the widget. New app
  orders seed the attributes. Changes before dispatch affect only the order
  view, not account data. No free-text or counterparty fallback is used.

Before registering the production subscription, confirm delivery through
the authenticated proxy and check the event shape, volume and retention.
Before enabling writes to MS or amoCRM, prove amgroup isolation on repeat
saves of the app channel. `EP-HVFKCLX2` is a counterexample to assuming the
same amounts in all three systems: 2474.10 RUB in the app, 3449.30 RUB in
MS, and system budget changes in amoCRM. The journal does not identify
the writer for each change. A received shadow event is not an applied
change. Catalog and customer-profile writeback, initiating refunds, mixed
unsupported operations, and delivery/recipient changes after dispatch remain
outside this rollout. Inspect the read-only audit before enabling either
canary. For the first customer-view canary, leave the payment mode off and
enable a small list of order codes; the catch-up path does not require a
public sender to be provisioned yet. Roll back by clearing the canary and
restarting workers. Set up trusted delivery before adding subscriptions.
