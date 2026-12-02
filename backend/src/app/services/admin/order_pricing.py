from decimal import Decimal
from typing import Any

from src.app.modules.admin.schemas.core.orders import OrderBalanceBreakdownRead, OrderDiscountRead, OrderPricingBreakdownRead
from src.integrations.moysklad.settlement_checkout import SOURCE_KIND, money


def _amount(raw: Any) -> Decimal | None:
    try:
        return money(raw)
    except ValueError:
        return None


def order_pricing_breakdown(
    snapshot: dict[str, Any] | None, *, manager_order_total: Decimal | None = None,
) -> OrderPricingBreakdownRead:
    snapshot = snapshot or {}
    discounts = []
    benefits = snapshot.get("benefits")
    applications = benefits.get("applications") if isinstance(benefits, dict) else None
    if isinstance(applications, list):
        for application in applications:
            if not isinstance(application, dict):
                continue
            kind = application.get("source_kind")
            if not isinstance(kind, str) or kind == SOURCE_KIND:
                continue
            amount = _amount(application.get("discount_amount"))
            if not amount:
                continue
            code = application.get("code")
            percent = _amount(application.get("discount_percent"))
            discounts.append(OrderDiscountRead(
                source_kind=kind, amount=amount, code=(code.strip() or None) if isinstance(code, str) else None,
                discount_percent=percent if percent is not None and 0 < percent <= 100 else None,
            ))

    settlement = snapshot.get("settlement_payment")
    balance = None
    agreed_amount_due = None
    if isinstance(settlement, dict) and settlement:
        before = _amount(settlement.get("gross_rubles"))
        state = settlement.get("status")
        applied = _amount(settlement.get("balance_rubles"))
        if state in ("confirmed", "accounted") and applied is not None and (before is None or applied <= before):
            balance = OrderBalanceBreakdownRead(
                status="confirmed", before_balance=before, amount=applied,
            )
        elif state == "released":
            balance = OrderBalanceBreakdownRead(status="released", before_balance=before)
        else:
            # The quote is not a debit. Never substitute the customer's entire wallet balance.
            estimated = _amount(settlement.get("maximum_balance_rubles"))
            if before is not None and estimated is not None and estimated > before:
                estimated = None
            balance = OrderBalanceBreakdownRead(status="pending", before_balance=before, amount=estimated)
            cash = _amount(settlement.get("cash_rubles"))
            if (manager_order_total is not None and state == "reserved"
                    and cash == manager_order_total and before is not None and applied is not None
                    and before - applied == cash):
                balance.amount = applied
                agreed_amount_due = cash

    return OrderPricingBreakdownRead(discounts=discounts, balance=balance, agreed_amount_due=agreed_amount_due)
