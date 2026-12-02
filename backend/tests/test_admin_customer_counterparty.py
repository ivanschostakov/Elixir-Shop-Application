from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from src.app.modules.admin import customers
from src.app.services.admin import customer_counterparty as links
from src.app.services.admin.permissions import get_current_admin_context
from src.database import get_db
from src.integrations.moysklad.client.counterparties import CounterpartiesMixin


CID = UUID("876410ec-2e55-4c84-a608-36aa50dc4ceb")
OTHER = UUID("2b16aac0-569a-434f-9d42-afc460890004")
STAMP = datetime(2026, 12, 2, 12, tzinfo=timezone.utc)
card = {"id": str(CID), "name": "First", "email": "buyer@example.com", "phone": "79990001122"}


@pytest.fixture
def account():
    return SimpleNamespace(id=5, email="buyer@example.com", phone_number="+79990001122",
                           moysklad_counterparty_id=None, updated_at=STAMP)


@pytest.fixture
def ms(monkeypatch):
    client = SimpleNamespace(
        is_configured=lambda: True, get_page=AsyncMock(), get_counterparty=AsyncMock(return_value=card),
        _counterparty_email_matches=CounterpartiesMixin._counterparty_email_matches,
        _counterparty_phone_matches=CounterpartiesMixin._counterparty_phone_matches,
    )
    monkeypatch.setattr(links, "get_moysklad_client", lambda: client)
    return client


@pytest.mark.anyio
async def test_lookup_is_read_only_and_prefers_two_matches(ms, account):
    different = {"id": str(OTHER), "name": "Phone only", "phone": "79990001122"}
    ms.get_page.side_effect = [
        {"rows": [card, {**different, "id": "archived", "archived": True}]},
        {"rows": [card, different], "meta": {"size": 3, "nextHref": "next"}},
    ]
    db = SimpleNamespace(scalars=AsyncMock(return_value=[OTHER]))
    result = await links.search_counterparties(db, account, reference=None)

    assert result.truncated
    assert [c.id for c in result.candidates] == [CID, OTHER]
    assert result.candidates[0].matched_by == ["email", "phone"]
    assert not result.candidates[0].linked_to_another_customer
    assert result.candidates[1].linked_to_another_customer
    assert account.moysklad_counterparty_id is None
    assert ms.get_page.await_count == 2


@pytest.mark.anyio
@pytest.mark.parametrize("reference", [str(CID), f"https://online.moysklad.ru/app/#company/edit?id={CID}"])
async def test_manual_lookup_accepts_uuid_or_moysklad_card_url(ms, account, reference):
    db = SimpleNamespace(scalars=AsyncMock(return_value=[]))
    result = await links.search_counterparties(db, account, reference=reference)

    assert [c.id for c in result.candidates] == [CID]
    ms.get_counterparty.assert_awaited_once_with(CID)
    ms.get_page.assert_not_awaited()


@pytest.mark.anyio
async def test_manual_lookup_does_not_follow_foreign_links(ms, account):
    with pytest.raises(HTTPException) as error:
        await links.search_counterparties(None, account, reference=f"https://example.test/app/#company/edit?id={CID}")
    assert error.value.status_code == 422
    ms.get_counterparty.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("state", ["archived", "wrong_id", "owner", "stale", "previous_link"])
async def test_unsafe_link_keeps_profile_unchanged(ms, account, state):
    if state == "archived":
        ms.get_counterparty.return_value = {**card, "archived": True}
    elif state == "wrong_id":
        ms.get_counterparty.return_value = {**card, "id": str(OTHER)}
    elif state == "previous_link":
        account.moysklad_counterparty_id = OTHER
    old_id = account.moysklad_counterparty_id
    db = SimpleNamespace(execute=AsyncMock(), scalar=AsyncMock(side_effect=[account, 99 if state == "owner" else None]))
    payload = links.CounterpartyLinkPayload(counterparty_id=CID, reason="Checked identity",
        expected_updated_at=STAMP - timedelta(seconds=1) if state == "stale" else STAMP)
    with pytest.raises(HTTPException) as error:
        await links.stage_counterparty_link(db, account, payload)
    assert error.value.status_code == (503 if state == "wrong_id" else 409)
    assert account.moysklad_counterparty_id == old_id


@pytest.mark.parametrize("allowed", [False, True])
def test_admin_link_endpoint_checks_permissions_and_audits_one_commit(monkeypatch, account, ms, allowed):
    app = FastAPI()
    app.include_router(customers.admin_customers_router)
    db = SimpleNamespace(get=AsyncMock(return_value=account), execute=AsyncMock(), commit=AsyncMock(),
                         refresh=AsyncMock(), scalar=AsyncMock(side_effect=[account, None]))
    audit = AsyncMock()
    monkeypatch.setattr(customers, "add_admin_audit", audit)
    monkeypatch.setattr(customers, "enforce_rate_limit", AsyncMock())
    monkeypatch.setattr("src.app.services.admin.permissions.ADMIN_READ_ONLY", False)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_admin_context] = lambda: SimpleNamespace(
        user=SimpleNamespace(id=24), has_permission=lambda permission: allowed or permission != "customers.manage",
    )
    response = TestClient(app).patch("/customers/5/moysklad/counterparty", json={
        "counterparty_id": str(CID), "expected_updated_at": STAMP.isoformat(), "reason": "Checked CRM identity",
    })

    if not allowed:
        assert response.status_code == 403
        db.commit.assert_not_awaited()
        ms.get_counterparty.assert_not_awaited()
        return
    assert response.status_code == 200, response.text
    assert response.json()["counterparty_id"] == str(CID)
    assert account.moysklad_counterparty_id == CID
    assert account.phone_number == "+79990001122"
    db.commit.assert_awaited_once()
    assert audit.await_args.kwargs["after"] == {
        "moysklad_counterparty_id": str(CID), "matched_by": ["email", "phone"], "reason": "Checked CRM identity",
    }
