import asyncio
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

from src.app.services.orders import crm
from src.integrations.moysklad.client import MoySkladClient
from src.integrations.moysklad.order_sync.description import _build_order_description
from src.integrations.moysklad.order_sync.positions import _build_customerorder_positions, discount_explanation
from test_order_amount_integrity import make_order


def discounted_order():
    # Catalog 100 -> sale price 90 -> referral 81 -> welcome 71, plus delivery 12.
    order = make_order(["90"], [1], "83", "12", [
        {"source_kind": "app_referral", "discount_percent": "10", "discount_amount": "9"},
        {"source_kind": "app_welcome", "discount_amount": "10"},
    ])
    order.order_number = order.order_code
    order.comment = "Комментарий покупателя"
    order.items[0].product_id = 11
    order.checkout_snapshot.update(ms_position_pricing_version=2, checkout_data={"items": [
        {"id": 11, "featureId": 1, "qty": 1, "price": 90, "subtotal": 90, "name": "Товар",
         "catalog_price": "100", "catalog_discount_percent": "10"}
    ]})
    return order


def test_both_manager_comments_explain_actual_export_without_overwriting_buyer():
    order = discounted_order()
    rows, missing = _build_customerorder_positions(moysklad_client=MoySkladClient(token="test"),
        assortment_refs={1: ("variant", UUID(int=1))}, order=order)
    assert not missing
    assert (rows[0]["price"], rows[0]["discount"]) == (10000, 29)
    text = discount_explanation(order)
    for required in ("скидка каталога 10%", "до приветственных 10%", "в МС 29%", "10.00 ₽",
                     "Доставка без скидки", "Баланс МС в эти проценты не входит"):
        assert required in text
    for comment in (_build_order_description(order), crm._checkout_lead_fields(order, "")[crm.CF["order_comment"]]):
        assert comment.count(text) == 1
        assert order.comment in comment
    assert order.delivery_total == Decimal("12")


def test_recovered_deal_keeps_manager_comment_and_does_not_duplicate_explanation(monkeypatch):
    order = discounted_order()
    field = crm.CF["order_comment"]
    value = {"value": "Заметка менеджера"}
    remote = {"id": 7, "custom_fields_values": [{"field_id": field, "values": [value]}]}
    update = AsyncMock()
    monkeypatch.setattr(crm.amocrm_client, "find_lead_by_order_number", AsyncMock(return_value=remote))
    monkeypatch.setattr(crm.amocrm_client, "update_lead_order_fields", update)
    async def run():
        for _ in range(2):
            order.amocrm_lead_id = None
            assert await crm.ensure_order_has_amocrm_lead(AsyncMock(), order, user=SimpleNamespace()) == 7
            value["value"] = update.await_args.args[1][field]
    asyncio.run(run())
    update.assert_awaited_once()
    assert value["value"] == "Заметка менеджера\n" + discount_explanation(order)
