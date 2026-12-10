from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from src.app.services.orders import composition_sync as sync
from src.integrations.amocrm.constants import CF
from src.integrations.moysklad.client.common import CUSTOMER_ORDER_ATTR_IDS
from src.integrations.moysklad.idempotency import build_customerorder_external_code


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
@pytest.mark.parametrize("ms_qty,amo_qty,outcome", [
    (1, 1, "in_sync"),
    (2, 1, "candidate_ms_to_amo"),
    (1, 2, "candidate_amo_to_ms"),
    (2, 2, "confirmed_by_ms_for_app"),
    (2, 3, "conflicting_revisions"),
])
async def test_detects_changes_in_either_system_without_using_prices(monkeypatch, ms_qty, amo_qty, outcome):
    ms_id, item_id, delivery_id = uuid4(), uuid4(), uuid4()
    order = SimpleNamespace(id=11, amocrm_lead_id=42, moysklad_customerorder_id=ms_id, checkout_snapshot={
        "crm_order_owner": "amgroup", "client_platform": "android",
        "checkout_data": {"items": [{"featureId": 9, "qty": 1}]},
    })
    ms_doc = {"id": str(ms_id), "externalCode": build_customerorder_external_code(order_id=11),
              "attributes": [{"id": CUSTOMER_ORDER_ATTR_IDS["deal_link"],
                              "value": f"{sync.config.AMOCRM_BASE_URL}/leads/detail/42"}],
              "positions": {"rows": [
                  {"assortment": {"id": str(item_id), "meta": {"type": "variant"}}, "quantity": ms_qty, "price": 9900},
                  {"assortment": {"id": str(delivery_id), "meta": {"type": "service"}, "name": "Доставка заказа"},
                   "quantity": 1, "price": 10000},
              ], "meta": {"size": 2}}}
    lead = {"id": 42, "pipeline_id": 3, "custom_fields_values": [
        {"field_id": CF["ms_order_id"], "values": [{"value": str(ms_id)}]},
    ]}
    links = {"_embedded": {"links": [
        {"to_entity_id": 1, "to_entity_type": "catalog_elements",
         "metadata": {"catalog_id": sync.PRODUCTS_CATALOG, "quantity": amo_qty}},
        {"to_entity_id": 2, "to_entity_type": "catalog_elements",
         "metadata": {"catalog_id": sync.PRODUCTS_CATALOG, "quantity": 1}},
    ]}}

    def element(amo_id, product_id):
        return {"id": amo_id, "custom_fields_values": [
            {"field_code": "EXTERNAL_ID", "values": [{"value": str(product_id)}]},
            {"field_code": "PRICE", "values": [{"value": 6000}]},
        ]}

    monkeypatch.setattr(sync, "_load_assortment_refs", AsyncMock(return_value={9: ("variant", item_id)}))
    monkeypatch.setattr(sync.asyncio, "sleep", AsyncMock())
    amo = SimpleNamespace(get_lead=AsyncMock(return_value=lead), PIPELINE_ID=3,
        transport=SimpleNamespace(get=AsyncMock(side_effect=[links, element(1, item_id), element(2, delivery_id)])))
    client_ms = SimpleNamespace(get_customer_order=AsyncMock(return_value=ms_doc))
    result = await sync.inspect_composition(object(), order, client_ms, amo)
    assert result["outcome"] == outcome
    assert result["changed_items"] == ([] if outcome == "in_sync" else [
        {"moysklad_id": str(item_id), "ms": str(ms_qty), "amo": str(amo_qty), "app": "1"},
    ])


@pytest.mark.anyio
async def test_amo_inbox_keeps_only_an_already_linked_lead_id(monkeypatch):
    monkeypatch.setattr(sync.config, "ORDER_SYNC_COMPOSITION_SHADOW_ENABLED", True)
    db = SimpleNamespace(scalars=AsyncMock(return_value=SimpleNamespace(all=lambda: [42])),
                         execute=AsyncMock(), commit=AsyncMock())
    payload = {
        "leads[update][0][id]": ["42"], "leads[update][0][last_modified]": ["12345"],
        "leads[update][0][name]": ["not stored"], "leads[update][1][id]": ["999"],
    }
    assert await sync.queue_amo_composition(db, payload) == 1
    params = db.execute.await_args.args[0].compile().params
    assert params["provider_m0"] == sync.AMO_PROVIDER
    assert params["payload_json_m0"] == {"lead_id": 42}
