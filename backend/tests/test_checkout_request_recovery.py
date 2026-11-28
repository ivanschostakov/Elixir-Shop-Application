import asyncio
from unittest.mock import AsyncMock
from uuid import uuid1, uuid4

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import event
from sqlalchemy.orm import Session

from src.app.modules.users.me import orders as routes
from src.app.services.orders import automatic_checkout as auto
from src.database import engine
from src.database.models.orders.order import OrderCheckoutRequest
from test_guest_checkout_api import _count_orders_for_user, guest_email, registered_user, _build_guest_order_payload
from test_orders_api import (
    _build_pickup_payload, _create_ready_draft, second_registered_user, stub_amocrm, sync_engine, variant_factory,
)

URL = "/api/v1/users/me/orders"


@pytest.fixture
def wake(monkeypatch):
    notify = AsyncMock()
    monkeypatch.setattr(auto, "notify_worker", notify)
    return notify


def ready(client, headers, vid, source="draft"):
    body = {"checkout_request_id": str(uuid4()), "automatic_checkout": True, "payment_method": "sbp",
            "expected_total_kopecks": 22400}
    if source == "draft":
        body["draft_id"] = _create_ready_draft(client, headers, vid)["id"]
    else:
        assert client.post("/api/v1/users/me/basket/items", headers=headers, json={"variant_id": vid, "quantity": 2}).is_success
        assert client.patch("/api/v1/users/me/basket/checkout", headers=headers, json={
            "new_delivery_address": _build_pickup_payload(), "new_recipient": {
                "name": "Test", "surname": "Buyer", "phone": "+79991234567", "email": "test@example.com"}}).is_success
    return body


@pytest.mark.parametrize("source,slow", [("basket", False), ("draft", False), ("draft", True)])
def test_two_inflight_posts_consume_source_once(client, registered_user, variant_factory, stub_amocrm, wake, monkeypatch, source, slow):
    headers = registered_user["headers"]
    body = ready(client, headers, variant_factory()["variant_id"], source)
    entry = f"create_order_from_{source}_for_user"
    original_create, original_stage = getattr(routes, entry), auto.stage_checkout

    async def race():
        staged, release, contender = asyncio.Event(), asyncio.Event(), asyncio.Event()
        checked_in = asyncio.Event()
        tried = set()

        def attempted(_conn, _cursor, sql, *_):
            if staged.is_set() and "pg_try_advisory_lock" in sql:
                tried.add(id(_conn.connection.dbapi_connection))
                contender.set()

        def checkin(conn, _record):
            if id(conn) in tried:
                checked_in.set()

        async def create(db, **kwargs):
            # Loyalty registration may commit before basket/draft consumption.
            await db.commit()
            return await original_create(db, **kwargs)

        async def stage(db, *args, **kwargs):
            rid = await original_stage(db, *args, **kwargs)
            staged.set()
            await asyncio.wait_for(release.wait(), 15)
            return rid

        monkeypatch.setattr(auto, "stage_checkout", stage)
        monkeypatch.setattr(routes, entry, create)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=client.app), base_url="http://testserver") as api:
            first = asyncio.create_task(api.post(URL, headers=headers, json=body))
            await asyncio.wait_for(staged.wait(), 10)
            event.listen(engine.sync_engine, "after_cursor_execute", attempted)
            event.listen(engine.sync_engine.pool, "checkin", checkin)
            second = asyncio.create_task(api.post(URL, headers=headers, json=body))
            try:
                await asyncio.wait_for(contender.wait(), 3)
                if slow:
                    await asyncio.wait_for(checked_in.wait(), .8)
                    assert not second.done()
                    pending = await asyncio.wait_for(second, 3)
                    assert pending.status_code == 409 and pending.headers["retry-after"] == "1"
                    assert pending.json()["detail"]["code"] == "checkout_request_in_progress"
                    assert (await api.get(f"{URL}/by-request/{body['checkout_request_id']}", headers=headers)).status_code == 404
                    wake.assert_not_awaited()
            finally:
                event.remove(engine.sync_engine, "after_cursor_execute", attempted)
                event.remove(engine.sync_engine.pool, "checkin", checkin)
                release.set()
                results = await asyncio.gather(first, second)
            if slow:
                results[1] = await api.post(URL, headers=headers, json=body)
            return results

    first, second = client.portal.call(race)
    assert first.status_code == second.status_code == 202, (first.text, second.text)
    assert first.json()["id"] == second.json()["id"]
    assert _count_orders_for_user(registered_user["user_id"]) == 1
    wake.assert_awaited_once()
    for change in ({"payment_method": "later"}, {"draft_id": 999999}, {"code": "OTHER"},
                   {"expected_total_kopecks": 22401}, {"automatic_checkout": False}):
        conflict = client.post(URL, headers=headers, json={**body, **change})
        assert conflict.status_code == 409 and conflict.json()["detail"]["code"] == "checkout_request_conflict"
    wake.assert_awaited_once()


def test_lost_reply_owner_scope_and_independent_reuse(client, registered_user, second_registered_user,
                                                     variant_factory, stub_amocrm, wake, monkeypatch):
    headers, other = registered_user["headers"], second_registered_user["headers"]
    body = ready(client, headers, variant_factory()["variant_id"])
    key = body["checkout_request_id"]
    path = f"{URL}/by-request/{key}"
    with monkeypatch.context() as patch:
        # Fail while building the response, after the real checkout transaction committed.
        patch.setattr(routes, "serialize_order", AsyncMock(side_effect=ConnectionResetError("lost reply")))
        with pytest.raises(ConnectionResetError):
            client.post(URL, headers=headers, json=body)
    assert client.get(path).status_code == 401
    assert client.get(path, headers=other).status_code == 404
    assert client.get(f"{URL}/by-request/{uuid4()}", headers=headers).status_code == 404
    check = AsyncMock()
    monkeypatch.setattr("src.app.services.app_integrity.service.verify_app_integrity_request", check)
    found = client.get(path, headers=headers)
    assert check.await_args.kwargs["action"] == "orders:read"
    assert found.status_code == 200 and found.json()["status_code"] == "processing"
    assert found.json() == client.post(URL, headers=headers, json=body).json()
    assert found.json() == client.get(f"{URL}/{found.json()['id']}", headers=headers).json()
    wake.assert_awaited_once()
    other_body = ready(client, other, variant_factory()["variant_id"])
    independent = client.post(URL, headers=other, json={**other_body, "checkout_request_id": key})
    assert independent.status_code == 202, independent.text
    assert independent.json()["id"] != found.json()["id"]
    assert client.get(path, headers=other).json() == independent.json()


def test_key_rolls_back_with_checkout(client, registered_user, variant_factory, stub_amocrm, wake, monkeypatch):
    headers = registered_user["headers"]
    body = ready(client, headers, variant_factory()["variant_id"])
    with monkeypatch.context() as patch:
        patch.setattr(auto, "stage_checkout", AsyncMock(side_effect=HTTPException(503, "before commit")))
        assert client.post(URL, headers=headers, json=body).status_code == 503
    assert client.get(f"{URL}/by-request/{body['checkout_request_id']}", headers=headers).status_code == 404
    assert _count_orders_for_user(registered_user["user_id"]) == 0
    wake.assert_not_awaited()
    assert client.post(URL, headers=headers, json=body).status_code == 202
    wake.assert_awaited_once()


@pytest.mark.parametrize("keyed", [False, True])
def test_manual_checkout_replay_and_legacy(client, registered_user, variant_factory, stub_amocrm, monkeypatch, keyed):
    headers = registered_user["headers"]
    body = ready(client, headers, variant_factory()["variant_id"])
    del body["automatic_checkout"], body["expected_total_kopecks"]
    key = body["checkout_request_id"]
    if not keyed:
        del body["checkout_request_id"]
    notify = AsyncMock()
    export = AsyncMock()
    monkeypatch.setattr(routes, "record_created_when_ready", notify)
    monkeypatch.setattr("src.app.services.orders.creation.draft.sync_order_to_moysklad_safe", export)
    first = client.post(URL, json=body, headers=headers)
    assert first.status_code == 200, first.text
    found = client.get(f"{URL}/by-request/{key}", headers=headers)
    if keyed:
        assert found.json() == client.post(URL, json=body, headers=headers).json() == first.json()
    else:
        assert found.status_code == 404
    notify.assert_awaited_once()
    export.assert_awaited_once()


def test_guest_and_invalid_keys(client, registered_user, variant_factory, guest_email, stub_amocrm, wake):
    headers, key = registered_user["headers"], str(uuid4())
    for invalid in ("not-a-uuid", str(uuid1())):
        assert client.post(URL, headers=headers, json={"payment_method": "later", "checkout_request_id": invalid}).status_code == 422
        assert client.get(f"{URL}/by-request/{invalid}", headers=headers).status_code == 422
    guest = _build_guest_order_payload(variant_id=variant_factory()["variant_id"], email=guest_email)
    result = client.post("/api/v1/guest/orders", json={**guest, "checkout_request_id": key, "automatic_checkout": True})
    assert result.is_success, result.text
    assert client.get(f"{URL}/by-request/{key}", headers={"Authorization": f"Bearer {result.json()['access_token']}"}).status_code == 404
    with Session(sync_engine) as db:
        assert db.get(OrderCheckoutRequest, (result.json()["user"]["id"], key)) is None


def test_manual_unknown_crm_result_never_resubmits(client, registered_user, variant_factory, stub_amocrm, monkeypatch):
    headers = registered_user["headers"]
    body = {**ready(client, headers, variant_factory()["variant_id"]), "automatic_checkout": False}
    crm = AsyncMock(side_effect=TimeoutError("CRM may have accepted this lead"))
    monkeypatch.setattr("src.app.services.orders.ensure_order_has_amocrm_lead", crm)
    monkeypatch.setattr("config.MOY_SKLAD_ORDER_SYNC_ENABLED", True)
    with pytest.raises(TimeoutError, match="CRM"):
        client.post(URL, headers=headers, json=body)
    found = client.get(f"{URL}/by-request/{body['checkout_request_id']}", headers=headers)
    replay = client.post(URL, headers=headers, json=body)
    assert found.status_code == 200 and replay.status_code == 202
    assert found.json() == replay.json() and replay.json()["status_code"] == "preparing"
    crm.assert_awaited_once()
