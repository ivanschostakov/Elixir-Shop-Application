import asyncio
import sys
import types
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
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
from src.app.modules.users.me import benefits as benefits_module
from src.app.modules.users.me.schemas.benefits import BenefitCheckPayload
from src.database.models import ReferralProfile, User

SYNC_DB_URL = f"postgresql+psycopg2://{POSTGRES_USER}:{POSTGRES_PASSWORD}@{POSTGRES_HOST}:{POSTGRES_PORT}/{POSTGRES_DB}"
sync_engine = create_engine(SYNC_DB_URL, pool_pre_ping=True)


def _decimal(value) -> Decimal:
    return Decimal(str(value))


def test_review_promotions_stub_returns_an_empty_list_without_reading_rewards():
    app = FastAPI()
    app.include_router(benefits_module.my_benefits_router)
    app.dependency_overrides[benefits_module.get_current_user] = lambda: SimpleNamespace(id=27)
    app.dependency_overrides[benefits_module.get_db] = lambda: pytest.fail("stub must not query the database")
    response = TestClient(app).get("/benefits/review-promotions")
    assert response.status_code == 200
    assert response.json() == []


@pytest.mark.parametrize("amount,has_credit", [("375.25", True), ("0", False)])
def test_app_rewards_show_only_the_authenticated_wallet(monkeypatch, amount, has_credit):
    app = FastAPI()
    app.include_router(benefits_module.my_benefits_router)
    app.dependency_overrides[benefits_module.get_current_user] = lambda: SimpleNamespace(id=27)
    db = object()
    app.dependency_overrides[benefits_module.get_db] = lambda: db
    expiry = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)

    async def wallet(session, user_id):
        assert session is db and user_id == 27
        return SimpleNamespace(expires_at=expiry) if has_credit else None, Decimal(amount)

    monkeypatch.setattr(benefits_module.app_welcome, "wallet", wallet)
    monkeypatch.setattr(benefits_module, "LOYALTY_TEXT_REVIEW_BONUS_POINTS", 75)
    monkeypatch.setattr(benefits_module, "LOYALTY_PHOTO_REVIEW_BONUS_POINTS", 150)
    response = TestClient(app).get("/benefits/rewards")
    assert response.status_code == 200
    assert response.json() == {
        "welcome_balance_rubles": amount,
        "welcome_expires_at": "2026-12-01T12:00:00Z" if has_credit else None,
        "text_review_points": 75,
        "photo_review_points": 150,
    }


def _delete_user(user_id: int) -> None:
    with Session(sync_engine) as session:
        user = session.get(User, user_id)
        if user is None:
            return
        session.delete(user)
        session.commit()


def _set_user_promo_code(user_id: int, code: str | None) -> None:
    with Session(sync_engine) as session:
        user = session.get(User, user_id)
        if user is None:
            return
        user.promo_code = code
        session.commit()


def _set_partner_program(
    user_id: int,
    purchase_total: str = "30000.00",
    *,
    promo_code: str | None = "REFERRER",
) -> None:
    with Session(sync_engine) as session:
        user = session.get(User, user_id)
        assert user is not None
        user.promo_code = promo_code
        profile = (
            session.query(ReferralProfile)
            .filter(ReferralProfile.user_id == user_id)
            .one_or_none()
        )
        if profile is None:
            profile = ReferralProfile(user_id=user_id)
            session.add(profile)
        profile.reward_program = "partner"
        profile.reward_program_selection_source = "user"
        profile.referral_discount_base_total = Decimal(purchase_total)
        profile.current_discount_percent = Decimal("3.00")
        session.commit()


def _set_bonus_program_with_promo(
    user_id: int,
    *,
    purchase_total: str = "0.00",
    promo_code: str = "REFERRER",
) -> None:
    with Session(sync_engine) as session:
        user = session.get(User, user_id)
        assert user is not None
        user.promo_code = promo_code
        profile = (
            session.query(ReferralProfile)
            .filter(ReferralProfile.user_id == user_id)
            .one_or_none()
        )
        if profile is None:
            profile = ReferralProfile(user_id=user_id)
            session.add(profile)
        profile.reward_program = "bonus"
        profile.reward_program_selection_source = "system_default"
        profile.referral_discount_base_total = Decimal(purchase_total)
        profile.current_discount_percent = Decimal("3.00")
        session.commit()


@pytest.fixture()
def registered_user(register_verified_user):
    token = uuid.uuid4().hex[:12]
    payload = register_verified_user({
        "username": f"u{token}",
        "email": f"benefits_{token}@example.com",
        "password": "test-password",
        "name": "Benefit",
        "surname": "Tester",
    })
    user_id = payload["user"]["id"]

    try:
        yield {"user_id": user_id, "headers": {"Authorization": f"Bearer {payload['access_token']}"}}
    finally:
        _delete_user(user_id)


@pytest.fixture(autouse=True)
def disable_bitrix_promo_for_local_benefit_tests(monkeypatch):
    monkeypatch.setattr(
        "src.app.services.benefits.service.bitrix_promo_configured",
        lambda: False,
    )
    monkeypatch.setattr(
        "src.app.services.referrals.bitrix_sync.bitrix_promo_configured",
        lambda: False,
    )


def test_benefit_check_returns_referral_personal_discount(client: TestClient, registered_user):
    _set_partner_program(registered_user["user_id"])

    response = client.post(
        "/api/v1/users/me/benefits/check",
        headers=registered_user["headers"],
        json={"subtotal": "200.00", "currency": "RUB", "reward_mode": "promo"},
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["subtotal_source"] == "request"
    assert _decimal(payload["basket_subtotal"]) == Decimal("200.00")
    assert payload["reward_program"] == "partner"
    assert payload["program_selection_required"] is False
    assert payload["reward_mode"] == "promo"
    assert payload["entered_code"] is None
    assert payload["unresolved_code_reason"] is None
    assert payload["entered_code_matches"] == []
    assert payload["personal_discount"]["source_kind"] == "app_referral"
    assert _decimal(payload["personal_discount"]["estimated_discount_amount"]) == Decimal("6.00")
    assert payload["best_discount"]["source_kind"] == "app_referral"
    assert _decimal(payload["best_discount"]["estimated_discount_amount"]) == Decimal("6.00")
    assert len(payload["available_discount_options"]) == 1
    assert payload["available_discount_options"][0]["source_kind"] == "app_referral"
    assert _decimal(payload["available_discount_options"][0]["discount_percent"]) == Decimal("3.00")
    assert [option["source_kind"] for option in payload["stacked_discount_options"]] == ["app_referral"]


def test_entering_promo_replaces_cashback_with_growing_discount(
    client: TestClient,
    registered_user,
):
    _set_bonus_program_with_promo(
        registered_user["user_id"],
        purchase_total="75000.00",
    )

    response = client.post(
        "/api/v1/users/me/benefits/check",
        headers=registered_user["headers"],
        json={"subtotal": "200.00", "currency": "RUB"},
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["reward_program"] == "partner"
    assert payload["reward_mode"] == "promo"
    assert _decimal(payload["personal_discount"]["discount_percent"]) == Decimal("7.00")
    assert _decimal(payload["stacked_discount_amount"]) == Decimal("14.00")
    assert _decimal(payload["total_after_discounts"]) == Decimal("186.00")
    assert payload["cashback_earned_points"] == 0


def test_benefit_check_does_not_offer_personal_discount_without_promo(
    client: TestClient,
    registered_user,
):
    _set_partner_program(
        registered_user["user_id"],
        purchase_total="200000.00",
        promo_code=None,
    )

    response = client.post(
        "/api/v1/users/me/benefits/check",
        headers=registered_user["headers"],
        json={"subtotal": "200.00", "currency": "RUB"},
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["personal_discount"] is None
    assert payload["reward_program"] == "bonus"
    assert payload["reward_mode"] == "cashback"
    assert payload["cashback_earned_points"] == 10
    assert payload["available_discount_options"] == []
    assert payload["stacked_discount_amount"] == "0.00"


def test_benefit_check_applies_personal_discount_to_discountable_subtotal_only(client: TestClient, registered_user):
    _set_partner_program(registered_user["user_id"])

    response = client.post(
        "/api/v1/users/me/benefits/check",
        headers=registered_user["headers"],
        json={"subtotal": "200.00", "discountable_subtotal": "100.00", "currency": "RUB", "reward_mode": "promo"},
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["entered_code_matches"] == []
    assert payload["reward_mode"] == "promo"
    assert _decimal(payload["stacked_discount_amount"]) == Decimal("3.00")
    assert _decimal(payload["total_after_discounts"]) == Decimal("197.00")


def test_benefit_check_rejects_unknown_entered_code_without_external_lookup(client: TestClient, registered_user, monkeypatch):
    from src.app.services.benefits import service

    monkeypatch.setattr(service, "bitrix_promo_configured", lambda: False)
    response = client.post(
        "/api/v1/users/me/benefits/check",
        headers=registered_user["headers"],
        json={"code": "Огонь26", "subtotal": "200.00", "discountable_subtotal": "100.00", "currency": "RUB"},
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["entered_code"] is None
    assert payload["entered_code_matches"] == []
    assert payload["unresolved_code_reason"] is None
    assert payload["reward_program"] == "bonus"  # An invalid code doesn't change the account's program.
    assert payload["reward_mode"] == "cashback"
    assert payload["cashback_earned_points"] == 10
    assert _decimal(payload["cashback_percent"]) == 5
    assert _decimal(payload["stacked_discount_amount"]) == Decimal("0.00")
    assert _decimal(payload["total_after_discounts"]) == Decimal("200.00")


def test_benefit_check_uses_owned_order_draft_context(monkeypatch):
    draft_items = [
        SimpleNamespace(
            product_id=11,
            variant_id=17,
            quantity=2,
            line_total=Decimal("200.00"),
        )
    ]
    draft = SimpleNamespace(
        basket_subtotal=Decimal("200.00"),
        currency="RUB",
        items=draft_items,
        delivery_total=Decimal("199.00"),
        delivery_address=None,
    )
    quote_items = [
        {
            "product_system_id": "product-system-id",
            "variant_system_id": "variant-system-id",
            "quantity": 2,
        }
    ]
    captured: dict = {}

    async def fake_get_order_draft(_db, draft_id: int, *, user_id: int):
        assert draft_id == 42
        assert user_id == 7
        return draft

    async def fake_discountable_subtotal(_db, lines):
        assert list(lines) == [(11, Decimal("200.00"))]
        return Decimal("200.00")

    async def fake_build_quote_items(_db, items):
        assert items is draft_items
        return quote_items

    async def fake_resolve(_db, **kwargs):
        captured.update(kwargs)
        return {
            "subtotal_source": "request",
            "basket_subtotal": kwargs["subtotal"],
            "currency": kwargs["currency"],
            "stacked_discount_amount": Decimal("6.00"),
            "total_after_discounts": Decimal("194.00"),
        }

    class FakeDB:
        committed = False

        async def get(self, model, identifier):
            return None

        async def commit(self):
            self.committed = True

    monkeypatch.setattr(benefits_module, "get_order_draft_by_id", fake_get_order_draft)
    monkeypatch.setattr(benefits_module, "discountable_subtotal_for_lines", fake_discountable_subtotal)
    monkeypatch.setattr(benefits_module, "build_bitrix_promo_items", fake_build_quote_items)
    monkeypatch.setattr(benefits_module, "resolve_benefits_for_user", fake_resolve)

    db = FakeDB()
    result = asyncio.run(
        benefits_module.check_my_benefits(
            payload=BenefitCheckPayload(
                draft_id=42,
                code="ROMANI",
                subtotal=Decimal("1.00"),
                discountable_subtotal=Decimal("1.00"),
                currency="USD",
            ),
            db=db,
            current_user=SimpleNamespace(id=7),
            request=Request({"type": "http", "headers": []}),
        )
    )

    assert result.basket_subtotal == Decimal("200.00")
    assert result.currency == "RUB"
    assert result.stacked_discount_amount == Decimal("6.00")
    assert captured["entered_code"] == "ROMANI"
    assert captured["subtotal"] == Decimal("200.00")
    assert captured["discountable_subtotal"] == Decimal("200.00")
    assert captured["delivery_total"] == Decimal("199.00")
    assert captured["currency"] == "RUB"
    assert captured["quote_items"] is quote_items
    assert db.committed is True


def test_basket_quote_uses_real_lines_and_keeps_delivery_outside_promo(monkeypatch):
    from unittest.mock import AsyncMock

    basket = SimpleNamespace(currency="RUB", delivery_total=Decimal("352.10"), delivery_address=None, items=[
        SimpleNamespace(product_id=11, quantity=1,
                        product=SimpleNamespace(system_id=uuid.uuid4(), sku="PRODUCT", discount_percent=0),
                        variant=SimpleNamespace(system_id=uuid.uuid4(), sku="VARIANT", price=Decimal("10890.00"))),
        SimpleNamespace(product_id=12, quantity=1,
                        product=SimpleNamespace(system_id=uuid.uuid4(), sku="EXCLUDED", discount_percent=0),
                        variant=SimpleNamespace(system_id=uuid.uuid4(), sku=None, price=Decimal("100.00"))),
    ])
    get_basket = AsyncMock(return_value=basket)
    discountable = AsyncMock(return_value=Decimal("10890.00"))
    resolve = AsyncMock(side_effect=lambda _, **kwargs: {
        "subtotal_source": "request", "basket_subtotal": kwargs["subtotal"], "currency": kwargs["currency"],
        "stacked_discount_amount": kwargs["discountable_subtotal"] * Decimal("0.03"),
        "total_after_discounts": kwargs["subtotal"] - kwargs["discountable_subtotal"] * Decimal("0.03"),
        "cash_total": kwargs["subtotal"] - kwargs["discountable_subtotal"] * Decimal("0.03") + kwargs["delivery_total"],
    })
    monkeypatch.setattr(benefits_module, "get_basket_by_user_id", get_basket)
    monkeypatch.setattr(benefits_module, "discountable_subtotal_for_lines", discountable)
    monkeypatch.setattr(benefits_module, "resolve_benefits_for_user", resolve)
    db = SimpleNamespace(commit=AsyncMock(), get=AsyncMock(return_value=None))
    result = asyncio.run(benefits_module.check_my_benefits(
        BenefitCheckPayload(use_basket=True, code="ROMANI", subtotal=Decimal("1"), currency="USD"),
        request=Request({"type": "http", "headers": []}), db=db, current_user=SimpleNamespace(id=7),
    ))
    get_basket.assert_awaited_once_with(db, 7)
    discountable.assert_awaited_once_with(db, [(11, Decimal("10890.00")), (12, Decimal("100.00"))])
    assert result.basket_subtotal == Decimal("10990.00")
    assert result.stacked_discount_amount == Decimal("326.70")
    assert result.cash_total == Decimal("11015.40")  # Goods less promo, plus full delivery.
    assert [item["sku"] for item in resolve.call_args.kwargs["quote_items"]] == ["VARIANT", "EXCLUDED"]


def test_own_checkout_phone_uses_the_persisted_profile(client, registered_user):
    headers = registered_user["headers"]
    digits = str(uuid.uuid4().int)[-10:]
    phone = f"+7{digits}"
    response = client.patch("/api/v1/users/me/profile/personal-data", headers=headers,
                            json={"phone_number": f"+7 ({digits[:3]}) {digits[3:]}"})
    assert response.status_code == 200, response.text
    assert response.json()["phone_number"] == phone
    reloaded = client.get("/api/v1/auth/me", headers=headers)
    assert reloaded.status_code == 200, reloaded.text
    assert reloaded.json()["phone_number"] == phone
    invalid = client.patch("/api/v1/users/me/profile/personal-data", headers=headers, json={"phone_number": "123"})
    assert invalid.status_code == 422
