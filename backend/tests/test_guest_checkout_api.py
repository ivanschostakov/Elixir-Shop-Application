import sys
import types
import uuid
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import String, cast, create_engine, delete, select
from sqlalchemy.orm import Session

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))
if "PIL" not in sys.modules:
    pil_module = types.ModuleType("PIL")
    pil_module.Image = types.SimpleNamespace(open=None)

    class _UnidentifiedImageError(Exception):
        pass

    pil_module.UnidentifiedImageError = _UnidentifiedImageError
    sys.modules["PIL"] = pil_module

from config import POSTGRES_DB, POSTGRES_HOST, POSTGRES_PASSWORD, POSTGRES_PORT, POSTGRES_USER
from src.app.services import delivery_quotes, guest_checkout
from src.integrations.amocrm import amocrm_client
from src.database.models import IntegrationRun, Order, Product, User, Variant

SYNC_DB_URL = f"postgresql+psycopg2://{POSTGRES_USER}:{POSTGRES_PASSWORD}@{POSTGRES_HOST}:{POSTGRES_PORT}/{POSTGRES_DB}"
sync_engine = create_engine(SYNC_DB_URL, pool_pre_ping=True)


def _decimal(value) -> Decimal:
    return Decimal(str(value))


def _delete_user(user_id: int) -> None:
    with Session(sync_engine) as session:
        user = session.get(User, user_id)
        if user is None:
            return
        # Outbox targets are strings, not foreign keys; user deletion cannot cascade to them.
        orders = select(cast(Order.id, String)).where(Order.user_id == user_id)
        session.execute(delete(IntegrationRun).where(IntegrationRun.target_type == "order", IntegrationRun.target_id.in_(orders)))
        session.delete(user)
        session.commit()


def _delete_product(product_id: int) -> None:
    with Session(sync_engine) as session:
        product = session.get(Product, product_id)
        if product is None:
            return
        session.delete(product)
        session.commit()


def _create_product_variant(*, stock: int, price: Decimal) -> dict[str, int]:
    token = uuid.uuid4().hex
    with Session(sync_engine) as session:
        product = Product(
            sku=f"guest-sku-{token[:20]}",
            name=f"Guest Product {token[:12]}",
            description=None,
            usage=None,
            expiration=None,
            priority=0,
        )
        session.add(product)
        session.flush()

        variant = Variant(
            product_id=product.id,
            sku=f"guest-var-{token[:20]}",
            name=f"Guest Variant {token[:8]}",
            stock=stock,
            price=price,
        )
        session.add(variant)
        session.commit()
        session.refresh(product)
        session.refresh(variant)
        return {"product_id": product.id, "variant_id": variant.id}


def _get_user_by_email(email: str) -> User | None:
    with Session(sync_engine) as session:
        return session.execute(select(User).where(User.email == email)).scalar_one_or_none()


def _count_orders_for_user(user_id: int) -> int:
    with Session(sync_engine) as session:
        return len(list(session.execute(select(Order).where(Order.user_id == user_id)).scalars().all()))


def _build_pickup_payload() -> dict:
    return {
        "mode": "pickup",
        "provider": "CDEK",
        "country_code": "RU",
        "name": "СДЭК ПВЗ",
        "full_address": "Россия, Москва, ул. Пушкина, 10",
        "details": "Пн-Вс 10:00-20:00",
        "city": "Москва",
        "postal_code": "101000",
        "latitude": 55.751244,
        "longitude": 37.618423,
        "provider_reference": "MSK-PVZ-10",
        "delivery_calculation": {
            "delivery_sum": "199.00",
            "period_min": 2,
            "period_max": 4,
            "currency": "RUB",
        },
    }


def _new_phone() -> str:
    return f"+79{uuid.uuid4().int % 10**9:09d}"


def _build_guest_order_payload(*, variant_id: int, email: str, phone: str | None = None, quantity: int = 2) -> dict:
    return {
        "buyer_email": email,
        "items": [{"variant_id": variant_id, "quantity": quantity}],
        "delivery_address": _build_pickup_payload(),
        "recipient": {
            "name": "Иван",
            "surname": "Петров",
            "phone": _new_phone() if phone is None else phone,
            "email": email,
        },
        "payment_method": "later",
    }


@pytest.fixture()
def variant_factory():
    created_product_ids: list[int] = []

    def _factory(*, stock: int = 5, price: Decimal = Decimal("12.50")) -> dict[str, int]:
        payload = _create_product_variant(stock=stock, price=price)
        created_product_ids.append(payload["product_id"])
        return payload

    try:
        yield _factory
    finally:
        for product_id in reversed(created_product_ids):
            _delete_product(product_id)


@pytest.fixture()
def guest_email():
    email = f"guest-{uuid.uuid4().hex}@example.com"
    yield email
    # The route may commit an account even if response validation or an assertion fails.
    if user := _get_user_by_email(email):
        _delete_user(user.id)


@pytest.fixture()
def registered_user(register_verified_user):
    token = uuid.uuid4().hex[:12]
    payload = register_verified_user({
        "username": f"gexist_{token[:8]}",
        "email": f"guest_existing_{token}@example.com",
        "password": "test-password",
        "name": "Existing",
        "surname": "User",
    })
    user_id = payload["user"]["id"]

    try:
        yield {
            "user_id": user_id,
            "email": payload["user"]["email"],
            "headers": {"Authorization": f"Bearer {payload['access_token']}"},
        }
    finally:
        _delete_user(user_id)


@pytest.fixture()
def stub_amocrm(monkeypatch):
    class StubAmoCrmClient:
        STATUS_IDS = amocrm_client.STATUS_IDS
        STATUS_WORDS = amocrm_client.STATUS_WORDS
        PAID_STATUS_IDS = amocrm_client.PAID_STATUS_IDS

        async def find_lead_by_order_number(self, order_number):
            return None

        async def find_or_create_contact(self, **kwargs):
            return {"id": kwargs.get("contact_id") or (uuid.uuid4().int >> 65)}

        async def create_lead_with_contact_and_note(self, **kwargs):
            return {"id": uuid.uuid4().int >> 65}

        async def update_lead_status(self, lead_id, status_id):
            return {"id": lead_id, "status_id": status_id}

    stub_client = StubAmoCrmClient()
    monkeypatch.setattr("src.app.services.orders.get_amocrm_client", lambda: stub_client)
    monkeypatch.setattr("src.app.services.orders.creation.payloads.amocrm_client", stub_client)
    monkeypatch.setattr("src.app.services.guest_checkout.amocrm_client", stub_client)
    monkeypatch.setattr("src.app.services.orders.crm.amocrm_client", stub_client)


@pytest.fixture
def guest_handoff(monkeypatch):
    export, wake = AsyncMock(), AsyncMock()
    monkeypatch.setattr("config.MOY_SKLAD_ORDER_SYNC_ENABLED", True)
    monkeypatch.setattr("src.app.services.guest_checkout.sync_order_to_moysklad_safe", export)
    monkeypatch.setattr("src.app.services.admin.jobs.enqueue_integration_run", wake)
    return export, wake


def test_guest_basket_quote_returns_hydrated_totals_without_auth(client: TestClient, variant_factory):
    catalog = variant_factory(stock=5, price=Decimal("12.50"))

    response = client.post(
        "/api/v1/guest/basket/quote",
        json={"items": [{"variant_id": catalog["variant_id"], "quantity": 2}]},
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["user_id"] == 0
    assert payload["items"][0]["variant_id"] == catalog["variant_id"]
    assert payload["items"][0]["quantity"] == 2
    assert _decimal(payload["total_amount"]) == Decimal("25.00")
    assert _decimal(payload["grand_total"]) == Decimal("25.00")


def test_guest_cdek_pickup_quote_validates_quantities_and_prices_one_parcel(client: TestClient, variant_factory, monkeypatch):
    catalog = variant_factory(stock=5)
    city_code = AsyncMock(return_value=44)
    cdek = SimpleNamespace(get_delivery_point_city_code=city_code)
    quote = {
        "delivery_sum": 199.0,
        "period_min": 2,
        "period_max": 4,
        "weight_calc": 357,
        "currency": "RUB",
    }
    cdek_quote = AsyncMock(return_value={**quote, "tariff_code": 136})
    monkeypatch.setattr(guest_checkout, "calculate_authoritative_cdek_quote", delivery_quotes.calculate_authoritative_cdek_quote)
    monkeypatch.setattr(delivery_quotes, "get_cdek_client", lambda: cdek)
    monkeypatch.setattr(delivery_quotes, "quote_cdek_tariff", cdek_quote)

    endpoint = "/api/v1/guest/delivery/cdek/quote"
    item = {"variant_id": catalog["variant_id"], "quantity": 2}
    destination = {
        "mode": "office",
        "latitude": 55.75,
        "longitude": 37.62,
        "country_code": "RU",
        "delivery_point_code": "MSK-PVZ-10",
    }
    response = client.post(endpoint, json={**destination, "items": [item, item]})

    assert response.status_code == 200, response.text
    assert response.json() == quote
    city_code.assert_awaited_once_with("MSK-PVZ-10", country_code="RU")
    cdek_quote.assert_awaited_once()
    quote_args = cdek_quote.await_args.kwargs
    assert quote_args["destination_city_code"] == 44
    assert quote_args["package"] == {"weight": 357, "length": 25, "width": 18, "height": 7}
    assert 136 in quote_args["tariff_codes"]

    unavailable = client.post(endpoint, json={**destination, "items": [{**item, "quantity": 3}, {**item, "quantity": 3}]})
    assert unavailable.status_code == 409, unavailable.text
    cdek_quote.assert_awaited_once()

    signed_in_endpoint = client.get("/api/v1/delivery/cdek/calculate", params={**destination, "draft_id": 42})
    assert signed_in_endpoint.status_code == 401, signed_in_endpoint.text


@pytest.mark.parametrize("automatic, expected_status", [(True, "processing"), (False, "preparing")])
def test_guest_order_creates_user_order_session_with_recovery_email(
    client: TestClient,
    variant_factory,
    stub_amocrm,
    guest_email,
    guest_handoff,
    automatic,
    expected_status,
    monkeypatch,
):
    catalog = variant_factory(stock=5, price=Decimal("19.00"))
    monkeypatch.setattr(guest_checkout, "calculate_authoritative_cdek_quote", AsyncMock(return_value={
        "tariff_code": 234, "delivery_sum": 199.0, "period_min": 2, "period_max": 4, "currency": "RUB",
    }))
    body = _build_guest_order_payload(variant_id=catalog["variant_id"], email=guest_email)
    if automatic:
        body["automatic_checkout"] = True
    response = client.post("/api/v1/guest/orders", json=body)

    assert response.status_code == 202, response.text
    payload = response.json()
    assert payload["order"]["status_code"] == expected_status
    assert payload["access_token"]
    assert payload["refresh_token"]
    assert payload["session_id"] > 0
    assert payload["user"]["email"] == guest_email
    assert payload["user"]["is_verified"] is False
    assert payload["user"]["phone_number"] == body["recipient"]["phone"]
    assert payload["order"]["user_id"] == payload["user"]["id"]
    assert payload["order"]["recipient"]["email"] == guest_email
    assert payload["order"]["selected_delivery_payload"]["tariff"]["tariff_code"] == 234
    assert _decimal(payload["order"]["delivery_total"]) == Decimal("199.00")
    export, wake = guest_handoff
    if automatic:
        wake.assert_awaited_once()
        export.assert_not_awaited()
    else:
        export.assert_awaited_once()
        wake.assert_not_awaited()


def test_guest_order_existing_phone_returns_409_and_creates_no_order(
    client: TestClient,
    registered_user,
    guest_email,
    variant_factory,
    stub_amocrm,
):
    catalog = variant_factory(stock=5, price=Decimal("19.00"))
    phone = _new_phone()
    updated = client.patch("/api/v1/users/me/profile/personal-data", headers=registered_user["headers"],
                           json={"phone_number": phone})
    assert updated.is_success, updated.text
    existing_user_id = registered_user["user_id"]
    before_count = _count_orders_for_user(existing_user_id)

    response = client.post("/api/v1/guest/orders", json=_build_guest_order_payload(
        variant_id=catalog["variant_id"], email=guest_email, phone=phone))
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "phone_exists"
    assert _count_orders_for_user(existing_user_id) == before_count
    assert _get_user_by_email(guest_email) is None


def test_guest_recovers_same_orders_with_own_email_after_session_loss(client, variant_factory, stub_amocrm, guest_email, guest_handoff, monkeypatch):
    from src.app.services.auth.service import password_reset
    catalog = variant_factory(stock=5, price=Decimal("19"))
    buyer_email = guest_email
    recipient_email = f"recipient-{uuid.uuid4().hex}@example.com"
    payload = _build_guest_order_payload(variant_id=catalog["variant_id"], email=recipient_email)
    payload["buyer_email"] = buyer_email
    payload["automatic_checkout"] = True
    created = client.post("/api/v1/guest/orders", json=payload)
    assert created.status_code == 202, created.text
    customer = created.json()
    uid = customer["user"]["id"]
    mail = AsyncMock()
    monkeypatch.setattr(password_reset, "generate_email_verification_code", lambda: "345678")
    monkeypatch.setattr(password_reset, "send_user_password_reset_code_email", mail)
    assert client.post("/api/v1/auth/password-reset/request", json={"email": buyer_email}).status_code == 200
    mail.assert_awaited_once_with(to_email=buyer_email, code="345678")
    reset = client.post("/api/v1/auth/password-reset/confirm", json={"email": buyer_email,
        "code": "345678", "password": "RecoveredPassword123!"})
    assert reset.status_code == 200, reset.text
    login = client.post("/api/v1/auth/login", json={"login": buyer_email, "password": "RecoveredPassword123!"})
    assert login.status_code == 200, login.text
    from conftest import TEST_EMAIL_VERIFICATION_CODE
    login = client.post("/api/v1/auth/login/verify", json={"email": buyer_email, "code": TEST_EMAIL_VERIFICATION_CODE})
    assert login.status_code == 200, login.text
    assert login.json()["user"]["id"] == uid
    order = client.get(f"/api/v1/users/me/orders/{customer['order']['id']}",
        headers={"Authorization": f"Bearer {login.json()['access_token']}"})
    assert order.status_code == 200 and order.json()["recipient"]["email"] == recipient_email
    assert client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {customer['access_token']}"}).status_code == 401


def test_personal_data_update_changes_account_fields_and_rejects_duplicates(
    client: TestClient,
    registered_user,
    register_verified_user,
):
    token = uuid.uuid4().hex[:12]
    duplicate_payload = register_verified_user({
        "username": f"gdup_{token[:8]}",
        "email": f"guest_duplicate_{token}@example.com",
        "password": "test-password",
        "name": "Duplicate",
        "surname": "User",
    })
    duplicate_user_id = duplicate_payload["user"]["id"]
    headers = registered_user["headers"]
    phone = _new_phone()

    try:
        update_response = client.patch(
            "/api/v1/users/me/profile/personal-data",
            headers=headers,
            json={
                "email": f"guest_updated_{token}@example.com",
                "name": "Updated",
                "surname": "Customer",
                "phone_number": phone,
                "password": "new-test-password",
            },
        )
        assert update_response.status_code == 200, update_response.text
        updated = update_response.json()
        assert updated["email"] == f"guest_updated_{token}@example.com"
        assert updated["name"] == "Updated"
        assert updated["surname"] == "Customer"
        assert updated["phone_number"] == phone

        duplicate_email_response = client.patch(
            "/api/v1/users/me/profile/personal-data",
            headers=headers,
            json={"email": duplicate_payload["user"]["email"]},
        )
        assert duplicate_email_response.status_code == 409, duplicate_email_response.text
    finally:
        _delete_user(duplicate_user_id)
