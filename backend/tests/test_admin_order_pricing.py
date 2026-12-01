from decimal import Decimal

from config import ufa_now
from src.app.modules.admin.helpers import serialize_admin_order_detail
from src.app.services.admin.order_pricing import order_pricing_breakdown
from src.database.models import Order, User


def test_manager_order_keeps_discounts_and_marks_the_wallet_amount_as_pending():
    snapshot = {
        "benefits": {"settlement_balance_rubles": "30745.47", "applications": [
            {"source_kind": "app_referral", "discount_percent": "20", "discount_amount": "3302.00"},
            {"source_kind": "app_welcome", "discount_amount": "1000.00"},
            {"source_kind": "moysklad_settlement", "discount_amount": "13011.55"},
        ]},
        "settlement_payment": {
            "status": "awaiting_invoice", "gross_rubles": "13011.55", "maximum_balance_rubles": 13011.55,
            "quoted_cash_rubles": "0.00",
        },
    }
    now = ufa_now()
    order = Order(
        id=1, order_code="EP-TEST", user=User(id=12, name="Test", surname="Customer"),
        status="Created", items_count=6, total_quantity=10, basket_subtotal=Decimal("16890.00"),
        delivery_total=Decimal("423.55"), grand_total=Decimal("0"), currency="RUB",
        selected_delivery_service="CDEK", payment_method="later", payment_status="pending",
        is_paid=False, is_canceled=False, checkout_snapshot=snapshot, created_at=now, updated_at=now,
    )
    detail = serialize_admin_order_detail(order)
    pricing = detail.pricing_breakdown
    assert [(d.source_kind, d.amount) for d in pricing.discounts] == [
        ("app_referral", Decimal("3302.00")), ("app_welcome", Decimal("1000.00")),
    ]
    assert pricing.discounts[0].discount_percent == Decimal("20")
    assert pricing.balance.status == "pending"
    assert pricing.balance.before_balance == Decimal("13011.55")
    assert pricing.balance.amount == Decimal("13011.55")
    assert order.grand_total == detail.grand_total == 0


def test_confirmed_balance_uses_the_actual_exact_amount_not_the_estimate():
    pricing = order_pricing_breakdown({"settlement_payment": {
        "status": "confirmed", "gross_rubles": "13011.55", "maximum_balance_rubles": "13011.55",
        "balance_rubles": "4085.15", "displayed_spent_rubles": 4086,
    }})
    assert pricing.balance.status == "confirmed"
    assert pricing.balance.amount == Decimal("4085.15")


def test_missing_released_or_invalid_balance_does_not_invent_an_amount():
    assert order_pricing_breakdown({}).balance is None
    for state, expected in (("released", "released"), ("awaiting_invoice", "pending"), ("confirmed", "pending")):
        pricing = order_pricing_breakdown({
            "benefits": {"applications": [{"source_kind": "app_welcome", "discount_amount": "NaN"}]},
            "settlement_payment": {"status": state, "gross_rubles": "100.00", "maximum_balance_rubles": "200.00"},
        })
        assert pricing.discounts == []
        assert pricing.balance.status == expected
        assert pricing.balance.amount is None
