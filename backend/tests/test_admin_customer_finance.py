import subprocess
import sys
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.app.modules.admin import customers
from src.app.services.admin import customer_finance
from src.app.services.admin.permissions import get_current_admin_context
from src.app.services.benefits.settlement_schemas import SettlementRead
from src.database import get_db


def test_customer_finance_module_supports_cold_import():
    subprocess.run(
        [sys.executable, "-c", "import src.app.services.admin.customer_finance"],
        cwd=Path(__file__).resolve().parents[1],
        check=True,
    )


@pytest.mark.anyio
async def test_amo_reads_finances_from_saved_contact_and_preserves_zero(monkeypatch):
    def field(field_id, value):
        return {"field_id": field_id, "values": [{"value": value}]}

    amo = SimpleNamespace(
        transport=SimpleNamespace(base_url="https://tenant.amocrm.ru"),
        get_contact=AsyncMock(return_value={"id": 42, "updated_at": 1720000000, "custom_fields_values": [
            field(755057, "-20,50"), field(755061, "12 345,67"), field(755069, 0),
            field(755947, "Реферальная"), field(755119, "MYCODE"), field(755117, "Не указан"),
            field(756131, 500),  # Amount due belongs to a deal, not this contact.
        ]}),
    )
    monkeypatch.setattr(customer_finance, "get_amocrm_client", lambda: amo)

    result = await customer_finance.get_customer_amocrm_finance(42)

    amo.get_contact.assert_awaited_once_with(42)
    assert result.status == "fresh"
    assert result.contact_url == "https://tenant.amocrm.ru/contacts/detail/42"
    assert result.balance == Decimal("-20.50")
    assert result.sales_total == Decimal("12345.67")
    assert result.bonus_points == Decimal(0)
    assert result.loyalty_program == "Реферальная"
    assert result.own_promo_code == "MYCODE"
    assert result.referrer_promo_code is None
    assert result.updated_at is not None
    assert "lead_url" not in result.model_dump()


@pytest.mark.anyio
async def test_amo_outage_is_not_reported_as_zero_and_keeps_known_link(monkeypatch):
    amo = SimpleNamespace(
        transport=SimpleNamespace(base_url="https://tenant.amocrm.ru"),
        get_contact=AsyncMock(side_effect=TimeoutError),
    )
    monkeypatch.setattr(customer_finance, "get_amocrm_client", lambda: amo)

    assert (await customer_finance.get_customer_amocrm_finance(None)).status == "unlinked"
    amo.get_contact.assert_not_awaited()
    result = await customer_finance.get_customer_amocrm_finance(42)

    assert result.status == "unavailable"
    assert result.contact_url == "https://tenant.amocrm.ru/contacts/detail/42"
    assert result.balance is None
    assert result.sales_total is None


@pytest.mark.anyio
async def test_amo_wrong_contact_does_not_expose_finances(monkeypatch):
    amo = SimpleNamespace(
        transport=SimpleNamespace(base_url="https://tenant.amocrm.ru"),
        get_contact=AsyncMock(return_value={"id": 84, "custom_fields_values": [
            {"field_id": 755061, "values": [{"value": 1990}]},
        ]}),
    )
    monkeypatch.setattr(customer_finance, "get_amocrm_client", lambda: amo)

    result = await customer_finance.get_customer_amocrm_finance(42)

    assert result.status == "unavailable"
    assert result.contact_url is None
    assert result.sales_total is None


@pytest.mark.anyio
async def test_moysklad_links_to_counterparty_and_keeps_cached_balance_marked_stale(monkeypatch):
    cid = UUID("00000000-0000-4000-8000-000000000001")
    account = SettlementRead(status="stale", balance_rubles=Decimal("-34.31"), personal_discount_percent=Decimal("9.50"))
    fetch = AsyncMock(return_value=account)
    monkeypatch.setattr(customer_finance, "get_account_settlement", fetch)

    result = await customer_finance.get_customer_moysklad_finance(cid)

    fetch.assert_awaited_once_with(cid)
    assert result.counterparty_url == f"https://online.moysklad.ru/app/#company/edit?id={cid}"
    assert result.account == account


@pytest.mark.parametrize("provider", ["moysklad", "amocrm"])
def test_finance_route_requires_customer_and_order_permissions(provider):
    app = FastAPI()
    app.include_router(customers.admin_customers_router)
    db = SimpleNamespace(get=AsyncMock())
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_admin_context] = lambda: SimpleNamespace(
        has_permission=lambda permission: permission == "customers.read",
    )

    response = TestClient(app).get(f"/customers/1/finance/{provider}")

    assert response.status_code == 403
    db.get.assert_not_awaited()
