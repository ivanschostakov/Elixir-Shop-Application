from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
import config
from fastapi import HTTPException
from starlette import status
from src.app.services.benefits.money import quantize_money
from src.database.models import OrderDraft
from src.integrations.moysklad.app_invoice import assign_invoice_channel, freeze_balance_checkout, freeze_zero_checkout
from src.integrations.moysklad.settlement_checkout import money


def _json_money(value: Any) -> float:
    return float(quantize_money(value) or Decimal("0.00"))


def _json_safe_benefits(resolved_benefits: dict[str, Any] | None) -> dict[str, Any]:
    if resolved_benefits is None: return {"use_bonus_rubles": False}

    return {
        "entered_code": resolved_benefits.get("entered_code"),
        "ms_referrer_id": resolved_benefits.get("ms_referrer_id"),
        "ms_order_promo": resolved_benefits.get("ms_order_promo"),
        "ms_promo_buyer_id": resolved_benefits.get("ms_promo_buyer_id"),
        "reward_program": resolved_benefits.get("reward_program"),
        "reward_mode": resolved_benefits.get("reward_mode"),
        "basket_subtotal": _json_money(resolved_benefits.get("basket_subtotal")),
        "stacked_discount_amount": _json_money(resolved_benefits.get("stacked_discount_amount")),
        "total_after_discounts": _json_money(resolved_benefits.get("total_after_discounts")),
        "cash_total": _json_money(resolved_benefits["cash_total"]) if resolved_benefits.get("cash_total") is not None else None,
        "use_bonus_rubles": resolved_benefits.get("use_bonus_rubles"),
        "balance_redemption_mode": resolved_benefits.get("balance_redemption_mode"),
        "bonus_applied_points": resolved_benefits.get("bonus_applied_points"),
        "bonus_applied_rubles": (float(money(resolved_benefits["bonus_applied_rubles"]))
                                 if resolved_benefits.get("bonus_applied_rubles") is not None else None),
        "cashback_percent": str(resolved_benefits.get("cashback_percent") or 0),
        "cashback_earned_points": int(resolved_benefits.get("cashback_earned_points") or 0),
        "cashback_expires_in_days": int(resolved_benefits.get("cashback_expires_in_days") or 0),
        "settlement_counterparty_id": resolved_benefits.get("settlement_counterparty_id"),
        "settlement_balance_rubles": (str(resolved_benefits["settlement_balance_rubles"])
                                     if resolved_benefits.get("settlement_balance_rubles") is not None else None),
        "applications": [
            {
                "source_kind": option.get("source_kind"),
                "code": option.get("code"),
                "discount_percent": str(option.get("discount_percent")) if option.get("discount_percent") is not None else None,
                "discount_amount": str(option.get("applied_discount_amount")) if option.get("applied_discount_amount") is not None else None,
                "sequence": option.get("sequence"),
                "source_external_id": option.get("source_external_id"),
                "benefit_units": str(option.get("benefit_units")) if option.get("benefit_units") is not None else None,
                "benefit_unit_name": option.get("benefit_unit_name"),
            }
            for option in resolved_benefits.get("stacked_discount_options", [])
        ],
        "priced_items": resolved_benefits.get("priced_items", []),
        "discount_excluded_product_ids": resolved_benefits.get("discount_excluded_product_ids", []),
    }


def _checkout_snapshot_item(item) -> dict[str, Any]:
    return {
        "id": item.product_id,
        "featureId": item.variant_id,
        "name": item.product_name,
        "product_name": item.product_name,
        "feature_name": item.variant_name,
        "code": item.product_sku,
        "qty": item.quantity,
        "price": float(item.unit_price),
        "subtotal": float(item.line_total),
        **({"promotion_gift": True} if getattr(item, "is_promotion_gift", False) else {}),
    }


def _build_checkout_snapshot(draft: OrderDraft, *, payment_method: str, selected_delivery_service: str, selected_delivery_payload: dict[str, Any], resolved_benefits: dict[str, Any] | None = None, client_platform: str | None = None, linked_buyer_id=None, catalog_sources=None, automatic_checkout: bool = False) -> dict[str, Any]:
    if draft.recipient is None: raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Recipient is required")
    items = [_checkout_snapshot_item(item) for item in draft.items]
    if catalog_sources is not None:
        from src.app.services.catalog_merchandising import product_catalog_discount_percent
        for row in items:
            price, product = catalog_sources[row["featureId"]]
            row["catalog_price"] = str(price)
            row["catalog_discount_percent"] = str(product_catalog_discount_percent(product))
    snapshot = {
        "source": "shop_application",
        "order_export_version": 1,
        "ms_position_pricing_version": 2,
        "ms_checkout_version": 2,
        "ms_buyer_at_checkout": str(linked_buyer_id) if linked_buyer_id else None,
        "client_platform": client_platform if client_platform in {"ios", "android", "web"} else "unknown",
        "payment_method": payment_method,
        "contact_info": {
            "name": draft.recipient.name,
            "surname": draft.recipient.surname,
            "phone": draft.recipient.phone,
            "email": draft.recipient.email,
        },
        "checkout_data": {"items": items, "total": float(draft.basket_subtotal)},
        "benefits": _json_safe_benefits(resolved_benefits),
        "selected_delivery": deepcopy(selected_delivery_payload),
        "selected_delivery_service": selected_delivery_service,
        "commentary": draft.comment or "Не указан",
        "order_date": datetime.now(timezone.utc).isoformat(),
    }
    if config.MOY_SKLAD_ORDER_SYNC_ENABLED and config.MOY_SKLAD_AMGROUP_CHECKOUT_ENABLED:
        snapshot["crm_order_owner"] = "amgroup"
    benefits = snapshot["benefits"]
    if benefits.get("settlement_counterparty_id") and benefits.get("use_bonus_rubles"):
        quoted_cash = quantize_money(
            Decimal(str(benefits["cash_total"])) if benefits.get("cash_total") is not None
            else Decimal(str(benefits["total_after_discounts"])) + draft.delivery_total)
        snapshot["settlement_payment"] = {
            "version": 1, "status": "awaiting_invoice",
            "mode": benefits.get("balance_redemption_mode", "explicit"),
            "counterparty_id": benefits["settlement_counterparty_id"],
            "maximum_balance_rubles": benefits["bonus_applied_rubles"],
            "requested_balance_rubles": None if benefits.get("balance_redemption_mode") == "automatic" else benefits["bonus_applied_rubles"],
            "quoted_cash_rubles": str(quoted_cash),
            "gross_rubles": str(quantize_money(quoted_cash + Decimal(str(benefits["bonus_applied_rubles"])))),
        }
    assign_invoice_channel(snapshot)
    freeze_zero_checkout(snapshot, currency=getattr(draft, "currency", None))
    freeze_balance_checkout(snapshot, currency=getattr(draft, "currency", None), automatic=automatic_checkout)
    if automatic_checkout and payment_method == "later":
        snapshot["manager_order_handoff"] = {"version": 1, "state": "requested"}
    return snapshot
