import hashlib
import logging
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import config
from src.app.modules.webhooks import router
from src.app.modules.webhooks.moysklad import PROVIDER, DirectWebhookAccessFilter
from src.database import get_db
from src.app.services.orders import moysklad_payment_events as events
from src import database
from src.database.models import WebhookDelivery


@pytest.fixture
def anyio_backend():
    return "asyncio"


def test_order_sync_audit_starts_in_a_fresh_process():
    result = subprocess.run([sys.executable, "-m", "src.workers.order_sync_audit", "--help"],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
    assert "--composition" in result.stdout


def test_direct_webhook_key_is_not_written_to_access_log():
    filter_ = DirectWebhookAccessFilter()
    args = ("127.0.0.1", "POST", "/api/v1/webhooks/moysklad/direct?key=secret", "1.1", 204)
    record = logging.LogRecord("uvicorn.access", logging.INFO, "", 1, '%s - "%s %s HTTP/%s" %d', args, None)
    assert not filter_.filter(record)
    record.args = ("127.0.0.1", "GET", "/health", "1.1", 200)
    assert filter_.filter(record)


@pytest.mark.anyio
async def test_direct_webhook_uses_its_own_key_and_never_queues_unsupported_events(monkeypatch):
    key = "a" * 64
    account, payment, other = uuid4(), uuid4(), uuid4()
    monkeypatch.setattr(config, "ORDER_SYNC_MS_ACCOUNT_ID", str(account))
    monkeypatch.setattr(config, "ORDER_SYNC_MS_DIRECT_KEY_SHA256", hashlib.sha256(key.encode()).hexdigest())
    monkeypatch.setattr(config, "ORDER_SYNC_MS_WEBHOOK_SECRET", "")
    limit = AsyncMock()
    monkeypatch.setattr(router, "enforce_rate_limit", limit)
    db = SimpleNamespace(execute=AsyncMock(), commit=AsyncMock())
    app = FastAPI()
    app.include_router(router.webhooks_router)
    app.dependency_overrides[get_db] = lambda: db
    body = {"events": [{"accountId": str(account), "action": "CREATE", "meta": {
        "type": kind, "href": f"https://api.moysklad.ru/api/remap/1.2/entity/{kind}/{uid}"}}
        for kind, uid in (("paymentin", payment), ("demand", other))]}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        url = "/webhooks/moysklad/direct?requestId=direct-test"
        assert (await client.post(url, json=body)).status_code == 404
        assert (await client.post(f"{url}&key={'b' * 64}", json=body)).status_code == 404
        assert (await client.post(f"{url}&key={key}&key={key}", json=body)).status_code == 404
        limit.assert_not_awaited()
        assert (await client.post(f"{url}&key={key}", json={**body, "accountId": str(uuid4())})).status_code == 403
        assert (await client.post(f"{url}&key={key}", json=body)).status_code == 204

    statement = db.execute.await_args.args[0].compile()
    assert statement.params["payload_json_m0"]["event"]["id"] == str(payment)
    assert "payload_json_m1" not in statement.params
    assert not any(key in str(value) for value in statement.params.values())
    db.commit.assert_awaited_once()


@pytest.mark.anyio
async def test_moysklad_inbox_stores_only_normalized_references(monkeypatch):
    account, pid = uuid4(), uuid4()
    secret = "test-secret-" * 4
    monkeypatch.setattr(config, "ORDER_SYNC_MS_ACCOUNT_ID", str(account))
    monkeypatch.setattr(config, "ORDER_SYNC_MS_WEBHOOK_SECRET", secret)
    monkeypatch.setattr(router, "enforce_rate_limit", AsyncMock())
    db = SimpleNamespace(execute=AsyncMock(), commit=AsyncMock())
    app = FastAPI()
    app.include_router(router.webhooks_router)
    app.dependency_overrides[get_db] = lambda: db
    payment = {"accountId": str(account), "action": "CREATE",
               "meta": {"type": "paymentin", "href": f"https://api.moysklad.ru/api/remap/1.2/entity/paymentin/{pid}"},
               "ignoredRawData": "not stored"}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        url = "/webhooks/moysklad?requestId=one-request"
        for event, token, expected in (
            (payment, "bad-secret", 403),
            ({**payment, "accountId": str(uuid4())}, secret, 403),
            ({**payment, "meta": {"type": "paymentin", "href": "https://example.test/evil"}}, secret, 400),
        ):
            assert (await client.post(url, headers={"x-order-sync-secret": token}, json={"events": [event]})).status_code == expected
        db.execute.assert_not_awaited()
        for _ in range(2):
            response = await client.post(url, headers={"x-order-sync-secret": secret}, json={"events": [payment, payment]})
            assert response.status_code == 204

    first, second = [call.args[0].compile() for call in db.execute.await_args_list]
    assert first.params == second.params
    assert "ON CONFLICT DO NOTHING" in str(first)
    assert first.params["provider_m0"] == PROVIDER
    assert first.params["payload_json_m0"] == {
        "account_id": str(account), "event": {"type": "paymentin", "id": str(pid), "action": "CREATE"},
    }


@pytest.mark.anyio
async def test_order_inbox_queues_only_linked_app_orders(monkeypatch):
    account, known, unrelated = uuid4(), uuid4(), uuid4()
    secret = "test-secret-" * 4
    monkeypatch.setattr(config, "ORDER_SYNC_MS_ACCOUNT_ID", str(account))
    monkeypatch.setattr(config, "ORDER_SYNC_MS_WEBHOOK_SECRET", secret)
    monkeypatch.setattr(router, "enforce_rate_limit", AsyncMock())
    db = SimpleNamespace(scalars=AsyncMock(return_value=SimpleNamespace(all=lambda: [known])),
                         execute=AsyncMock(), commit=AsyncMock())
    app = FastAPI()
    app.include_router(router.webhooks_router)
    app.dependency_overrides[get_db] = lambda: db
    records = [{"accountId": str(account), "action": "UPDATE", "meta": {"type": "customerorder",
        "href": f"https://api.moysklad.ru/api/remap/1.2/entity/customerorder/{identifier}"}}
        for identifier in (known, unrelated)]

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        url = "/webhooks/moysklad?requestId=order-batch"
        assert (await client.post(url, headers={"x-order-sync-secret": secret}, json={"events": records})).status_code == 204

    db.scalars.assert_awaited_once()
    statement = db.execute.await_args.args[0].compile()
    assert statement.params["payload_json_m0"]["event"]["id"] == str(known)
    assert "payload_json_m1" not in statement.params


@pytest.mark.anyio
@pytest.mark.parametrize("link", ["customerorder", "invoiceout", "unposted", "split"])
async def test_manager_signal_is_a_posted_payment_not_a_crm_stage(link):
    order_id, invoice_id, payment_id = uuid4(), uuid4(), uuid4()

    def ref(kind, uid):
        return {"meta": {"type": kind, "href": f"https://api.moysklad.ru/api/remap/1.2/entity/{kind}/{uid}"}}

    payment = {"id": str(payment_id), "applicable": link != "unposted", "state": {"name": "Оплата"},
               "operations": [ref("customerorder", order_id) if link == "customerorder" else ref("invoiceout", invoice_id)]}
    if link == "split":
        payment["operations"].append(ref("invoiceout", uuid4()))
    client = SimpleNamespace(get_paymentin=AsyncMock(return_value=payment), get_invoiceout=AsyncMock(
        return_value={"id": str(invoice_id), "applicable": True, "customerOrder": ref("customerorder", order_id)}))

    found, reason = await events.payment_order_id(client, payment_id)
    if link in {"customerorder", "invoiceout"}:
        assert (found, reason) == (order_id, None)
    else:
        assert found is None and reason in {"missing_or_unposted_payment", "ambiguous_payment_allocation"}
    if link != "invoiceout":
        client.get_invoiceout.assert_not_awaited()


@pytest.mark.anyio
async def test_payment_inbox_never_writes_outside_the_canary(monkeypatch):
    payment, order_ms = uuid4(), uuid4()
    order = SimpleNamespace(id=4, order_code="EP-ABCD2345", checkout_snapshot={
        "crm_order_owner": "amgroup", "client_platform": "ios",
    })
    discovery = AsyncMock(return_value=(order_ms, None))
    preview = AsyncMock(return_value={"outcome": "verified_documents"})
    apply = AsyncMock(return_value={"paid": True})
    monkeypatch.setattr(events, "payment_order_id", discovery)
    monkeypatch.setattr(events.payments, "inspect_manager_payment", preview)
    monkeypatch.setattr(events.payments, "reconcile", apply)
    monkeypatch.setattr(events.payments, "uses_incoming_signal", lambda _: False)
    db = SimpleNamespace(scalars=AsyncMock(return_value=SimpleNamespace(all=lambda: [order])))

    assert (await events.process_incoming_payment(db, object(), payment, apply=True))["outcome"] == "verified_documents"
    apply.assert_not_awaited()
    assert preview.await_args.kwargs["expected_payment_id"] == payment

    monkeypatch.setattr(events.payments, "uses_incoming_signal", lambda _: True)
    assert (await events.process_incoming_payment(db, object(), payment, apply=True))["paid"]
    apply.assert_awaited_once_with(db, order.id, expected_payment_id=payment)


@pytest.mark.anyio
async def test_payment_and_composition_workers_lease_distinct_events(monkeypatch):
    url = database.engine.url
    if url.host != "127.0.0.1" or url.database != "test":
        pytest.skip("requires the isolated local test database")
    schema = f"sync_test_{uuid4().hex}"
    admin = create_async_engine(url)
    engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with admin.begin() as conn:
            await conn.execute(text(f"CREATE SCHEMA {schema}"))
        async with engine.begin() as conn:
            await conn.run_sync(WebhookDelivery.__table__.create)
        async with sessions.begin() as db:
            for index, kind in enumerate(("paymentin", "customerorder"), start=1):
                db.add(WebhookDelivery(id=index, provider=PROVIDER, status="received",
                    delivery_id=f"event-{kind}", payload_hash="hash", payload_json={"event": {"type": kind}}))
        monkeypatch.setattr(events, "SessionLocal", sessions)
        column = WebhookDelivery.payload_json["event"]["type"].astext
        payment = await events._claim(WebhookDelivery.provider == PROVIDER, column == "paymentin")
        composition = await events._claim(WebhookDelivery.provider == PROVIDER, column == "customerorder")
        assert payment[0] == 1 and composition[0] == 2
        assert await events._claim(WebhookDelivery.provider == PROVIDER) is None
        await events._complete(*payment, result={"outcome": "verified_documents"})
        async with sessions() as db:
            assert (await db.get(WebhookDelivery, 1)).payload_json["result"] == {"outcome": "verified_documents"}
            assert (await db.get(WebhookDelivery, 2)).status == "processing"
    finally:
        await engine.dispose()
        async with admin.begin() as conn:
            await conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
        await admin.dispose()
