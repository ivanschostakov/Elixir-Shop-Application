import asyncio
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import Session

import config
from src.app.services.checkout_promotion_rewards import prepare_promotion_reward_credits
from src.app.services.checkout_promotion_rules import PromotionRules
from src.app.services.checkout_promotions import AppliedPromotion, Line, PromotionPlan, match_cart
from src.database.models import CheckoutPromotion, CheckoutPromotionUse, LoyaltyBonusCredit, Order, OrderItem, User, Variant
from test_automatic_checkout_db import checkout, guest_email, registered_user, stub_amocrm, variant_factory
from test_guest_checkout_api import _build_pickup_payload, sync_engine


@pytest.mark.parametrize(("kind", "target_id", "expected"), [
    ("variant", 10, {}),
    ("variant", 11, {11}),
    ("product", 1, {11, 12}),
])
def test_variant_and_product_targets(kind, target_id, expected):
    rules = PromotionRules.model_validate({"targets": [{"kind": kind, "id": target_id}], "shipping": "free"})
    lines = {vid: Line(SimpleNamespace(id=vid, product_id=pid), qty, Decimal("100"))
             for vid, pid, qty in [(11, 1, 4), (12, 1, 1), (20, 2, 1)]}
    assert set(match_cart(rules, lines)) == set(expected)


def test_shipping_combines_paid_and_gift_units_of_same_variant():
    variant = SimpleNamespace(id=12, product_id=1)
    rules = PromotionRules.model_validate({"gift": {"variant_id": variant.id}})
    plan = PromotionPlan(applied=[AppliedPromotion(1, "Gift", rules, {}, gift=Line(variant, 1, Decimal(0)))])
    result = plan.shipping_items([SimpleNamespace(variant_id=12, quantity=2)])
    assert [(row.variant_id, row.quantity) for row in result] == [(12, 3)]


@pytest.mark.parametrize(("kind", "applies", "platform", "source"), [
    ("variant", False, "ios", "basket"),
    ("product", True, "ios", "basket"),
    ("product", False, "web", "basket"),
    ("product", True, "android", "draft"),
])
def test_gift_and_delivery_use_the_same_target_in_basket_and_order(client, checkout, registered_user,
                                                                 variant_factory, kind, applies, platform, source):
    product = variant_factory(price=Decimal("100"), stock=20)
    water = variant_factory(price=Decimal("25"), stock=20)
    headers = {**registered_user["headers"], "X-App-Platform": platform}
    basket_url = "/api/v1/users/me/basket"
    with Session(sync_engine) as db:
        sibling = Variant(product_id=product["product_id"], sku=uuid4().hex, name="Sibling",
                          stock=20, price=Decimal("150"))
        campaign = CheckoutPromotion(
            title="Delivery and one gift", public_text="One gift per order", enabled=True,
            rules=PromotionRules.model_validate({
                "targets": [{"kind": kind, "id": product[f"{kind}_id"]}],
                "shipping": "free", "gift": {"variant_id": water["variant_id"]},
            }).model_dump(mode="json"),
        )
        db.add_all([sibling, campaign])
        db.flush()
        variant_id, campaign_id = sibling.id, campaign.id
        db.commit()
    try:
        response = client.post(f"{basket_url}/items", headers=headers, json={"variant_id": variant_id, "quantity": 4})
        assert response.is_success, response.text
        recipient = {"name": "Test", "surname": "Buyer", "phone": "+79991234567", "email": registered_user["email"]}
        order_payload = {}
        if source == "basket":
            response = client.patch(f"{basket_url}/checkout", headers=headers, json={
                "new_delivery_address": _build_pickup_payload(), "new_recipient": recipient,
            })
        else:
            drafts_url = "/api/v1/users/me/order-drafts"
            response = client.post(drafts_url, headers=headers, json=_build_pickup_payload())
            assert response.is_success, response.text
            draft_id = response.json()["id"]
            order_payload["draft_id"] = draft_id
            response = client.patch(f"{drafts_url}/{draft_id}", headers=headers, json={"new_recipient": recipient})
        assert response.is_success, response.text
        basket = response.json()
        assert Decimal(str(basket["delivery_total"])) == (0 if applies else 199)
        gifts = [item for item in basket["items"] if item["id"] < 0]
        assert [(item["variant_id"], item["quantity"], Decimal(str(item["line_total"]))) for item in gifts] == (
            [(water["variant_id"], 1, Decimal(0))] if applies else [])
        response = client.post("/api/v1/users/me/orders", headers=headers, json={
            "payment_method": "later", "automatic_checkout": True,
            "expected_total_kopecks": (600 if applies else 799) * 100,
            **order_payload,
        })
        assert response.is_success, response.text
        with Session(sync_engine) as db:
            order_id = response.json()["id"]
            order = db.get(Order, order_id)
            assert order.grand_total == (600 if applies else 799)
            gifts = db.scalars(select(OrderItem).where(OrderItem.order_id == order_id, OrderItem.is_promotion_gift)).all()
            assert [(item.variant_id, item.quantity, item.line_total) for item in gifts] == (
                [(water["variant_id"], 1, Decimal(0))] if applies else [])
            use = db.get(CheckoutPromotionUse, (campaign_id, order_id))
            assert (use.gift_quantity if use else 0) == int(applies)
    finally:
        with Session(sync_engine) as db:
            campaign = db.get(CheckoutPromotion, campaign_id)
            campaign.enabled = False
            db.commit()


def test_bonus_credit_is_queued_once_and_only_after_payment_and_shipment(checkout, registered_user, monkeypatch):
    order_id, _ = checkout.submit()
    monkeypatch.setattr(config, "LOYALTY_USE_SETTLEMENT_BALANCE", True)
    monkeypatch.setattr(config, "MOY_SKLAD_BONUS_PAYMENT_TEMPLATE_ID", str(uuid4()))
    buyer = uuid4()
    with Session(sync_engine) as db:
        user = db.get(User, registered_user["user_id"])
        user.moysklad_counterparty_id = buyer
        order = db.get(Order, order_id)
        order.moysklad_customerorder_id = uuid4()
        campaign = CheckoutPromotion(title="Bonus rubles", public_text="", enabled=False,
            rules=PromotionRules.model_validate({"bonus": {"kind": "amount", "value": 10}}).model_dump(mode="json"))
        db.add(campaign)
        db.flush()
        db.add(CheckoutPromotionUse(promotion_id=campaign.id, order_id=order_id,
            buyer_key=f"ms:{buyer}", bonus_rubles=10))
        db.commit()

    async def run():
        engine = create_async_engine(config.ASYNC_DB_URL)
        try:
            async with AsyncSession(engine, expire_on_commit=False) as db:
                order = await db.get(Order, order_id)
                assert await prepare_promotion_reward_credits(db) == 0
                order.is_paid = True
                order.payment_status = "paid"
                await db.commit()
                assert await prepare_promotion_reward_credits(db) == 0
                order.is_shipped = True
                await db.commit()
                assert await prepare_promotion_reward_credits(db) == 1
                assert await prepare_promotion_reward_credits(db) == 0
                credits = (await db.scalars(select(LoyaltyBonusCredit).where(LoyaltyBonusCredit.order_id == order_id))).all()
                assert [(credit.source_kind, credit.points, credit.status) for credit in credits] == [
                    ("checkout_promotion_bonus", 10, "pending")]
        finally:
            await engine.dispose()

    asyncio.run(run())
