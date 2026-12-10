"""Verify accounting documents without creating a shipment, refund, or payment."""
from decimal import Decimal

from src.integrations.moysklad.settlement_checkout import entity_id, money
from src.integrations.moysklad.webhook_settings import FULFILLMENT_ENTITIES


MAX_DOCUMENTS = 12


def document_ref(value, allowed):
    kind = ((value or {}).get("meta") or {}).get("type") if isinstance(value, dict) else None
    reference = entity_id(value)
    if kind not in allowed or not reference:
        raise ValueError("Invalid MoySklad document reference")
    return kind, reference


def _references(rows, allowed):
    if rows is None:
        return set()
    if not isinstance(rows, list) or len(rows) > MAX_DOCUMENTS:
        raise ValueError("Too many or incomplete linked documents")
    return {document_ref(row, allowed) for row in rows}


def _parties_and_currency_match(row, root):
    fields = ("agent", "organization")
    if not all(entity_id(root.get(key)) is not None and entity_id(root.get(key)) == entity_id(row.get(key))
               for key in fields):
        return False
    expected, actual = root.get("rate") or {}, row.get("rate") or {}
    return bool(entity_id(expected.get("currency")) and entity_id(expected.get("currency")) == entity_id(actual.get("currency"))
                and money(actual.get("value", 1)) == 1)


async def resolve_order_references(client, kind, document_id):
    """Resolve only typed relationships. Never follow a webhook-supplied URL."""
    if kind == "customerorder":
        return {document_id}
    if kind not in FULFILLMENT_ENTITIES:
        return set()
    seen = {}

    async def document(doc_kind, identity):
        key = doc_kind, identity
        if key not in seen:
            if len(seen) >= MAX_DOCUMENTS:
                raise ValueError("Too many related MoySklad documents")
            data = await client.get_fulfillment_document(doc_kind, identity)
            seen[key] = data if entity_id(data) == identity and not data.get("deleted") else None
        return seen[key]

    async def demand_order(identity):
        demand = await document("demand", identity)
        if demand and demand.get("customerOrder"):
            return document_ref(demand["customerOrder"], {"customerorder"})[1]
        return None

    data = await document(kind, document_id)
    if not data:
        return set()
    if kind == "demand":
        parent = await demand_order(document_id)
        return {parent} if parent else set()
    if kind == "salesreturn":
        returns = {("salesreturn", document_id)}
    else:
        operations = data.get("operations") or []
        if len(operations) > MAX_DOCUMENTS:
            raise ValueError("Too many refund allocations")
        returns = _references([row for row in operations if (row.get("meta") or {}).get("type") == "salesreturn"],
                              {"salesreturn"})
    orders = set()
    for _, return_id in sorted(returns):
        returned = await document("salesreturn", return_id)
        if returned and returned.get("demand"):
            _, demand_id = document_ref(returned["demand"], {"demand"})
            if parent := await demand_order(demand_id):
                orders.add(parent)
    return orders


async def read_fulfillment(client, root):
    """Count posted shipments and goods returns separately from documented refunds."""
    documents = {}

    async def get(kind, identity):
        key = kind, identity
        if key not in documents:
            if len(documents) == MAX_DOCUMENTS:
                raise ValueError("Too many related MoySklad documents")
            data = await client.get_fulfillment_document(kind, identity)
            if entity_id(data) != identity or data.get("deleted") or not _parties_and_currency_match(data, root):
                raise ValueError("Unverified related MoySklad document")
            documents[key] = data
        return documents[key]

    shipments, returns, refunded = set(), {}, Decimal(0)
    payout_allocations = set()
    for _, shipment_id in sorted(_references(root.get("demands"), {"demand"})):
        shipment = await get("demand", shipment_id)
        if document_ref(shipment.get("customerOrder"), {"customerorder"})[1] != entity_id(root):
            raise ValueError("Shipment belongs to a different order")
        if shipment.get("applicable") is not True:
            continue
        shipments.add(shipment_id)
        for _, return_id in sorted(_references(shipment.get("returns"), {"salesreturn"})):
            returned = await get("salesreturn", return_id)
            if document_ref(returned.get("demand"), {"demand"})[1] != shipment_id:
                raise ValueError("Return belongs to a different shipment")
            if returned.get("applicable") is not True or return_id in returns:
                continue
            gross = money(returned.get("sum"))
            returns[return_id] = gross
            for kind, payout_id in sorted(_references(returned.get("payments"), {"paymentout", "cashout"})):
                payout = await get(kind, payout_id)
                if payout.get("applicable") is not True:
                    continue
                allocations = payout.get("operations") or []
                if not 1 <= len(allocations) <= MAX_DOCUMENTS:
                    raise ValueError("Incomplete refund allocations")
                matches = [row for row in allocations if (row.get("meta") or {}).get("type") == "salesreturn"
                           and entity_id(row) == return_id]
                if (len(matches) != 1 or sum(money(row.get("linkedSum")) for row in allocations) > money(payout.get("sum"))
                        or (payout_id, return_id) in payout_allocations):
                    raise ValueError("Ambiguous refund allocation")
                refunded += money(matches[0]["linkedSum"])
                payout_allocations.add((payout_id, return_id))
    goods = sum(returns.values(), Decimal(0))
    if refunded > goods:
        raise ValueError("Refunds exceed the returned goods total")
    return {"shipments_count": len(shipments), "returns_count": len(returns),
            "goods_return_rubles": format(goods / 100, ".2f"), "refunded_rubles": format(refunded / 100, ".2f"),
            "document_refs": sorted(str(identity) for _, identity in documents)}
