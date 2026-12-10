import asyncio
from copy import deepcopy
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session

import config
from src.app.services.orders import crm, settlement_payment
from src.app.services.orders.payment_rejection import PaymentRejected
from src.database.models import Order, OrderDraft
from src.integrations.amocrm.constants import CF
from test_orders_api import _create_ready_draft, registered_user, sync_engine, variant_factory

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def case(monkeypatch):
    oid, iid = uuid4(), uuid4()
    settlement = {"version": 1, "status": "confirmed", "invoice_id": str(iid), "gross_rubles": "2484.10",
                  "cash_rubles": "2474.10", "quoted_cash_rubles": "2474.10", "balance_rubles": "10.00",
                  "displayed_spent_rubles": 10}
    order = SimpleNamespace(id=7, order_code="EP-test", amocrm_lead_id=42, moysklad_customerorder_id=oid,
                            moysklad_invoiceout_id=iid, grand_total=Decimal("2474.10"),
                            checkout_snapshot={"order_export_version": 1, "settlement_payment": settlement})
    fields = {CF["ms_order_id"]: str(oid), CF["ms_invoice_id"]: str(iid), CF["cash_due"]: "2474.10",
              CF["order_budget"]: "2484.10", CF["composition"]: "2484.10"}
    history = []

    async def read(_):
        return {"id": 42, "price": 2486.0, "custom_fields_values": [
            {"field_id": k, "values": [{"value": v}]} for k, v in fields.items()]}

    async def update(_lead, changes, *, price):
        assert "crm_calculation_attempt" in history[-1] and "crm_calculation" not in history[-1]
        fields.update(changes)
        return {"id": 42}

    async def commit():
        history.append(deepcopy(order.checkout_snapshot["settlement_payment"]))

    db = SimpleNamespace(commit=AsyncMock(side_effect=commit), refresh=AsyncMock())
    amo = SimpleNamespace(get_lead=AsyncMock(side_effect=read), update_lead_order_fields=AsyncMock(side_effect=update),
                          add_lead_note=AsyncMock(), update_lead_price=AsyncMock())
    monkeypatch.setattr(crm, "amocrm_client", amo)
    return SimpleNamespace(order=order, fields=fields, db=db, amo=amo, history=history,
                           sync=lambda: crm.sync_settlement_amount_to_crm(db, order))


async def test_publishes_once_and_recovers_exact_persisted_decimals(case):
    case.fields[CF["order_budget"]] = 2484
    del case.fields[CF["ms_invoice_id"]], case.fields[CF["cash_due"]]
    await case.sync()
    patch = case.amo.update_lead_order_fields
    assert patch.await_count == 1 and patch.await_args.kwargs["price"] == 2484
    assert CF["cash_due"] == 756131 and case.fields[CF["cash_due"]] == 2474.10
    assert case.fields[CF["order_budget"]] == 2484.10
    assert case.fields[CF["ms_invoice_id"]] == str(case.order.moysklad_invoiceout_id)
    assert "crm_calculation" in case.history[-1] and case.amo.get_lead.await_count == 2
    await case.sync()
    assert case.amo.get_lead.await_count == 3 and patch.await_count == 1
    case.amo.add_lead_note.assert_awaited_once()


async def test_quoted_widget_deal_does_not_overwrite_native_budget(case):
    case.order.checkout_snapshot["crm_order_owner"] = "amgroup"
    del case.fields[CF["cash_due"]]
    await case.sync()
    assert case.amo.update_lead_order_fields.await_args.kwargs["price"] is None
    assert case.fields[CF["cash_due"]] == 2474.10


@pytest.mark.parametrize("name,value", [
    ("cash_due", "3449.30"), ("cash_due", None), ("cash_due", "2474.101"),
    ("order_budget", 2483), ("order_budget", 2485), ("order_budget", None), ("order_budget", "2484.101"),
])
async def test_patch_ack_and_other_fields_never_substitute_for_exact_cf(case, name, value, monkeypatch):
    if value is None:
        del case.fields[CF[name]]
    else:
        case.fields[CF[name]] = value
    # An acknowledged writer that failed to persist the requested field.
    case.amo.update_lead_order_fields.side_effect = None
    monkeypatch.setattr(settlement_payment, "confirm_settlement_invoice", AsyncMock(return_value=True))
    for _ in range(2):
        with pytest.raises(HTTPException) as err:
            await settlement_payment.prepare_settlement_payment(case.db, order=case.order)
        assert err.value.detail["code"] == "settlement_pending"
    case.order.checkout_snapshot["settlement_payment"]["crm_calculation_attempt"]["verify_until"] = 0
    with pytest.raises(PaymentRejected) as err:
        await settlement_payment.prepare_settlement_payment(case.db, order=case.order)
    assert err.value.reason_code == "crm_settlement_unverified"
    case.amo.update_lead_order_fields.assert_awaited_once()
    case.amo.add_lead_note.assert_not_awaited()
    assert "crm_calculation" not in case.history[-1]


@pytest.mark.parametrize("name", ["ms_order_id", "ms_invoice_id"])
async def test_foreign_document_never_patched(case, name):
    case.fields[CF[name]] = str(uuid4())
    with pytest.raises(PaymentRejected) as err:
        await case.sync()
    assert err.value.reason_code == "crm_document_mismatch"
    case.amo.update_lead_order_fields.assert_not_awaited()
    case.amo.add_lead_note.assert_not_awaited()
    assert not case.history


async def test_external_relink_during_patch_remains_visible_and_blocks_payment(case):
    case.fields.pop(CF["cash_due"])
    foreign = str(uuid4())
    apply = case.amo.update_lead_order_fields.side_effect

    async def relinked(*args, **kwargs):
        case.fields[CF["ms_order_id"]] = foreign
        await apply(*args, **kwargs)

    case.amo.update_lead_order_fields.side_effect = relinked
    for _ in range(2):
        with pytest.raises(PaymentRejected) as err:
            await case.sync()
        assert err.value.reason_code == "crm_document_mismatch"
    assert case.fields[CF["ms_order_id"]] == foreign and "crm_calculation" not in case.history[-1]
    case.amo.update_lead_order_fields.assert_awaited_once()
    case.amo.add_lead_note.assert_not_awaited()


async def test_foreign_lead_or_conflicting_multivalue_blocks_mutation(case):
    lead = await case.amo.get_lead(42)
    for response, reason in (({**lead, "id": 99}, "crm_lead_mismatch"), (lead, "crm_ambiguous_fields")):
        if reason == "crm_ambiguous_fields":
            lead["custom_fields_values"][0]["values"].append({"value": str(uuid4())})
        case.amo.get_lead.side_effect = [response]
        with pytest.raises(PaymentRejected) as err:
            await case.sync()
        assert err.value.reason_code == reason
    case.amo.update_lead_order_fields.assert_not_awaited()
    assert not case.history


async def test_get_failure_is_retryable_and_does_not_claim_write(case):
    read = case.amo.get_lead.side_effect
    case.amo.get_lead.side_effect = httpx.ReadTimeout("unavailable")
    with pytest.raises(HTTPException) as err:
        await case.sync()
    assert err.value.detail["code"] == "settlement_pending" and not case.history
    case.amo.get_lead.side_effect = read
    await case.sync()
    case.amo.update_lead_order_fields.assert_not_awaited()
    case.amo.add_lead_note.assert_awaited_once()


async def test_lost_patch_reply_recovers_by_get_only(case):
    case.fields.pop(CF["cash_due"])
    apply = case.amo.update_lead_order_fields.side_effect

    async def lost(*args, **kwargs):
        await apply(*args, **kwargs)
        raise httpx.ReadTimeout("lost acknowledgement")

    case.amo.update_lead_order_fields.side_effect = lost
    with pytest.raises(HTTPException) as err:
        await case.sync()
    assert err.value.detail["code"] == "settlement_pending"
    case.order.checkout_snapshot["settlement_payment"] = deepcopy(case.history[-1])
    await case.sync()
    case.amo.update_lead_order_fields.assert_awaited_once()
    case.amo.add_lead_note.assert_awaited_once()


async def test_stale_read_after_ack_recovers_without_another_patch(case):
    case.fields.pop(CF["cash_due"])
    read = case.amo.get_lead.side_effect
    stale = await read(42)
    case.amo.get_lead.side_effect = [stale, stale]
    with pytest.raises(HTTPException) as err:
        await case.sync()
    assert err.value.detail["code"] == "settlement_pending"
    assert "crm_calculation" not in case.history[-1]
    case.amo.add_lead_note.assert_not_awaited()
    case.amo.get_lead.side_effect = read
    await case.sync()
    assert "crm_calculation" in case.history[-1]
    case.amo.update_lead_order_fields.assert_awaited_once()
    case.amo.add_lead_note.assert_awaited_once()


@pytest.mark.parametrize("cash", ["2474.10", "2474", "2474.16"])
async def test_widget_budget_rewrite_requires_exact_cash_on_same_documents(case, cash, monkeypatch):
    case.fields.pop(CF["cash_due"])
    await case.sync()
    case.fields[CF["order_budget"]] = 2484
    case.fields[CF["cash_due"]] = cash
    lead = await case.amo.get_lead(42)
    case.amo.get_lead.side_effect = None
    case.amo.get_lead.return_value = {**lead, "price": 2778}
    monkeypatch.setattr(settlement_payment, "confirm_settlement_invoice", AsyncMock(return_value=True))
    if cash == "2474.10":
        await settlement_payment.prepare_settlement_payment(case.db, order=case.order)
    else:
        with pytest.raises(PaymentRejected) as exc:
            await settlement_payment.prepare_settlement_payment(case.db, order=case.order)
        assert exc.value.reason_code == "crm_settlement_unverified"
    case.amo.update_lead_order_fields.assert_awaited_once()
    case.amo.add_lead_note.assert_awaited_once()


async def test_cached_success_is_not_payment_authority(case):
    await case.sync()
    case.fields[CF["cash_due"]] = 2484.10
    with pytest.raises(PaymentRejected) as err:
        await case.sync()
    assert err.value.reason_code == "crm_settlement_unverified"
    case.amo.update_lead_order_fields.assert_not_awaited()
    case.amo.add_lead_note.assert_awaited_once()


async def test_unacknowledged_note_is_not_resent(case):
    case.amo.add_lead_note.side_effect = TimeoutError("note response lost")
    await case.sync()
    await case.sync()
    case.amo.add_lead_note.assert_awaited_once()
    case.amo.update_lead_order_fields.assert_not_awaited()


async def test_changed_local_link_during_readback_is_not_certified(case):
    case.fields.pop(CF["cash_due"])
    patch = case.amo.update_lead_order_fields.side_effect

    async def changed(*args, **kwargs):
        await patch(*args, **kwargs)
        case.order.moysklad_customerorder_id = uuid4()

    case.amo.update_lead_order_fields.side_effect = changed
    with pytest.raises(PaymentRejected) as err:
        await case.sync()
    assert err.value.reason_code == "crm_settlement_changed" and "crm_calculation" not in case.history[-1]
    case.amo.add_lead_note.assert_not_awaited()


async def test_legacy_settlement_keeps_original_write_and_cache(case):
    del case.order.checkout_snapshot["settlement_payment"]["quoted_cash_rubles"]
    case.amo.update_lead_order_fields.side_effect = None
    await case.sync()
    await case.sync()
    assert case.amo.update_lead_order_fields.await_count == 2
    case.amo.get_lead.assert_not_awaited()
    case.amo.add_lead_note.assert_awaited_once()


async def test_concurrent_postgres_sessions_publish_only_once(client, registered_user, variant_factory, case):
    draft_id = _create_ready_draft(client, registered_user["headers"], variant_factory()["variant_id"])["id"]
    with Session(sync_engine) as seed:
        draft = seed.get(OrderDraft, draft_id)
        order = Order(user_id=draft.user_id, delivery_address_id=draft.delivery_address_id,
                      recipient_id=draft.recipient_id, order_code=f"CRM-{uuid4().hex[:12]}",
                      amocrm_lead_id=42, grand_total=case.order.grand_total,
                      moysklad_customerorder_id=case.order.moysklad_customerorder_id,
                      moysklad_invoiceout_id=case.order.moysklad_invoiceout_id,
                      checkout_snapshot=deepcopy(case.order.checkout_snapshot))
        seed.add(order)
        seed.commit()
        order_id = order.id

    db_engine = create_async_engine(config.ASYNC_DB_URL)
    sessions = async_sessionmaker(db_engine, expire_on_commit=False)
    gate, initial = asyncio.Event(), []
    read = case.amo.get_lead.side_effect
    case.fields.pop(CF["cash_due"])

    async def simultaneous_read(lead_id):
        result = await read(lead_id)
        if len(initial) < 2:
            initial.append(result)
            if len(initial) == 2:
                gate.set()
            await asyncio.wait_for(gate.wait(), 5)
        return result

    async def publish(_lead, fields, *, price):
        async with sessions() as observer:
            state = (await observer.get(Order, order_id)).checkout_snapshot["settlement_payment"]
            assert state["crm_calculation_attempt"] and "crm_calculation" not in state
        case.fields.update(fields)

    async def sync():
        async with sessions() as db:
            await crm.sync_settlement_amount_to_crm(db, await db.get(Order, order_id))

    case.amo.get_lead.side_effect = simultaneous_read
    case.amo.update_lead_order_fields.side_effect = publish
    try:
        outcomes = await asyncio.gather(sync(), sync(), return_exceptions=True)
        assert outcomes.count(None) == 1 and any(isinstance(error, HTTPException)
            and error.detail["code"] == "settlement_pending" for error in outcomes), outcomes
        await sync()
        case.amo.update_lead_order_fields.assert_awaited_once()
        case.amo.add_lead_note.assert_awaited_once()
    finally:
        await db_engine.dispose()
