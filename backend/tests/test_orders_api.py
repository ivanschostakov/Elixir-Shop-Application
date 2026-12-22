import sys
import types
import uuid
import pytest

from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlencode
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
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
from src.integrations.amocrm import amocrm_client
from src.database.models import (
    AdminAlert,
    AppReferralPurchase,
    Basket,
    BonusProgramPurchase,
    DeliveryRecipient,
    IntegrationRun,
    LoyaltyBonusCredit,
    Order,
    OrderDraft,
    Product,
    ReferralProfile,
    User,
    UserPushToken,
    Variant,
)

SYNC_DB_URL = f"postgresql+psycopg2://{POSTGRES_USER}:{POSTGRES_PASSWORD}@{POSTGRES_HOST}:{POSTGRES_PORT}/{POSTGRES_DB}"
sync_engine = create_engine(SYNC_DB_URL, pool_pre_ping=True)


@pytest.fixture
def amocrm_webhook_body(monkeypatch):
    import src.app.modules.webhooks.service as webhook_service

    monkeypatch.setattr(webhook_service, "AMOCRM_WEBHOOK_ALLOWED_ACCOUNT_IDS", ["test-account"])
    monkeypatch.setattr(webhook_service, "AMOCRM_WEBHOOK_ALLOWED_SUBDOMAINS", ["test-shop"])
    monkeypatch.setattr(webhook_service, "AMOCRM_WEBHOOK_ALLOWED_IPS", [])

    def build(status_id, *, account_id="test-account"):
        return urlencode({
            "account[id]": account_id,
            "account[subdomain]": "test-shop",
            "leads[status][0][id]": 67890,
            "leads[status][0][status_id]": status_id,
            "leads[status][0][pipeline_id]": amocrm_client.PIPELINE_ID,
            "event_id": uuid.uuid4().hex,
        })

    return build


@pytest.mark.parametrize("account_id", ["", "other-account"])
def test_amocrm_webhook_rejects_untrusted_account(client, monkeypatch, amocrm_webhook_body, account_id):
    get_lead = AsyncMock()
    monkeypatch.setattr(amocrm_client, "get_lead", get_lead)
    response = client.post(
        "/api/v1/webhooks/amocrm",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        content=amocrm_webhook_body(amocrm_client.STATUS_IDS["check_paid"], account_id=account_id),
    )
    assert response.status_code == 403, response.text
    get_lead.assert_not_awaited()


def _decimal(value) -> Decimal:
    return Decimal(str(value))


def _delete_user(user_id: int) -> None:
    with Session(sync_engine) as session:
        user = session.get(User, user_id)
        if user is None:
            return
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
            sku=f"order-sku-{token[:20]}",
            name=f"Order Product {token[:12]}",
            description=None,
            usage=None,
            expiration=None,
            priority=0,
        )
        session.add(product)
        session.flush()

        variant = Variant(
            product_id=product.id,
            sku=f"order-var-{token[:20]}",
            name=f"Order Variant {token[:8]}",
            stock=stock,
            price=price,
        )
        session.add(variant)
        session.commit()
        session.refresh(product)
        session.refresh(variant)
        return {"product_id": product.id, "variant_id": variant.id}


def _get_order(order_id: int) -> Order:
    with Session(sync_engine) as session:
        order = session.get(Order, order_id)
        assert order is not None
        return order


def _get_reward_purchase(order_id: int) -> AppReferralPurchase | None:
    with Session(sync_engine) as session:
        return session.execute(
            select(AppReferralPurchase).where(
                AppReferralPurchase.order_id == order_id
            )
        ).scalar_one_or_none()


def _get_referral_profile(user_id: int) -> ReferralProfile:
    with Session(sync_engine) as session:
        profile = session.execute(
            select(ReferralProfile).where(ReferralProfile.user_id == user_id)
        ).scalar_one()
        session.expunge(profile)
        return profile


def _set_user_promo_code(user_id: int, promo_code: str | None) -> None:
    with Session(sync_engine) as session:
        user = session.get(User, user_id)
        assert user is not None
        user.promo_code = promo_code
        session.commit()


def _update_order(order_id: int, **fields) -> None:
    with Session(sync_engine) as session:
        order = session.get(Order, order_id)
        assert order is not None
        for field, value in fields.items():
            setattr(order, field, value)
        session.commit()


def _update_variant(variant_id: int, **fields) -> None:
    with Session(sync_engine) as session:
        variant = session.get(Variant, variant_id)
        assert variant is not None
        for field, value in fields.items():
            setattr(variant, field, value)
        session.commit()


def _mark_order_completed(order_id: int) -> None:
    _update_order(
        order_id,
        status=amocrm_client.STATUS_WORDS[amocrm_client.STATUS_IDS["won"]],
        is_active=False,
        is_paid=True,
        is_canceled=False,
        is_shipped=True,
    )


def _get_order_draft_count(user_id: int) -> int:
    with Session(sync_engine) as session:
        stmt = select(OrderDraft).where(OrderDraft.user_id == user_id)
        return len(list(session.execute(stmt).scalars().all()))


def _get_push_tokens_for_user(user_id: int) -> list[str]:
    with Session(sync_engine) as session:
        stmt = select(UserPushToken.expo_push_token).where(UserPushToken.user_id == user_id).order_by(UserPushToken.id.asc())
        return list(session.execute(stmt).scalars().all())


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


def _create_ready_draft(client: TestClient, headers: dict[str, str], variant_id: int) -> dict:
    basket_response = client.post(
        "/api/v1/users/me/basket/items",
        headers=headers,
        json={"variant_id": variant_id, "quantity": 2},
    )
    assert basket_response.status_code == 200, basket_response.text

    draft_response = client.post(
        "/api/v1/users/me/order-drafts",
        headers=headers,
        json=_build_pickup_payload(),
    )
    assert draft_response.status_code == 201, draft_response.text
    draft = draft_response.json()

    recipient_response = client.patch(
        f"/api/v1/users/me/order-drafts/{draft['id']}",
        headers=headers,
        json={
            "new_recipient": {
                "name": "Иван",
                "surname": "Петров",
                "phone": "+79991234567",
                "email": "ivan.petrov@example.com",
            }
        },
    )
    assert recipient_response.status_code == 200, recipient_response.text
    return recipient_response.json()


def _create_order_for_history(
    client: TestClient,
    headers: dict[str, str],
    variant_id: int,
    *,
    payment_method: str = "later",
) -> dict:
    draft = _create_ready_draft(client, headers, variant_id)
    order_response = client.post(
        "/api/v1/users/me/orders",
        headers=headers,
        json={"draft_id": draft["id"], "payment_method": payment_method},
    )
    assert order_response.status_code == 200, order_response.text
    return order_response.json()


def _initialize_test_reward_program(
    client: TestClient,
    *,
    access_token: str,
) -> None:
    # The cumulative program is created automatically as the default.
    del client, access_token


@pytest.fixture()
def registered_user(client: TestClient, register_verified_user):
    token = uuid.uuid4().hex[:12]
    payload = register_verified_user({
        "username": f"u{token}",
        "email": f"orders_{token}@example.com",
        "password": "test-password",
        "name": "Orders",
        "surname": "Tester",
    })
    user_id = payload["user"]["id"]
    email = payload["user"]["email"]
    _initialize_test_reward_program(client, access_token=payload["access_token"])

    try:
        yield {
            "user_id": user_id,
            "email": email,
            "headers": {"Authorization": f"Bearer {payload['access_token']}"},
        }
    finally:
        _delete_user(user_id)


@pytest.fixture()
def second_registered_user(client: TestClient, register_verified_user):
    token = uuid.uuid4().hex[:12]
    payload = register_verified_user({
        "username": f"u{token}",
        "email": f"orders_second_{token}@example.com",
        "password": "test-password",
        "name": "Orders",
        "surname": "Second",
    })
    user_id = payload["user"]["id"]
    _initialize_test_reward_program(client, access_token=payload["access_token"])

    try:
        yield {
            "user_id": user_id,
            "email": payload["user"]["email"],
            "headers": {"Authorization": f"Bearer {payload['access_token']}"},
        }
    finally:
        _delete_user(user_id)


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
def stub_amocrm(monkeypatch):
    # These tests isolate CRM/gateway behavior. Real document validation has its
    # own API/contract suite and must never be replaced by live MoySklad calls.
    monkeypatch.setattr("src.app.services.orders.payments.MOY_SKLAD_ORDER_SYNC_ENABLED", False)
    monkeypatch.setattr("config.MOY_SKLAD_ORDER_SYNC_ENABLED", False)
    monkeypatch.setattr("src.integrations.moysklad.order_sync.service.MOY_SKLAD_ORDER_SYNC_ENABLED", False)
    monkeypatch.setattr("src.integrations.moysklad.order_sync.states.MOY_SKLAD_ORDER_SYNC_ENABLED", False)
    calls = {"status_updates": []}

    class StubAmoCrmClient:
        STATUS_IDS = amocrm_client.STATUS_IDS
        STATUS_WORDS = amocrm_client.STATUS_WORDS
        PAID_STATUS_IDS = amocrm_client.PAID_STATUS_IDS

        async def find_lead_by_order_number(self, order_number):
            return None

        async def find_or_create_contact(self, **kwargs):
            return {"id": 12345}

        async def create_lead_with_contact_and_note(self, **kwargs):
            return {"id": 67890}

        async def update_lead_status(self, lead_id, status_id):
            calls["status_updates"].append({"lead_id": lead_id, "status_id": status_id})
            return {"id": lead_id, "status_id": status_id}

    stub_client = StubAmoCrmClient()
    monkeypatch.setattr("src.app.services.orders.get_amocrm_client", lambda: stub_client)
    _patched_value_373 = stub_client
    for target in ('src.app.services.orders.creation.common.amocrm_client', 'src.app.services.orders.creation.payloads.amocrm_client',):
        monkeypatch.setattr(target, _patched_value_373)
    monkeypatch.setattr("src.app.services.orders.crm.amocrm_client", stub_client)
    yield calls


def test_create_final_order_automatically_enables_default_bonus_program(
    client: TestClient,
    register_verified_user,
    variant_factory,
    stub_amocrm,
):
    token = uuid.uuid4().hex[:12]
    payload = register_verified_user(
        {
            "username": f"u{token}",
            "email": f"orders_unselected_{token}@example.com",
            "password": "test-password",
            "name": "Orders",
            "surname": "Unselected",
        }
    )
    user_id = payload["user"]["id"]
    headers = {"Authorization": f"Bearer {payload['access_token']}"}
    try:
        catalog = variant_factory(stock=5, price=Decimal("12.50"))
        draft = _create_ready_draft(client, headers, catalog["variant_id"])

        response = client.post(
            "/api/v1/users/me/orders",
            headers=headers,
            json={"draft_id": draft["id"], "payment_method": "later"},
        )

        assert response.status_code == 200, response.text
        with Session(sync_engine) as session:
            profile = (
                session.query(ReferralProfile)
                .filter(ReferralProfile.user_id == user_id)
                .one()
            )
            assert profile.reward_program == "bonus"
    finally:
        _delete_user(user_id)


@pytest.mark.parametrize("has_phone", [True, False])
def test_create_final_order_uses_self_recipient_when_draft_recipient_is_missing(client: TestClient, registered_user, variant_factory, stub_amocrm, has_phone):
    catalog = variant_factory(stock=5, price=Decimal("12.50"))
    if has_phone:
        response = client.patch(
            "/api/v1/users/me/profile/personal-data",
            headers=registered_user["headers"],
            json={"phone_number": "+79990000000"},
        )
        assert response.status_code == 200, response.text

    basket_response = client.post(
        "/api/v1/users/me/basket/items",
        headers=registered_user["headers"],
        json={"variant_id": catalog["variant_id"], "quantity": 1},
    )
    assert basket_response.status_code == 200, basket_response.text

    draft_response = client.post(
        "/api/v1/users/me/order-drafts",
        headers=registered_user["headers"],
        json=_build_pickup_payload(),
    )
    assert draft_response.status_code == 201, draft_response.text
    draft = draft_response.json()

    order_response = client.post(
        "/api/v1/users/me/orders",
        headers=registered_user["headers"],
        json={"draft_id": draft["id"], "payment_method": "later"},
    )

    if not has_phone:
        assert order_response.status_code == 422, order_response.text
        with Session(sync_engine) as session:
            assert session.get(OrderDraft, draft["id"]) is not None
            assert session.query(Order).filter(Order.user_id == registered_user["user_id"]).count() == 0
        return
    assert order_response.status_code == 200, order_response.text
    payload = order_response.json()
    assert payload["recipient"]["name"] == "Orders"
    assert payload["recipient"]["surname"] == "Tester"
    assert payload["recipient"]["email"] == registered_user["email"]
    assert payload["recipient"]["phone"] == "+79990000000"


@pytest.mark.parametrize("checkout", ["basket", "draft"])
def test_checkout_replaces_legacy_self_selection_with_current_profile(
    client, registered_user, variant_factory, stub_amocrm, checkout,
):
    headers = registered_user["headers"]
    user_id = registered_user["user_id"]
    email = registered_user["email"]
    variant = variant_factory()
    response = client.post("/api/v1/users/me/basket/items", headers=headers, json={
        "variant_id": variant["variant_id"], "quantity": 1,
    })
    assert response.status_code == 200, response.text
    basket_id = response.json()["id"]
    draft_path = "/api/v1/users/me/order-drafts"
    if checkout == "draft":
        response = client.post(draft_path, headers=headers, json=_build_pickup_payload())
        assert response.status_code == 201, response.text
        checkout_id = response.json()["id"]
        path = f"{draft_path}/{checkout_id}"
        read_path = path
        order_payload = {"draft_id": checkout_id}
        checkout_model = OrderDraft
    else:
        checkout_id = basket_id
        path = "/api/v1/users/me/basket/checkout"
        read_path = "/api/v1/users/me/basket"
        order_payload = {}
        checkout_model = Basket
        response = client.patch(path, headers=headers, json={"new_delivery_address": _build_pickup_payload()})
        assert response.status_code == 200, response.text

    with Session(sync_engine) as session:
        legacy = DeliveryRecipient(user_id=user_id, name="Orders", surname="Tester", phone="", email=email)
        session.add(legacy)
        session.flush()
        legacy_id = legacy.id
        session.get(checkout_model, checkout_id).recipient_id = legacy_id
        session.commit()

    def selected():
        result = client.get(read_path, headers=headers)
        assert result.status_code == 200, result.text
        return result.json()["recipient"]

    def recipient_ids():
        result = client.get(f"{path}/options", headers=headers)
        assert result.status_code == 200, result.text
        return [recipient["id"] for recipient in result.json()["recipients"]]

    assert selected() is None
    assert recipient_ids() == []

    phone = "+79990000109"
    response = client.patch("/api/v1/users/me/profile/personal-data", headers=headers, json={"phone_number": phone})
    assert response.status_code == 200, response.text
    assert selected() is None
    assert recipient_ids() == []

    # A real alternate recipient with the same name remains distinct.
    other_data = {"name": "Orders", "surname": "Tester", "phone": "+79990000110", "email": "other@example.com"}
    response = client.patch(path, headers=headers, json={"new_recipient": other_data})
    assert response.status_code == 200, response.text
    other_id = response.json()["recipient_id"]
    assert selected()["id"] == other_id
    assert recipient_ids() == [other_id]
    retry = client.patch(path, headers=headers, json={"new_recipient": other_data})
    assert retry.status_code == 200, retry.text
    assert retry.json()["recipient_id"] == other_id
    response = client.patch(path, headers=headers, json={"recipient_id": None})
    assert response.status_code == 200, response.text
    assert response.json()["recipient"] is None
    assert recipient_ids() == [other_id]
    response = client.patch(path, headers=headers, json={"recipient_id": other_id})
    assert response.status_code == 200, response.text
    assert selected()["id"] == other_id
    response = client.patch(path, headers=headers, json={"new_recipient": {**other_data, "phone": phone, "email": email}})
    assert response.status_code == 200, response.text
    assert response.json()["recipient"] is None
    assert recipient_ids() == [other_id]

    with Session(sync_engine) as session:
        session.get(checkout_model, checkout_id).recipient_id = legacy_id
        session.commit()

    response = client.post("/api/v1/users/me/orders", headers=headers, json={**order_payload, "payment_method": "later"})
    assert response.status_code == 200, response.text
    order = response.json()
    snapshot_id = order["recipient"]["id"]
    assert snapshot_id != legacy_id
    assert order["recipient"]["phone"] == phone
    assert order["checkout_snapshot"]["contact_info"]["email"] == email
    with Session(sync_engine) as session:
        assert session.get(DeliveryRecipient, snapshot_id).is_profile_snapshot is True
        assert session.get(DeliveryRecipient, legacy_id).phone == ""

    replacement = "+79990000111"
    response = client.patch("/api/v1/users/me/profile/personal-data", headers=headers, json={"phone_number": replacement})
    assert response.status_code == 200, response.text
    options = client.get("/api/v1/users/me/basket/checkout/options", headers=headers)
    assert options.status_code == 200, options.text
    assert [row["id"] for row in options.json()["recipients"]] == [other_id]
    response = client.get(f"/api/v1/users/me/orders/{order['id']}", headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["recipient"]["phone"] == phone
    _mark_order_completed(order["id"])
    response = client.post(f"/api/v1/users/me/orders/{order['id']}/repeat", headers=headers)
    assert response.status_code == 201, response.text
    repeated = response.json()
    assert repeated["recipient_id"] is None
    response = client.post("/api/v1/users/me/orders", headers=headers, json={
        "draft_id": repeated["id"], "payment_method": "later",
    })
    assert response.status_code == 200, response.text
    assert response.json()["recipient"]["phone"] == replacement


def test_create_final_order_persists_snapshot_and_amocrm_link(client: TestClient, registered_user, variant_factory, stub_amocrm):
    catalog = variant_factory(stock=5, price=Decimal("19.00"))
    draft = _create_ready_draft(client, registered_user["headers"], catalog["variant_id"])

    order_response = client.post(
        "/api/v1/users/me/orders",
        headers=registered_user["headers"],
        json={"draft_id": draft["id"], "payment_method": "sbp"},
    )

    assert order_response.status_code == 200, order_response.text
    payload = order_response.json()
    assert payload["draft_id"] is None
    assert payload["payment_method"] == "sbp"
    assert payload["payment_status"] == "draft"
    assert payload["amocrm_lead_id"] == 67890
    assert payload["selected_delivery_service"] == "CDEK"
    assert payload["selected_delivery_payload"]["deliveryMode"] == "office"
    assert payload["checkout_snapshot"]["contact_info"]["email"] == "ivan.petrov@example.com"
    assert payload["checkout_snapshot"]["checkout_data"]["items"][0]["featureId"] == catalog["variant_id"]
    assert payload["checkout_snapshot"]["payment_method"] == "sbp"
    assert payload["checkout_snapshot"]["benefits"]["reward_mode"] == "cashback"

    stored_order = _get_order(payload["id"])
    assert stored_order.amocrm_lead_id == 67890
    assert stored_order.selected_delivery_service == "CDEK"
    assert stored_order.draft_id is None


def test_create_final_order_from_basket_checkout_without_draft(client: TestClient, registered_user, variant_factory, stub_amocrm):
    catalog = variant_factory(stock=5, price=Decimal("19.00"))

    basket_response = client.post(
        "/api/v1/users/me/basket/items",
        headers=registered_user["headers"],
        json={"variant_id": catalog["variant_id"], "quantity": 2},
    )
    assert basket_response.status_code == 200, basket_response.text

    checkout_response = client.patch(
        "/api/v1/users/me/basket/checkout",
        headers=registered_user["headers"],
        json={
            "new_delivery_address": _build_pickup_payload(),
            "new_recipient": {
                "name": "Иван",
                "surname": "Петров",
                "phone": "+79991234567",
                "email": "ivan.petrov@example.com",
            },
        },
    )
    assert checkout_response.status_code == 200, checkout_response.text
    checkout_payload = checkout_response.json()
    assert checkout_payload["delivery_address"]["full_address"] == "Россия, Москва, ул. Пушкина, 10"
    assert checkout_payload["recipient"]["email"] == "ivan.petrov@example.com"
    assert _decimal(checkout_payload["total_amount"]) == Decimal("38.00")
    assert _decimal(checkout_payload["delivery_total"]) == Decimal("199.00")
    assert _decimal(checkout_payload["grand_total"]) == Decimal("237.00")
    assert _get_order_draft_count(registered_user["user_id"]) == 0

    order_response = client.post(
        "/api/v1/users/me/orders",
        headers=registered_user["headers"],
        json={"payment_method": "later"},
    )

    assert order_response.status_code == 200, order_response.text
    payload = order_response.json()
    assert payload["draft_id"] is None
    assert payload["recipient"]["email"] == "ivan.petrov@example.com"
    assert _decimal(payload["basket_subtotal"]) == Decimal("38.00")
    assert _decimal(payload["delivery_total"]) == Decimal("199.00")
    assert _decimal(payload["grand_total"]) == Decimal("237.00")
    assert payload["checkout_snapshot"]["checkout_data"]["items"][0]["featureId"] == catalog["variant_id"]
    assert _get_order_draft_count(registered_user["user_id"]) == 0

    basket_after_order_response = client.get("/api/v1/users/me/basket", headers=registered_user["headers"])
    assert basket_after_order_response.status_code == 200, basket_after_order_response.text
    basket_after_order = basket_after_order_response.json()
    assert basket_after_order["items"] == []
    assert basket_after_order["delivery_address"] is None
    assert basket_after_order["recipient"] is None


def test_create_final_order_removes_source_draft(client: TestClient, registered_user, variant_factory, stub_amocrm):
    catalog = variant_factory(stock=5, price=Decimal("19.00"))
    draft = _create_ready_draft(client, registered_user["headers"], catalog["variant_id"])

    order_response = client.post(
        "/api/v1/users/me/orders",
        headers=registered_user["headers"],
        json={"draft_id": draft["id"], "payment_method": "sbp"},
    )

    assert order_response.status_code == 200, order_response.text

    draft_response = client.get(
        f"/api/v1/users/me/order-drafts/{draft['id']}",
        headers=registered_user["headers"],
    )

    assert draft_response.status_code == 404, draft_response.text


def test_repeat_order_creates_new_checkout_draft_with_current_prices_and_copied_details(
    client: TestClient,
    registered_user,
    variant_factory,
    stub_amocrm,
):
    ordered_catalog = variant_factory(stock=5, price=Decimal("19.00"))
    basket_catalog = variant_factory(stock=5, price=Decimal("7.00"))
    draft = _create_ready_draft(client, registered_user["headers"], ordered_catalog["variant_id"])

    comment_response = client.patch(
        f"/api/v1/users/me/order-drafts/{draft['id']}",
        headers=registered_user["headers"],
        json={"comment": "Оставить у консьержа"},
    )
    assert comment_response.status_code == 200, comment_response.text

    order_response = client.post(
        "/api/v1/users/me/orders",
        headers=registered_user["headers"],
        json={"draft_id": draft["id"], "payment_method": "later"},
    )
    assert order_response.status_code == 200, order_response.text
    order = order_response.json()
    _mark_order_completed(order["id"])

    _update_variant(ordered_catalog["variant_id"], price=Decimal("21.50"), stock=4)

    basket_response = client.post(
        "/api/v1/users/me/basket/items",
        headers=registered_user["headers"],
        json={"variant_id": basket_catalog["variant_id"], "quantity": 1},
    )
    assert basket_response.status_code == 200, basket_response.text

    repeat_response = client.post(
        f"/api/v1/users/me/orders/{order['id']}/repeat",
        headers=registered_user["headers"],
    )
    assert repeat_response.status_code == 201, repeat_response.text
    repeated_draft = repeat_response.json()

    assert repeated_draft["id"] != draft["id"]
    assert repeated_draft["draft_name"] == f"Повтор заказа №{order['order_number']}"
    assert repeated_draft["recipient"]["email"] == "ivan.petrov@example.com"
    assert repeated_draft["delivery_address"]["full_address"] == order["delivery_address"]["full_address"]
    assert repeated_draft["comment"] == "Оставить у консьержа"
    assert _decimal(repeated_draft["delivery_total"]) == Decimal("199.00")
    assert repeated_draft["delivery_period_min"] == 2
    assert repeated_draft["delivery_period_max"] == 4
    assert repeated_draft["items_count"] == 1
    assert repeated_draft["total_quantity"] == 2
    assert repeated_draft["items"][0]["variant_id"] == ordered_catalog["variant_id"]
    assert _decimal(repeated_draft["items"][0]["unit_price"]) == Decimal("21.50")
    assert _decimal(repeated_draft["items"][0]["line_total"]) == Decimal("43.00")
    assert _decimal(repeated_draft["basket_subtotal"]) == Decimal("43.00")
    assert _decimal(repeated_draft["grand_total"]) == Decimal("242.00")

    current_basket_response = client.get("/api/v1/users/me/basket", headers=registered_user["headers"])
    assert current_basket_response.status_code == 200, current_basket_response.text
    current_basket = current_basket_response.json()
    assert current_basket["items_count"] == 1
    assert current_basket["items"][0]["variant_id"] == basket_catalog["variant_id"]

    original_order_response = client.get(
        f"/api/v1/users/me/orders/{order['id']}",
        headers=registered_user["headers"],
    )
    assert original_order_response.status_code == 200, original_order_response.text
    original_order = original_order_response.json()
    assert original_order["draft_id"] is None
    assert _decimal(original_order["items"][0]["unit_price"]) == Decimal("19.00")

    second_repeat_response = client.post(
        f"/api/v1/users/me/orders/{order['id']}/repeat",
        headers=registered_user["headers"],
    )
    assert second_repeat_response.status_code == 201, second_repeat_response.text
    assert second_repeat_response.json()["id"] != repeated_draft["id"]


def test_repeat_order_rejects_cross_user_order(
    client: TestClient,
    registered_user,
    second_registered_user,
    variant_factory,
    stub_amocrm,
):
    catalog = variant_factory(stock=5, price=Decimal("19.00"))
    order = _create_order_for_history(client, registered_user["headers"], catalog["variant_id"])

    repeat_response = client.post(
        f"/api/v1/users/me/orders/{order['id']}/repeat",
        headers=second_registered_user["headers"],
    )

    assert repeat_response.status_code == 404, repeat_response.text


def test_repeat_order_rejects_unavailable_items_without_creating_draft(
    client: TestClient,
    registered_user,
    variant_factory,
    stub_amocrm,
):
    catalog = variant_factory(stock=5, price=Decimal("19.00"))
    order = _create_order_for_history(client, registered_user["headers"], catalog["variant_id"])
    _mark_order_completed(order["id"])
    draft_count_before = _get_order_draft_count(registered_user["user_id"])

    _update_variant(catalog["variant_id"], stock=1)

    repeat_response = client.post(
        f"/api/v1/users/me/orders/{order['id']}/repeat",
        headers=registered_user["headers"],
    )

    assert repeat_response.status_code == 409, repeat_response.text
    assert _get_order_draft_count(registered_user["user_id"]) == draft_count_before


def test_repeat_order_rejects_active_order_without_creating_draft(
    client: TestClient,
    registered_user,
    variant_factory,
    stub_amocrm,
):
    catalog = variant_factory(stock=5, price=Decimal("19.00"))
    order = _create_order_for_history(client, registered_user["headers"], catalog["variant_id"])
    draft_count_before = _get_order_draft_count(registered_user["user_id"])

    repeat_response = client.post(
        f"/api/v1/users/me/orders/{order['id']}/repeat",
        headers=registered_user["headers"],
    )

    assert repeat_response.status_code == 409, repeat_response.text
    assert _get_order_draft_count(registered_user["user_id"]) == draft_count_before


def test_create_payment_later_marks_order_pending(client: TestClient, registered_user, variant_factory, stub_amocrm, monkeypatch):
    catalog = variant_factory(stock=5, price=Decimal("15.00"))
    draft = _create_ready_draft(client, registered_user["headers"], catalog["variant_id"])

    order_response = client.post(
        "/api/v1/users/me/orders",
        headers=registered_user["headers"],
        json={"draft_id": draft["id"], "payment_method": "later"},
    )
    assert order_response.status_code == 200, order_response.text
    order_id = order_response.json()["id"]

    snapshot = order_response.json()["checkout_snapshot"]
    assert snapshot["ms_checkout_version"] == 2
    for response in (
        client.post("/api/v1/payments/create", headers=registered_user["headers"], json={"order_id": order_id}),
        client.get("/api/v1/payments/status", headers=registered_user["headers"], params={"order_id": order_id}),
    ):
        assert response.status_code == 409 and response.json()["detail"]["code"] == "settlement_pending"
    assert _get_order(order_id).payment_provider is None
    other = _create_order_for_history(client, registered_user["headers"], variant_factory()["variant_id"])
    _stub_sbp_export(monkeypatch, order_id)
    from src.app.services.admin.jobs import execute_integration_run
    from src.database.models import IntegrationRun
    with Session(sync_engine) as db:
        run_id = db.scalar(select(IntegrationRun.id).where(
            IntegrationRun.idempotency_key == f"app:complete-checkout:{order_id}"))
    client.portal.call(execute_integration_run, run_id)
    stored_order = _get_order(order_id)
    assert stored_order.payment_provider == "manager"
    assert stored_order.payment_status == "pending"
    response = client.post("/api/v1/payments/create", headers=registered_user["headers"], json={"order_id": order_id})
    assert response.status_code == 200 and response.json()["amount_rubles"] == float(stored_order.grand_total)

    # A different order was submitted with an as-yet-unconfirmed settlement.
    order_id = other["id"]
    ms = _stub_sbp_export(monkeypatch, order_id)
    ms.get_customer_order.return_value["invoicesOut"] = []
    snapshot = _get_order(order_id).checkout_snapshot
    snapshot["settlement_payment"] = {"version": 1, "status": "awaiting_invoice",
        **snapshot["moysklad_document_identity"], "gross_rubles": other["grand_total"], "maximum_balance_rubles": "0"}
    _update_order(order_id, checkout_snapshot=snapshot, moysklad_invoiceout_id=None)
    headers = registered_user["headers"]
    params = {"order_id": order_id, "accept_pending_amount": True}
    read = client.get(f"/api/v1/users/me/orders/{order_id}", headers=headers).json()
    assert read["ms_reservation_confirmed"] is True
    assert read["checkout_snapshot"]["settlement_payment"]["status"] == "awaiting_invoice"
    legacy_status = client.get("/api/v1/payments/status", headers=headers, params={"order_id": order_id})
    assert legacy_status.status_code == 409
    for accepted in (client.post("/api/v1/payments/create", headers=headers, json=params),
                     client.get("/api/v1/payments/status", headers=headers, params=params)):
        assert accepted.status_code == 200, accepted.text
        body = accepted.json()
        assert body["ms_reservation_confirmed"] and body["awaiting_settlement"]
        assert not body["is_paid"] and body["amount_rubles"] is body["invoice_id"] is None
    _update_order(order_id, moysklad_customerorder_id=None)
    assert not client.get(f"/api/v1/users/me/orders/{order_id}", headers=headers).json()["ms_reservation_confirmed"]
    assert client.post("/api/v1/payments/create", headers=headers, json=params).status_code == 409
    assert client.get("/api/v1/payments/status", headers=headers, params=params).status_code == 409


def _stub_sbp_export(monkeypatch, order_id):
    """These gateway tests start after a successful export; document checks still run."""
    from types import SimpleNamespace
    from test_settlement_checkout import CID, CURRENCY, IID, OID, ORG, documents, ref
    order = _get_order(order_id)
    snapshot = dict(order.checkout_snapshot)
    href = "https://example.test/entity/product/test"
    snapshot["stock_reservation"] = {**snapshot["stock_reservation"], "status": "exported", "remote_quantities": {href: 2}}
    snapshot["moysklad_document_identity"] = {"counterparty_id": str(CID), "organization_id": str(ORG)}
    remote, invoice = documents(str(order.grand_total), str(order.grand_total), 0)
    remote.update(name="07-TESTMS1", payedSum=0, invoicesOut=[ref(IID)], positions={"meta": {"size": 1}, "rows": [{"quantity": 2, "reserve": 2,
        "stock": {"quantity": 5, "reserve": 2}, "assortment": {"meta": {"href": href, "type": "product"}}}]})
    ms = SimpleNamespace(get_customer_order=AsyncMock(return_value=remote), get_invoiceout=AsyncMock(return_value=invoice),
        get_currency_identity=AsyncMock(return_value={"id": str(CURRENCY), "isoCode": "RUB", "code": "643"}))
    monkeypatch.setattr("src.integrations.moysklad.client.get_moysklad_client", lambda: ms)
    monkeypatch.setattr("src.app.services.orders.payments.MOY_SKLAD_ORDER_SYNC_ENABLED", True)
    monkeypatch.setattr("config.MOY_SKLAD_ORDER_SYNC_ENABLED", True)
    _update_order(order_id, moysklad_customerorder_id=OID, moysklad_invoiceout_id=IID, checkout_snapshot=snapshot)
    return ms


def test_create_payment_sbp_returns_qr_payload(client: TestClient, registered_user, variant_factory, stub_amocrm, monkeypatch):
    catalog = variant_factory(stock=5, price=Decimal("25.00"))
    draft = _create_ready_draft(client, registered_user["headers"], catalog["variant_id"])

    order_response = client.post(
        "/api/v1/users/me/orders",
        headers=registered_user["headers"],
        json={"draft_id": draft["id"], "payment_method": "sbp"},
    )
    assert order_response.status_code == 200, order_response.text
    order_id = order_response.json()["id"]
    _stub_sbp_export(monkeypatch, order_id)

    async def fake_create_invoice(**kwargs):
        assert kwargs["order_id"] == "07-TESTMS1"
        return {"Result": {"InvoiceId": "invoice-1"}}

    async def fake_sbp_payment(**kwargs):
        return {
            "Result": {
                "PaymentStep": "Created",
                "Form3DS": '{"SbpQrCodeUrl":"https://example.com/qr","SbpQrCodeImage":"https://example.com/qr.png"}',
            }
        }

    async def fake_get_bank_card_payment_state(**kwargs):
        return {
            "Result": {
                "PaymentStep": "Created",
                "Form3DS": '{"SbpQrCodeUrl":"https://example.com/qr","SbpQrCodeImage":"https://example.com/qr.png"}',
            }
        }

    async def fake_resolve_payment_qr_image(*args, **kwargs):
        return "https://api.example.test/media/orders/1/qr-1.png"

    monkeypatch.setattr("src.app.services.orders.intellectmoney.create_invoice", fake_create_invoice)
    monkeypatch.setattr("src.app.services.orders.intellectmoney.sbp_payment", fake_sbp_payment)
    monkeypatch.setattr("src.app.services.orders.intellectmoney.get_bank_card_payment_state", fake_get_bank_card_payment_state)
    monkeypatch.setattr("src.app.services.orders._resolve_payment_qr_image", fake_resolve_payment_qr_image)

    payment_response = client.post(
        "/api/v1/payments/create",
        headers=registered_user["headers"],
        json={"order_id": order_id},
    )

    assert payment_response.status_code == 200, payment_response.text
    payload = payment_response.json()
    assert payload["order_id"] == order_id
    assert payload["invoice_id"] == "invoice-1"
    assert payload["qr_url"] == "https://example.com/qr"
    assert payload["qr_image"] == "https://api.example.test/media/orders/1/qr-1.png"
    assert payload["payment_status"] == "pending"
    assert stub_amocrm["status_updates"][-1] == {
        "lead_id": 67890,
        "status_id": amocrm_client.STATUS_IDS["pending_payment"],
    }

    stored_order = _get_order(order_id)
    assert stored_order.payment_provider == "intellectmoney"
    assert stored_order.payment_invoice_id == "invoice-1"


def test_create_payment_reuses_active_intellectmoney_invoice(client: TestClient, registered_user, variant_factory, stub_amocrm, monkeypatch):
    catalog = variant_factory(stock=5, price=Decimal("25.00"))
    draft = _create_ready_draft(client, registered_user["headers"], catalog["variant_id"])
    order_response = client.post(
        "/api/v1/users/me/orders",
        headers=registered_user["headers"],
        json={"draft_id": draft["id"], "payment_method": "sbp"},
    )
    order_id = order_response.json()["id"]
    _stub_sbp_export(monkeypatch, order_id)
    calls = {"create_invoice": 0, "sbp_payment": 0, "status": 0}

    async def fake_create_invoice(**kwargs):
        calls["create_invoice"] += 1
        return {"Result": {"InvoiceId": "active-invoice-1"}}

    async def fake_sbp_payment(**kwargs):
        calls["sbp_payment"] += 1
        return {"Result": {"PaymentStep": "Created"}}

    async def fake_get_bank_card_payment_state(**kwargs):
        calls["status"] += 1
        return {
            "Result": {
                "PaymentStep": "Created",
                "Form3DS": '{"SbpQrCodeUrl":"https://example.com/active-qr"}',
            }
        }

    async def fake_resolve_payment_qr_image(*args, **kwargs):
        return "https://api.example.test/media/orders/1/active-qr.png"

    monkeypatch.setattr("src.app.services.orders.intellectmoney.create_invoice", fake_create_invoice)
    monkeypatch.setattr("src.app.services.orders.intellectmoney.sbp_payment", fake_sbp_payment)
    monkeypatch.setattr("src.app.services.orders.intellectmoney.get_bank_card_payment_state", fake_get_bank_card_payment_state)
    monkeypatch.setattr("src.app.services.orders._resolve_payment_qr_image", fake_resolve_payment_qr_image)

    first_response = client.post(
        "/api/v1/payments/create",
        headers=registered_user["headers"],
        json={"order_id": order_id, "payment_method": "sbp"},
    )
    retry_response = client.post(
        "/api/v1/payments/create",
        headers=registered_user["headers"],
        json={"order_id": order_id, "payment_method": "later"},
    )

    assert first_response.status_code == 200, first_response.text
    assert retry_response.status_code == 200, retry_response.text
    retry_payload = retry_response.json()
    assert retry_payload["payment_method"] == "sbp"
    assert retry_payload["payment_status"] == "pending"
    assert retry_payload["invoice_id"] == "active-invoice-1"
    assert retry_payload["qr_url"] == "https://example.com/active-qr"
    assert calls == {"create_invoice": 1, "sbp_payment": 1, "status": 2}


def test_v2_payment_replay_does_not_replace_failed_invoice(client: TestClient, registered_user, variant_factory, stub_amocrm, monkeypatch):
    catalog = variant_factory(stock=5, price=Decimal("25.00"))
    draft = _create_ready_draft(client, registered_user["headers"], catalog["variant_id"])
    order_response = client.post(
        "/api/v1/users/me/orders",
        headers=registered_user["headers"],
        json={"draft_id": draft["id"], "payment_method": "sbp"},
    )
    order_id = order_response.json()["id"]
    _stub_sbp_export(monkeypatch, order_id)
    calls = {"create_invoice": 0, "sbp_payment": 0, "status": 0}

    async def fake_create_invoice(**kwargs):
        calls["create_invoice"] += 1
        return {"Result": {"InvoiceId": f"invoice-{calls['create_invoice']}"}}

    async def fake_sbp_payment(**kwargs):
        calls["sbp_payment"] += 1
        return {"Result": {"PaymentStep": "Created"}}

    async def fake_get_bank_card_payment_state(**kwargs):
        calls["status"] += 1
        payment_step = "Error" if calls["status"] == 2 else "Created"
        return {"Result": {"PaymentStep": payment_step}}

    async def fake_resolve_payment_qr_image(*args, **kwargs):
        return None

    monkeypatch.setattr("src.app.services.orders.intellectmoney.create_invoice", fake_create_invoice)
    monkeypatch.setattr("src.app.services.orders.intellectmoney.sbp_payment", fake_sbp_payment)
    monkeypatch.setattr("src.app.services.orders.intellectmoney.get_bank_card_payment_state", fake_get_bank_card_payment_state)
    monkeypatch.setattr("src.app.services.orders._resolve_payment_qr_image", fake_resolve_payment_qr_image)

    first_response = client.post(
        "/api/v1/payments/create",
        headers=registered_user["headers"],
        json={"order_id": order_id, "payment_method": "sbp"},
    )
    retry_response = client.post(
        "/api/v1/payments/create",
        headers=registered_user["headers"],
        json={"order_id": order_id, "payment_method": "sbp"},
    )

    assert first_response.status_code == 200, first_response.text
    assert retry_response.status_code == 200, retry_response.text
    retry_payload = retry_response.json()
    assert retry_payload["manager_review"] and not retry_payload["can_retry"]
    assert retry_payload["invoice_id"] is None and retry_payload["qr_url"] is None
    stored = _get_order(order_id)
    assert stored.payment_invoice_id == "invoice-1" and stored.payment_status == "error"
    assert calls == {"create_invoice": 1, "sbp_payment": 1, "status": 2}


def test_legacy_sbp_failure_does_not_switch_methods_with_existing_invoice(client: TestClient, registered_user, variant_factory, stub_amocrm, monkeypatch):
    catalog = variant_factory(stock=5, price=Decimal("25.00"))
    draft = _create_ready_draft(client, registered_user["headers"], catalog["variant_id"])
    order_response = client.post(
        "/api/v1/users/me/orders",
        headers=registered_user["headers"],
        json={"draft_id": draft["id"], "payment_method": "sbp"},
    )
    order_id = order_response.json()["id"]
    assert order_response.status_code == 200, order_response.text
    _stub_sbp_export(monkeypatch, order_id)
    snapshot = _get_order(order_id).checkout_snapshot
    snapshot.pop("ms_checkout_version", None)
    _update_order(order_id, checkout_snapshot=snapshot)
    status_calls = 0

    async def fake_create_invoice(**kwargs):
        return {"Result": {"InvoiceId": "dead-invoice-1"}}

    async def fake_sbp_payment(**kwargs):
        return {"Result": {"PaymentStep": "Created"}}

    async def fake_get_bank_card_payment_state(**kwargs):
        nonlocal status_calls
        status_calls += 1
        return {"Result": {"PaymentStep": "Created" if status_calls == 1 else "Error"}}

    async def fake_resolve_payment_qr_image(*args, **kwargs):
        return None

    monkeypatch.setattr("src.app.services.orders.intellectmoney.create_invoice", fake_create_invoice)
    monkeypatch.setattr("src.app.services.orders.intellectmoney.sbp_payment", fake_sbp_payment)
    monkeypatch.setattr("src.app.services.orders.intellectmoney.get_bank_card_payment_state", fake_get_bank_card_payment_state)
    monkeypatch.setattr("src.app.services.orders._resolve_payment_qr_image", fake_resolve_payment_qr_image)

    first_response = client.post(
        "/api/v1/payments/create",
        headers=registered_user["headers"],
        json={"order_id": order_id, "payment_method": "sbp"},
    )
    retry_response = client.post(
        "/api/v1/payments/create",
        headers=registered_user["headers"],
        json={"order_id": order_id, "payment_method": "later"},
    )

    assert first_response.status_code == 200, first_response.text
    assert retry_response.status_code == 200, retry_response.text
    retry_payload = retry_response.json()
    assert retry_payload["manager_review"] and not retry_payload["manager_handoff_confirmed"]
    assert retry_payload["invoice_id"] is None and not retry_payload["can_retry"]

    stored_order = _get_order(order_id)
    assert stored_order.payment_method == "sbp"
    assert stored_order.payment_provider == "intellectmoney"
    assert stored_order.payment_invoice_id == "dead-invoice-1"
    assert stored_order.payment_status == "error"


@pytest.mark.parametrize("bank_result", [{"PaymentStep": "Error"}, {"PaymentStep": "Created", "PaymentStatus": "4"}])
def test_failed_sbp_does_not_expose_stale_qr(client: TestClient, registered_user, variant_factory, stub_amocrm, monkeypatch, bank_result):
    catalog = variant_factory(stock=5, price=Decimal("25.00"))
    draft = _create_ready_draft(client, registered_user["headers"], catalog["variant_id"])

    order_response = client.post(
        "/api/v1/users/me/orders",
        headers=registered_user["headers"],
        json={"draft_id": draft["id"], "payment_method": "sbp"},
    )
    assert order_response.status_code == 200, order_response.text
    order_id = order_response.json()["id"]
    _stub_sbp_export(monkeypatch, order_id)

    async def fake_create_invoice(**kwargs):
        return {"Result": {"InvoiceId": "invoice-error-1"}}

    async def fake_sbp_payment(**kwargs):
        return {"Result": {"PaymentStep": "Created",
                           "Form3DS": '{"SbpQrCodeUrl":"https://example.test/stale-qr"}'}}

    async def fake_get_bank_card_payment_state(**kwargs):
        return {
            "Result": {
                **bank_result,
                "Message": "Операция просрочена",
                "State": {"Code": 0, "Desc": "Успешно обработан"},
            }
        }

    async def fake_resolve_payment_qr_image(*args, **kwargs):
        return None

    monkeypatch.setattr("src.app.services.orders.intellectmoney.create_invoice", fake_create_invoice)
    monkeypatch.setattr("src.app.services.orders.intellectmoney.sbp_payment", fake_sbp_payment)
    monkeypatch.setattr("src.app.services.orders.intellectmoney.get_bank_card_payment_state", fake_get_bank_card_payment_state)
    monkeypatch.setattr("src.app.services.orders._resolve_payment_qr_image", fake_resolve_payment_qr_image)

    payment_response = client.post(
        "/api/v1/payments/create",
        headers=registered_user["headers"],
        json={"order_id": order_id},
    )

    assert payment_response.status_code == 200, payment_response.text
    payload = payment_response.json()
    assert payload["manager_review"] and not payload["manager_handoff_confirmed"]
    assert payload["can_retry"] is False
    assert payload["qr_url"] is None and payload["qr_image"] is None

    stored_order = _get_order(order_id)
    assert stored_order.payment_status == "error"
    assert stored_order.is_active is True
    assert stored_order.is_canceled is False
    assert stored_order.payment_invoice_id == "invoice-error-1"
    assert stored_order.checkout_snapshot["sbp_retries"]["handoff"]
    assert not stub_amocrm["status_updates"]


def test_paid_callback_during_sbp_opening_is_not_overwritten_by_pending_qr(
    client, registered_user, variant_factory, stub_amocrm, monkeypatch,
):
    headers = registered_user["headers"]
    draft = _create_ready_draft(client, headers, variant_factory()["variant_id"])
    response = client.post("/api/v1/users/me/orders", headers=headers,
                           json={"draft_id": draft["id"], "payment_method": "sbp"})
    assert response.status_code == 200, response.text
    order_id = response.json()["id"]
    _stub_sbp_export(monkeypatch, order_id)
    gateway = "src.app.services.orders.intellectmoney"
    monkeypatch.setattr(f"{gateway}.create_invoice", AsyncMock(return_value={"InvoiceId": "race-invoice-1"}))
    pending = {"Result": {"PaymentStep": "Created", "Form3DS": '{"SbpQrCodeUrl":"https://example.test/old"}'}}
    monkeypatch.setattr(f"{gateway}.sbp_payment", AsyncMock(return_value=pending))

    async def read_after_paid_callback(**kwargs):
        _update_order(order_id, payment_status="paid", is_paid=True, payment_paid_at=datetime.now(timezone.utc))
        return pending

    monkeypatch.setattr(f"{gateway}.get_bank_card_payment_state", read_after_paid_callback)
    response = client.post("/api/v1/payments/create", headers=headers, json={"order_id": order_id})
    assert response.status_code == 200, response.text
    payment = response.json()
    assert payment["is_paid"] and payment["payment_status"] == "paid"
    assert payment["qr_url"] is None and payment["qr_image"] is None
    assert _get_order(order_id).payment_status == "paid"


@pytest.mark.parametrize("referral_sync_fails", [False, True])
def test_amocrm_paid_webhook_creates_delivery_once(client: TestClient, registered_user, variant_factory, stub_amocrm, monkeypatch, amocrm_webhook_body, referral_sync_fails):
    catalog = variant_factory(stock=5, price=Decimal("17.00"))
    draft = _create_ready_draft(client, registered_user["headers"], catalog["variant_id"])

    order_response = client.post(
        "/api/v1/users/me/orders",
        headers=registered_user["headers"],
        json={"draft_id": draft["id"], "payment_method": "later"},
    )
    assert order_response.status_code == 200, order_response.text
    order_id = order_response.json()["id"]
    order_number = order_response.json()["order_number"]

    calls = {"count": 0}

    async def fake_get_lead(lead_id):
        return {
            "id": lead_id,
            "name": f"Заказ №{order_number} с Приложения",
            "status_id": amocrm_client.STATUS_IDS["check_paid"],
            "pipeline_id": amocrm_client.PIPELINE_ID,
        }

    async def fake_create_delivery_for_order(order):
        calls["count"] += 1
        return {"delivery_provider_ref": "delivery-ref-1"}

    monkeypatch.setattr("src.app.modules.webhooks.router.amocrm_client.get_lead", fake_get_lead)
    monkeypatch.setattr("src.app.services.orders.create_delivery_for_order", fake_create_delivery_for_order)
    if referral_sync_fails:
        _patched_value_1049 = AsyncMock(side_effect=RuntimeError("Simulated referral integration failure"))
        for target in ('src.app.services.referrals.paid_orders.orders.sync_paid_order_referral_to_app', 'src.app.services.referrals.paid_orders.reconciliation.sync_paid_order_referral_to_app',):
            monkeypatch.setattr(target, _patched_value_1049)

    webhook_body = amocrm_webhook_body(amocrm_client.STATUS_IDS["check_paid"])

    first_response = client.post(
        "/api/v1/webhooks/amocrm",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        content=webhook_body,
    )
    assert first_response.status_code == 200, first_response.text

    second_response = client.post(
        "/api/v1/webhooks/amocrm",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        content=webhook_body,
    )
    assert second_response.status_code == 200, second_response.text

    stored_order = _get_order(order_id)
    assert stored_order.delivery_provider_ref == "delivery-ref-1"
    assert stored_order.delivery_created_at is not None
    assert calls["count"] == 1


def test_intellectmoney_paid_webhook_persists_is_paid(client: TestClient, registered_user, variant_factory, stub_amocrm, monkeypatch):
    catalog = variant_factory(stock=5, price=Decimal("21.00"))
    draft = _create_ready_draft(client, registered_user["headers"], catalog["variant_id"])

    order_response = client.post(
        "/api/v1/users/me/orders",
        headers=registered_user["headers"],
        json={"draft_id": draft["id"], "payment_method": "sbp"},
    )
    assert order_response.status_code == 200, order_response.text
    order_id = order_response.json()["id"]
    order_number = order_response.json()["order_number"]
    payment_id = f"invoice-paid-{uuid.uuid4().hex}"
    _update_order(order_id, payment_provider="intellectmoney", payment_invoice_id=payment_id)
    monkeypatch.setattr("src.app.modules.webhooks.router.intellectmoney.shop_id", "shop-id")

    monkeypatch.setattr("src.app.modules.webhooks.router.intellectmoney.verify_webhook_hash", lambda payload: True)

    webhook_response = client.post(
        "/api/v1/webhooks/intellectmoney",
        data={
            "EshopId": "shop-id",
            "OrderId": order_number,
            "ServiceName": f"Заказ №{order_number}",
            "EshopAccount": "",
            "RecipientAmount": str(order_response.json()["grand_total"]),
            "RecipientCurrency": "RUB",
            "PaymentStatus": "5",
            "UserName": "Иван Петров",
            "UserEmail": "ivan.petrov@example.com",
            "PaymentData": "2026-04-23 12:00:00",
            "PaymentId": payment_id,
            "Hash": uuid.uuid4().hex,
        },
    )

    assert webhook_response.status_code == 200, webhook_response.text
    assert stub_amocrm["status_updates"][-1] == {
        "lead_id": 67890,
        "status_id": amocrm_client.STATUS_IDS["check_paid"],
    }

    stored_order = _get_order(order_id)
    assert stored_order.payment_provider == "intellectmoney"
    assert stored_order.payment_invoice_id == payment_id
    assert stored_order.payment_status == "paid"
    assert stored_order.payment_paid_at is not None
    assert stored_order.is_paid is True
    repeated_response = client.post(
        "/api/v1/webhooks/intellectmoney",
        content=webhook_response.request.content,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert repeated_response.status_code == 200, repeated_response.text
    assert _get_reward_purchase(order_id) is None
    with Session(sync_engine) as session:
        purchase = session.execute(
            select(BonusProgramPurchase).where(BonusProgramPurchase.order_id == order_id)
        ).scalar_one_or_none()
        assert purchase is None  # Purchase accruals are owned by MoySklad.
        credit = session.execute(
            select(LoyaltyBonusCredit).where(
                LoyaltyBonusCredit.order_id == order_id,
                LoyaltyBonusCredit.source_kind == "order_cashback",
            )
        ).scalar_one_or_none()
        assert credit is None
    profile = _get_referral_profile(registered_user["user_id"])
    assert profile.referral_discount_base_total == Decimal("0.00")
    assert profile.current_discount_percent == Decimal("0.00")


def test_intellectmoney_refund_reverses_unified_reward_purchase(
    client: TestClient,
    registered_user,
    variant_factory,
    stub_amocrm,
    monkeypatch,
):
    _set_user_promo_code(registered_user["user_id"], "TEST-REFERRER")
    catalog = variant_factory(stock=5, price=Decimal("21.00"))
    draft = _create_ready_draft(
        client,
        registered_user["headers"],
        catalog["variant_id"],
    )
    order_response = client.post(
        "/api/v1/users/me/orders",
        headers=registered_user["headers"],
        json={"draft_id": draft["id"], "payment_method": "sbp"},
    )
    assert order_response.status_code == 200, order_response.text
    order_id = order_response.json()["id"]
    order_number = order_response.json()["order_number"]
    payment_id = f"invoice-refund-{uuid.uuid4().hex}"
    _update_order(order_id, payment_provider="intellectmoney", payment_invoice_id=payment_id)
    monkeypatch.setattr("src.app.modules.webhooks.router.intellectmoney.shop_id", "shop-id")
    monkeypatch.setattr(
        "src.app.modules.webhooks.router.intellectmoney.verify_webhook_hash",
        lambda payload: True,
    )

    common_payload = {
        "EshopId": "shop-id",
        "OrderId": order_number,
        "ServiceName": f"Заказ №{order_number}",
        "EshopAccount": "",
        "RecipientAmount": str(order_response.json()["grand_total"]),
        "RecipientCurrency": "RUB",
        "UserName": "Иван Петров",
        "UserEmail": "ivan.petrov@example.com",
        "PaymentData": "2026-04-23 12:00:00",
    }
    paid_response = client.post(
        "/api/v1/webhooks/intellectmoney",
        data={
            **common_payload,
            "PaymentStatus": "5",
            "PaymentId": payment_id,
            "Hash": uuid.uuid4().hex,
        },
    )
    assert paid_response.status_code == 200, paid_response.text
    posted_purchase = _get_reward_purchase(order_id)
    assert posted_purchase is None
    posted_profile = _get_referral_profile(registered_user["user_id"])
    assert posted_profile.referral_discount_base_total == 0
    assert posted_profile.current_discount_percent == Decimal("3.00")

    refund_response = client.post(
        "/api/v1/webhooks/intellectmoney",
        data={
            **common_payload,
            "PaymentStatus": "8",
            "PaymentId": payment_id,
            "Hash": uuid.uuid4().hex,
        },
    )
    assert refund_response.status_code == 200, refund_response.text

    reversed_purchase = _get_reward_purchase(order_id)
    assert reversed_purchase is None
    assert _get_order(order_id).is_paid is False
    profile = _get_referral_profile(registered_user["user_id"])
    assert profile.referral_discount_base_total == Decimal("0.00")
    assert profile.current_discount_percent == Decimal("3.00")


@pytest.mark.parametrize(
    ("payment_status_code", "expected_payment_status", "requires_review"),
    [
        (4, "error", True),
        (6, "hold", True),
        (8, "refunded", False),
    ],
)
def test_intellectmoney_webhook_routes_non_paid_results(
    client: TestClient,
    registered_user,
    variant_factory,
    stub_amocrm,
    monkeypatch,
    payment_status_code: int,
    expected_payment_status: str,
    requires_review: bool,
):
    catalog = variant_factory(stock=5, price=Decimal("21.00"))
    draft = _create_ready_draft(client, registered_user["headers"], catalog["variant_id"])

    order_response = client.post(
        "/api/v1/users/me/orders",
        headers=registered_user["headers"],
        json={"draft_id": draft["id"], "payment_method": "sbp"},
    )
    assert order_response.status_code == 200, order_response.text
    order_id = order_response.json()["id"]
    order_number = order_response.json()["order_number"]
    payment_id = f"invoice-{payment_status_code}-{uuid.uuid4().hex}"
    _update_order(order_id, payment_provider="intellectmoney", payment_invoice_id=payment_id)
    monkeypatch.setattr("src.app.modules.webhooks.router.intellectmoney.shop_id", "shop-id")

    monkeypatch.setattr("src.app.modules.webhooks.router.intellectmoney.verify_webhook_hash", lambda payload: True)

    webhook_response = client.post(
        "/api/v1/webhooks/intellectmoney",
        data={
            "EshopId": "shop-id",
            "OrderId": order_number,
            "ServiceName": f"Заказ №{order_number}",
            "EshopAccount": "",
            "RecipientAmount": str(order_response.json()["grand_total"]),
            "RecipientCurrency": "RUB",
            "PaymentStatus": str(payment_status_code),
            "UserName": "Иван Петров",
            "UserEmail": "ivan.petrov@example.com",
            "PaymentData": "2026-04-23 12:00:00",
            "PaymentId": payment_id,
            "Hash": uuid.uuid4().hex,
        },
    )

    assert webhook_response.status_code == 200, webhook_response.text
    stored_order = _get_order(order_id)
    assert stored_order.payment_provider == "intellectmoney"
    assert stored_order.payment_invoice_id == payment_id
    assert stored_order.payment_status == expected_payment_status
    status_id = amocrm_client.STATUS_IDS["waiting_response" if requires_review else "refund_declined"]
    assert stored_order.status == amocrm_client.STATUS_WORDS[status_id]
    assert stored_order.is_active is requires_review
    assert stored_order.is_canceled is not requires_review
    if requires_review:
        assert stored_order.checkout_snapshot["sbp_retries"]["handoff"]
        assert not stub_amocrm["status_updates"]
        with Session(sync_engine) as db:
            assert db.scalar(select(AdminAlert.id).where(
                AdminAlert.fingerprint == f"sbp-retry-handoff:{order_id}",
            )) is not None
            assert db.scalar(select(IntegrationRun.status).where(
                IntegrationRun.idempotency_key == f"app:sbp-retry-handoff:{order_id}:payment_failed",
            )) == "queued"
    else:
        assert stub_amocrm["status_updates"][-1] == {"lead_id": 67890, "status_id": status_id}


def test_list_orders_supports_history_filters_and_history_fields(
    client: TestClient,
    registered_user,
    second_registered_user,
    variant_factory,
    stub_amocrm,
):
    created_order = _create_order_for_history(client, registered_user["headers"], variant_factory()["variant_id"])
    sent_order = _create_order_for_history(client, registered_user["headers"], variant_factory()["variant_id"])
    delivered_order = _create_order_for_history(client, registered_user["headers"], variant_factory()["variant_id"])
    unknown_order = _create_order_for_history(client, registered_user["headers"], variant_factory()["variant_id"])
    other_user_order = _create_order_for_history(client, second_registered_user["headers"], variant_factory()["variant_id"])

    _update_order(
        created_order["id"],
        created_at=datetime(2026, 4, 10, 9, 0, tzinfo=timezone.utc),
        status=amocrm_client.STATUS_WORDS[amocrm_client.STATUS_IDS["main"]],
        is_active=True,
        is_paid=False,
        is_canceled=False,
        is_shipped=False,
    )
    _update_order(
        sent_order["id"],
        created_at=datetime(2026, 4, 11, 9, 0, tzinfo=timezone.utc),
        status=amocrm_client.STATUS_WORDS[amocrm_client.STATUS_IDS["package_sent"]],
        is_active=True,
        is_paid=True,
        is_canceled=False,
        is_shipped=True,
    )
    _update_order(
        delivered_order["id"],
        created_at=datetime(2026, 4, 12, 9, 0, tzinfo=timezone.utc),
        status=amocrm_client.STATUS_WORDS[amocrm_client.STATUS_IDS["package_delivered"]],
        moysklad_customerorder_number="01-P58DS8",
        is_active=True,
        is_paid=True,
        is_canceled=False,
        is_shipped=True,
    )
    _update_order(
        unknown_order["id"],
        created_at=datetime(2026, 4, 13, 9, 0, tzinfo=timezone.utc),
        status="Нестандартный этап",
        is_active=False,
        is_paid=False,
        is_canceled=False,
        is_shipped=False,
    )
    _update_order(
        other_user_order["id"],
        created_at=datetime(2026, 4, 14, 9, 0, tzinfo=timezone.utc),
        status=amocrm_client.STATUS_WORDS[amocrm_client.STATUS_IDS["won"]],
        is_active=False,
        is_paid=True,
        is_canceled=False,
        is_shipped=True,
    )

    response = client.get(
        "/api/v1/users/me/orders",
        headers=registered_user["headers"],
        params={"limit": 10},
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    payload_by_id = {item["id"]: item for item in payload}

    assert set(payload_by_id) == {created_order["id"], sent_order["id"], delivered_order["id"], unknown_order["id"]}
    assert payload_by_id[created_order["id"]]["status_code"] == "created"
    assert payload_by_id[created_order["id"]]["history_bucket"] == "active"
    assert payload_by_id[created_order["id"]]["order_number"] == created_order["order_code"]
    assert payload_by_id[sent_order["id"]]["status_code"] == "sent"
    assert payload_by_id[sent_order["id"]]["history_bucket"] == "active"
    assert payload_by_id[delivered_order["id"]]["status_code"] == "delivered"
    assert payload_by_id[delivered_order["id"]]["history_bucket"] == "completed"
    assert payload_by_id[delivered_order["id"]]["order_number"] == "01-P58DS8"
    assert payload_by_id[delivered_order["id"]]["order_code"] == delivered_order["order_code"]
    assert payload_by_id[unknown_order["id"]]["status_code"] == "created"
    assert payload_by_id[unknown_order["id"]]["history_bucket"] == "active"

    active_response = client.get(
        "/api/v1/users/me/orders",
        headers=registered_user["headers"],
        params={"history_bucket": "active", "limit": 10},
    )
    assert active_response.status_code == 200, active_response.text
    assert {item["id"] for item in active_response.json()} == {created_order["id"], sent_order["id"], unknown_order["id"]}

    completed_response = client.get(
        "/api/v1/users/me/orders",
        headers=registered_user["headers"],
        params={"history_bucket": "completed", "limit": 10},
    )
    assert completed_response.status_code == 200, completed_response.text
    assert [item["id"] for item in completed_response.json()] == [delivered_order["id"]]

    sent_response = client.get(
        "/api/v1/users/me/orders",
        headers=registered_user["headers"],
        params={"history_bucket": "active", "status_code": "sent", "limit": 10},
    )
    assert sent_response.status_code == 200, sent_response.text
    assert [item["id"] for item in sent_response.json()] == [sent_order["id"]]

    created_response = client.get(
        "/api/v1/users/me/orders",
        headers=registered_user["headers"],
        params={"history_bucket": "active", "status_code": "created", "limit": 10},
    )
    assert created_response.status_code == 200, created_response.text
    assert {item["id"] for item in created_response.json()} == {created_order["id"], unknown_order["id"]}

    dated_response = client.get(
        "/api/v1/users/me/orders",
        headers=registered_user["headers"],
        params={
            "created_from": datetime(2026, 4, 11, 0, 0, tzinfo=timezone.utc).isoformat(),
            "created_to": datetime(2026, 4, 12, 23, 59, tzinfo=timezone.utc).isoformat(),
            "limit": 10,
        },
    )
    assert dated_response.status_code == 200, dated_response.text
    assert {item["id"] for item in dated_response.json()} == {sent_order["id"], delivered_order["id"]}

    paginated_response = client.get(
        "/api/v1/users/me/orders",
        headers=registered_user["headers"],
        params={"limit": 1, "offset": 1},
    )
    assert paginated_response.status_code == 200, paginated_response.text
    assert [item["id"] for item in paginated_response.json()] == [delivered_order["id"]]


def test_upsert_my_push_token_reassigns_same_device_to_latest_user(client: TestClient, registered_user, second_registered_user):
    token_payload = {
        "expo_push_token": "ExponentPushToken[test-device-1]",
        "platform": "ios",
    }

    first_response = client.post(
        "/api/v1/users/me/push-tokens",
        headers=registered_user["headers"],
        json=token_payload,
    )
    assert first_response.status_code == 200, first_response.text
    assert first_response.json()["user_id"] == registered_user["user_id"]

    second_response = client.post(
        "/api/v1/users/me/push-tokens",
        headers=second_registered_user["headers"],
        json=token_payload,
    )
    assert second_response.status_code == 200, second_response.text
    assert second_response.json()["user_id"] == second_registered_user["user_id"]

    assert _get_push_tokens_for_user(registered_user["user_id"]) == []
    assert _get_push_tokens_for_user(second_registered_user["user_id"]) == [token_payload["expo_push_token"]]


def test_amocrm_webhook_sends_push_notification_on_order_status_change(
    client: TestClient,
    registered_user,
    variant_factory,
    stub_amocrm,
    monkeypatch,
    amocrm_webhook_body,
):
    catalog = variant_factory(stock=5, price=Decimal("18.00"))
    draft = _create_ready_draft(client, registered_user["headers"], catalog["variant_id"])

    order_response = client.post(
        "/api/v1/users/me/orders",
        headers=registered_user["headers"],
        json={"draft_id": draft["id"], "payment_method": "later"},
    )
    assert order_response.status_code == 200, order_response.text
    order_id = order_response.json()["id"]
    order_number = order_response.json()["order_number"]
    _update_order(order_id, delivery_created_at=datetime.now(timezone.utc), moysklad_customerorder_number="01-P58DS8")

    token_response = client.post(
        "/api/v1/users/me/push-tokens",
        headers=registered_user["headers"],
        json={"expo_push_token": "ExponentPushToken[notify-me]", "platform": "ios"},
    )
    assert token_response.status_code == 200, token_response.text

    sent_messages: list[dict] = []

    async def fake_send_expo_push_messages(messages):
        sent_messages.extend(messages)
        return set()

    async def fake_get_lead(lead_id):
        return {
            "id": lead_id,
            "name": f"Заказ №{order_number} с Приложения",
            "status_id": amocrm_client.STATUS_IDS["package_sent"],
            "pipeline_id": amocrm_client.PIPELINE_ID,
        }

    monkeypatch.setattr("src.app.services.push_notifications._send_expo_push_messages", fake_send_expo_push_messages)
    monkeypatch.setattr("src.app.modules.webhooks.router.amocrm_client.get_lead", fake_get_lead)

    webhook_body = amocrm_webhook_body(amocrm_client.STATUS_IDS["package_sent"])
    webhook_response = client.post(
        "/api/v1/webhooks/amocrm",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        content=webhook_body,
    )

    assert webhook_response.status_code == 200, webhook_response.text
    assert len(sent_messages) == 1
    assert sent_messages[0]["to"] == "ExponentPushToken[notify-me]"
    assert sent_messages[0]["title"] == "Заказ №01-P58DS8"
    assert sent_messages[0]["data"]["order_number"] == "01-P58DS8"
    assert sent_messages[0]["data"]["order_id"] == order_id
    assert sent_messages[0]["data"]["status_code"] == "sent"
    assert sent_messages[0]["data"]["history_bucket"] == "active"


def test_amocrm_webhook_skips_push_notification_when_status_does_not_change(
    client: TestClient,
    registered_user,
    variant_factory,
    stub_amocrm,
    monkeypatch,
    amocrm_webhook_body,
):
    catalog = variant_factory(stock=5, price=Decimal("18.00"))
    draft = _create_ready_draft(client, registered_user["headers"], catalog["variant_id"])

    order_response = client.post(
        "/api/v1/users/me/orders",
        headers=registered_user["headers"],
        json={"draft_id": draft["id"], "payment_method": "later"},
    )
    assert order_response.status_code == 200, order_response.text
    order_id = order_response.json()["id"]
    order_number = order_response.json()["order_number"]

    token_response = client.post(
        "/api/v1/users/me/push-tokens",
        headers=registered_user["headers"],
        json={"expo_push_token": "ExponentPushToken[skip-me]", "platform": "ios"},
    )
    assert token_response.status_code == 200, token_response.text

    sent_messages: list[dict] = []

    async def fake_send_expo_push_messages(messages):
        sent_messages.extend(messages)
        return set()

    async def fake_get_lead(lead_id):
        return {
            "id": lead_id,
            "name": f"Заказ №{order_number} с Приложения",
            "status_id": amocrm_client.STATUS_IDS["main"],
            "pipeline_id": amocrm_client.PIPELINE_ID,
        }

    monkeypatch.setattr("src.app.services.push_notifications._send_expo_push_messages", fake_send_expo_push_messages)
    monkeypatch.setattr("src.app.modules.webhooks.router.amocrm_client.get_lead", fake_get_lead)

    webhook_body = amocrm_webhook_body(amocrm_client.STATUS_IDS["main"])
    webhook_response = client.post(
        "/api/v1/webhooks/amocrm",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        content=webhook_body,
    )

    assert webhook_response.status_code == 200, webhook_response.text
    assert sent_messages == []
