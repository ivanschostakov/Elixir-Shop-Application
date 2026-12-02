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


def test_handed_off_sbp_order_keeps_bank_reference_and_displays_exact_reserved_amount():
    now = ufa_now()
    order = Order(
        id=1, order_code="EP-TEST", user=User(id=12, name="Test", surname="Customer"),
        status="Ожидание ответа", items_count=8, total_quantity=9, basket_subtotal=Decimal("21860.00"),
        delivery_total=Decimal("377.62"), grand_total=Decimal("18775.82"), currency="RUB",
        selected_delivery_service="CDEK", payment_method="sbp", payment_status="pending",
        payment_provider="intellectmoney", payment_invoice_id="3600000000", amocrm_lead_id=15,
        is_paid=False, is_canceled=False, created_at=now, updated_at=now,
        checkout_snapshot={
            "manager_delivery": {"state": "confirmed", "lead": "15", "original_method": "sbp",
                                 "reason": "payment_reconciliation", "verified": False},
            "settlement_payment": {"status": "reserved", "gross_rubles": "20581.82",
                                   "cash_rubles": "18775.82", "balance_rubles": "1806.00"},
        },
    )
    detail = serialize_admin_order_detail(order)
    assert detail.manager_handoff_reason == "payment_reconciliation"
    assert detail.payment_method == "sbp"
    assert detail.payment_invoice_id == "3600000000"
    assert detail.pricing_breakdown.agreed_amount_due == Decimal("18775.82")
    assert detail.pricing_breakdown.balance.status == "pending"
    assert detail.pricing_breakdown.balance.amount == Decimal("1806.00")

    order.checkout_snapshot["settlement_payment"]["balance_rubles"] = "1700.00"
    assert serialize_admin_order_detail(order).pricing_breakdown.agreed_amount_due is None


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
