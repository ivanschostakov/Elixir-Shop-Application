# Recovering an authenticated checkout

An authenticated client may include a UUIDv4 `checkout_request_id` in
`POST /users/me/orders` (integrity action `orders:create`). Keep the same ID
and body until the outcome is known. The key is scoped to the authenticated
user. Legacy requests without the field and guest checkout are unchanged.

After a lost reply, use `GET /users/me/orders/by-request/{request_id}` with
`orders:read`. A 200 returns the same current `OrderRead` as lookup by order ID;
it does not prove payment or fulfillment. A 404 means there is no committed
mapping for this user, including while the original checkout is uncommitted.
GET does not create an order, resume an export, or trigger payment.

A repeated POST returns the existing order (200 or 202). While the original
transaction is still open, the duplicate waits at most one second for the key,
without holding a connection between attempts. On `409 checkout_request_in_progress`,
honor `Retry-After: 1`, look up the order, and retry the **same** POST if still
missing. Do not generate a new key on timeout or 404. A committed key with
different checkout terms returns `409 checkout_request_conflict`.

Apply Alembic revision `c6e841bf3d72` and restart **all** API instances before
enabling keyed clients. An older backend may ignore the optional field and
create an untracked order. The migration creates only the mapping table and
its indexes; no order backfill. Downgrade drops the mappings, not the orders:
do not replay outstanding keys across a downgrade.
