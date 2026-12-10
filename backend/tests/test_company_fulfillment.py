from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from src.app.services.orders import company_fulfillment as fulfillment
from src.app.services.orders import company_order_events as events


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def accounting_graph():
    ids = {kind: uuid4() for kind in ("customerorder", "demand", "salesreturn", "paymentout", "agent", "org", "currency")}

    def reference(kind):
        return {"meta": {"href": f"https://api.moysklad.ru/api/remap/1.2/entity/{kind}/{ids[kind]}", "type": kind}}

    def document(kind, **kwargs):
        return {"id": str(ids[kind]), "agent": reference("agent"), "organization": reference("org"),
                "rate": {"currency": reference("currency")}, "applicable": True, **kwargs}

    root = document("customerorder", demands=[reference("demand"), reference("demand")])
    stored = {
        "demand": document("demand", customerOrder=reference("customerorder"), returns=[reference("salesreturn")]),
        "salesreturn": document("salesreturn", demand=reference("demand"), sum=15000,
                                payments=[reference("paymentout"), reference("paymentout")]),
        "paymentout": document("paymentout", sum=10000, operations=[{**reference("salesreturn"), "linkedSum": 10000}]),
    }

    async def get_document(kind, identity):
        assert ids[kind] == identity
        return stored[kind]

    return root, stored, ids, SimpleNamespace(get_fulfillment_document=AsyncMock(side_effect=get_document))


@pytest.mark.anyio
async def test_partial_refund_and_return_are_distinct_and_reference_duplicates_are_ignored(accounting_graph):
    root, _, ids, client = accounting_graph
    reply = await fulfillment.read_fulfillment(client, root)
    assert reply == {"shipments_count": 1, "returns_count": 1, "goods_return_rubles": "150.00",
                     "refunded_rubles": "100.00", "document_refs": sorted(str(ids[k]) for k in ("demand", "salesreturn", "paymentout"))}
    assert client.get_fulfillment_document.await_count == 3
    assert await fulfillment.resolve_order_references(client, "paymentout", ids["paymentout"]) == {ids["customerorder"]}


@pytest.mark.anyio
async def test_one_payout_can_refresh_returns_from_two_orders(accounting_graph):
    _, stored, ids, _ = accounting_graph
    extra = {kind: uuid4() for kind in ("customerorder", "demand", "salesreturn")}

    def ref(kind, uid):
        return {"meta": {"type": kind, "href": f"https://api.moysklad.ru/api/remap/1.2/entity/{kind}/{uid}"}}

    stored["paymentout"]["operations"].append(ref("salesreturn", extra["salesreturn"]))

    async def get(kind, identity):
        if identity == ids[kind]:
            return stored[kind]
        assert identity == extra[kind]
        if kind == "salesreturn":
            return {"id": str(identity), "demand": ref("demand", extra["demand"])}
        return {"id": str(identity), "customerOrder": ref("customerorder", extra["customerorder"])}

    client = SimpleNamespace(get_fulfillment_document=get)
    assert await fulfillment.resolve_order_references(client, "paymentout", ids["paymentout"]) == {
        ids["customerorder"], extra["customerorder"],
    }


@pytest.mark.anyio
async def test_unposted_money_does_not_count_as_a_refund(accounting_graph):
    root, stored, _, client = accounting_graph
    stored["paymentout"]["applicable"] = False
    result = await fulfillment.read_fulfillment(client, root)
    assert result["goods_return_rubles"] == "150.00"
    assert result["refunded_rubles"] == "0.00"


@pytest.mark.anyio
async def test_wrong_shipment_is_rejected(accounting_graph):
    root, stored, _, client = accounting_graph
    stored["demand"]["customerOrder"]["id"] = str(uuid4())
    with pytest.raises(ValueError, match="different order"):
        await fulfillment.read_fulfillment(client, root)


@pytest.mark.anyio
async def test_incomplete_or_inconsistent_payout_is_rejected(accounting_graph):
    root, stored, _, client = accounting_graph
    stored["paymentout"]["operations"][0]["linkedSum"] = 10100
    with pytest.raises(ValueError, match="Ambiguous refund allocation"):
        await fulfillment.read_fulfillment(client, root)


@pytest.mark.anyio
async def test_recheck_deduplicates_order_within_window():
    identity = uuid4()
    db = SimpleNamespace(scalars=AsyncMock(return_value=SimpleNamespace(all=lambda: [identity, identity])),
                         execute=AsyncMock(), commit=AsyncMock())
    await events.enqueue_recheck(db, codes={"EP-TEST"}, bucket=88)
    statement = db.execute.await_args.args[0]
    assert "ON CONFLICT DO NOTHING" in str(statement)
    values = statement.compile().params
    assert values["delivery_id_m0"] == f"88:{identity}"
    assert values["payload_json_m0"]["event"] == {"id": str(identity), "type": "customerorder", "action": "UPDATE"}
    assert "delivery_id_m1" not in values


@pytest.mark.anyio
async def test_order_outside_canary_is_not_fetched(accounting_graph):
    _, _, ids, client = accounting_graph
    client.get_customer_order = AsyncMock()
    db = SimpleNamespace(scalars=AsyncMock(return_value=SimpleNamespace(all=lambda: [])))
    result = await events.refresh_company_order(db, client,
        {"id": str(ids["customerorder"]), "type": "customerorder", "action": "UPDATE"}, codes={"EP-OTHER"})
    assert result == {"outcome": "no_unique_app_order"}
    client.get_customer_order.assert_not_awaited()
