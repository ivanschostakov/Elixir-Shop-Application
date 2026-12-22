"""Publish verified MoySklad order facts and reconcile unpaid price changes."""
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from zoneinfo import ZoneInfo

import config
from src.integrations.moysklad.amgroup import linked_lead_id
from src.integrations.moysklad.client.common import CUSTOMER_ORDER_ATTR_IDS
from src.integrations.moysklad.idempotency import build_customerorder_external_code
from src.integrations.moysklad.settlement_checkout import attributes, entity_id, money, order_settlement
from src.integrations.moysklad.webhook_settings import webhook_account
from src.normalize import coerce_uuid

VIEW_KEY = "confirmed_company_order"
REVISION_REVIEW = "company_order_revision"
REVISION_MESSAGE = "Заказ изменился. Менеджер проверит сумму оплаты."
DELIVERY_NAME = "Доставка заказа"
MAX_ROWS = 40
MAX_CANARIES = 20
CENT = Decimal("0.01")
MOSCOW = ZoneInfo("Europe/Moscow")


def _str(value, limit):
    if isinstance(value, str):
        return value.strip()[:limit] or None
    return None


def _rubles(kopecks):
    return str((money(kopecks) / 100).quantize(CENT, rounding=ROUND_HALF_UP))


def _source_time(value):
    if not isinstance(value, str):
        raise ValueError("missing_ms_update_time")
    moment = datetime.fromisoformat(value)
    return (moment if moment.tzinfo else moment.replace(tzinfo=MOSCOW)).astimezone(timezone.utc).isoformat(timespec="microseconds")


def _verified_identity(order, remote):
    identity = (order.checkout_snapshot or {}).get("moysklad_document_identity") or {}
    agent = coerce_uuid(identity.get("counterparty_id"))
    organization = coerce_uuid(identity.get("organization_id"))
    expected_currency = coerce_uuid(config.MOY_SKLAD_CURRENCY_ID)
    rate = remote.get("rate") or {}
    return bool(
        agent and organization and expected_currency and remote.get("applicable") is True and not remote.get("deleted")
        and entity_id(remote) == order.moysklad_customerorder_id
        and remote.get("externalCode") == build_customerorder_external_code(order_id=order.id)
        and linked_lead_id(remote) == order.amocrm_lead_id
        and entity_id(remote.get("agent")) == agent
        and entity_id(remote.get("organization")) == organization
        and entity_id(rate.get("currency")) == expected_currency
        and money(rate.get("value", 1)) == 1
        and order.currency == "RUB"
    )


def _positions(remote):
    container = remote.get("positions") or {}
    rows = container.get("rows")
    if (not isinstance(rows, list) or not 1 <= len(rows) <= MAX_ROWS
            or (container.get("meta") or {}).get("size", len(rows)) != len(rows)):
        raise ValueError("incomplete_ms_positions")
    items, seen = [], set()
    delivery, total = Decimal(0), Decimal(0)
    for row in rows:
        position_id, assortment = entity_id(row), row.get("assortment") or {}
        assortment_id, name = entity_id(assortment), _str(assortment.get("name"), 250)
        kind = (assortment.get("meta") or {}).get("type")
        units, price, discount = [Decimal(str(row[key])) for key in ("quantity", "price", "discount")]
        if (not position_id or position_id in seen or not assortment_id or not name
                or kind not in {"product", "variant", "bundle", "service"}
                or not all(v.is_finite() for v in (units, price, discount))
                or not Decimal(0) < units <= 1000000 or units != int(units)
                or not Decimal(0) <= price <= 10**11 or price != int(price)
                or not Decimal(0) <= discount <= 100):
            raise ValueError("invalid_ms_position")
        seen.add(position_id)
        net = (units * price * (1 - discount / 100)).quantize(Decimal(1), rounding=ROUND_HALF_UP)
        if kind == "service" and name == DELIVERY_NAME:
            delivery += net
        else:
            items.append({
                "line_id": str(position_id), "assortment_id": str(assortment_id), "name": name,
                "quantity": int(units), "catalog_unit_rubles": _rubles(price),
                "discount_percent": format(discount.normalize(), "f"), "line_rubles": _rubles(net),
            })
        total += net
    if not items or total != money(remote.get("sum")):
        raise ValueError("ms_totals_do_not_match_position_rounding")
    return items, delivery


def _can_publish_address(order, remote):
    return not (order.is_shipped or order.delivery_created_at or order.delivery_provider_ref
                or order.yandex_request_id or remote.get("demands"))


def build_company_view(order, remote):
    if not _verified_identity(order, remote):
        raise ValueError("company_view_identity_mismatch")
    items, delivery = _positions(remote)
    gross = money(remote["sum"]) / 100
    settlement = order_settlement(order) or {}
    original_gross = money(settlement.get("gross_rubles", order.grand_total))
    fields = attributes(remote)
    delivery_editable = _can_publish_address(order, remote)
    return {
        "source": "moysklad", "order_number": _str(remote.get("name"), 120),
        "source_updated_at": _source_time(remote.get("updated")),
        "currency": order.currency, "items": items, "total_rubles": _rubles(remote["sum"]),
        "delivery_rubles": _rubles(delivery), "recorded_cash_rubles": _rubles(remote.get("payedSum", 0)),
        "delivery_address": _str(remote.get("shipmentAddress"), 480) if delivery_editable else None,
        "recipient_name": _str(fields.get(CUSTOMER_ORDER_ATTR_IDS.get("recipient_name", "")), 160) if delivery_editable else None,
        "recipient_phone": _str(fields.get(CUSTOMER_ORDER_ATTR_IDS.get("recipient_phone", "")), 32) if delivery_editable else None,
        "tracking_number": _str(fields.get(CUSTOMER_ORDER_ATTR_IDS["tracking_number"]), 64),
        "payment_revision_pending": gross != original_gross or money(order.delivery_total) != delivery / 100,
    }


def canary_codes():
    codes = frozenset(config.ORDER_SYNC_CUSTOMER_VIEW_CANARY_CODES)
    return codes if len(codes) <= MAX_CANARIES else frozenset()


def company_order_events_enabled():
    return config.ORDER_SYNC_CUSTOMER_VIEW_EVENT_ENABLED and webhook_account() is not None


def _view_enabled(order):
    return (getattr(order, "order_code", None) in canary_codes()
            or (company_order_events_enabled() and getattr(order, "moysklad_customerorder_id", None) is not None))


def company_view(order):
    if _view_enabled(order):
        return (getattr(order, "checkout_snapshot", None) or {}).get(VIEW_KEY)
    return None


def requires_company_payment_review(order):
    view = company_view(order)
    return bool(view and view.get("payment_revision_pending") and not order.is_paid and not order.is_canceled
                and order.payment_status not in {"paid", "refunded", "canceled"})


def company_payment_issue(order):
    waiting = bool((company_view(order) or {}).get("payment_revision_waiting_for_qr"))
    message = "Заказ изменился. Ждём закрытия предыдущего счёта СБП." if waiting else REVISION_MESSAGE
    return {"code": REVISION_REVIEW, "message": message, "retrying": waiting, "retry_until": None}


async def save_company_view(db, order, remote, *, fulfillment=None, observed_at=None, client=None, retry_qr=True):
    view = build_company_view(order, remote)
    if not _view_enabled(order):
        return {"customer_view": "shadow"}
    from .company_order_payment import revision
    from .settlement_payment import settlement_lock

    # Use checkout's lock order before taking the order row lock. A bank
    # callback takes the row lock and may have applied payment in the interim.
    settlement = order_settlement(order)
    key = settlement.get("counterparty_id") if settlement else f"order:{order.id}"
    if client is not None and key and (view["payment_revision_pending"] or revision(order)):
        async with settlement_lock(key, payment=True):
            return await _save_view(db, order, remote, view, fulfillment, observed_at, client, retry_qr)
    return await _save_view(db, order, remote, view, fulfillment, observed_at, None, retry_qr)


async def _save_view(db, order, remote, view, fulfillment, observed_at, client, retry_qr):
    from .company_order_payment import WAITING_FOR_QR, apply_unpaid_revision, revision

    stamp = order.updated_at
    await db.refresh(order, with_for_update=True)
    if order.updated_at != stamp or not _verified_identity(order, remote):
        return {"customer_view": "superseded"}
    previous = company_view(order) or {}
    if not _can_publish_address(order, remote):
        for field in ("delivery_address", "recipient_name", "recipient_phone"):
            view[field] = previous.get(field)
    previous_time = previous.get("source_updated_at")
    if previous_time and view["source_updated_at"] < previous_time:
        return {"customer_view": "stale_ms_revision"}
    # New tracking/recipient fields may be added independently of an existing saved revision.
    if previous_time == view["source_updated_at"] and any(
        previous[k] != value for k, value in view.items() if k in previous
    ):
        return {"customer_view": "conflicting_ms_revision"}
    previous_fulfillment = previous.get("fulfillment")
    latest_observed = previous.get("fulfillment_observed_at")
    if fulfillment is not None and observed_at and (not latest_observed or observed_at > latest_observed):
        if fulfillment != previous_fulfillment:
            view.update(fulfillment=fulfillment, fulfillment_observed_at=observed_at)
    if "fulfillment" not in view and previous_fulfillment is not None:
        view.update(fulfillment=previous_fulfillment, fulfillment_observed_at=latest_observed)
    result = None
    waiting_for_invoice = (revision(order) and not revision(order).get("invoice_id") and remote.get("invoicesOut"))
    if client is not None and (view["payment_revision_pending"] or waiting_for_invoice):
        result = await apply_unpaid_revision(db, client, order, remote, view)
        if result == WAITING_FOR_QR and not retry_qr:
            result = None
        if result == "applied":
            view["payment_revision_pending"] = False
        elif result == WAITING_FOR_QR:
            view["payment_revision_waiting_for_qr"] = True
    if previous == view and result != "applied":
        if result == WAITING_FOR_QR:
            return {"customer_view": "unchanged", "payment_revision": result}
        return {"customer_view": "unchanged"}
    order.checkout_snapshot = {**order.checkout_snapshot, VIEW_KEY: view}
    from src.app.services.admin.alerts import raise_admin_alert, resolve_admin_alert

    fingerprint = f"order:company-revision:{order.id}"
    if requires_company_payment_review(order) and result != WAITING_FOR_QR:
        await raise_admin_alert(db, severity="warning", source="moysklad", code=REVISION_REVIEW,
            title_ru="В МойСкладе изменилась сумма или доставка", title_en="Order terms changed in MoySklad",
            message="Сверьте итог заказа с покупателем и проверьте старый QR. Не запрашивайте повторную оплату.",
            fingerprint=fingerprint, entity_type="order", entity_id=order.id, path=f"/sales/orders/{order.id}")
    elif not requires_company_payment_review(order):
        await resolve_admin_alert(db, fingerprint=fingerprint)
    await db.commit()
    return {"customer_view": "updated", **({"payment_revision": result} if result else {})}
