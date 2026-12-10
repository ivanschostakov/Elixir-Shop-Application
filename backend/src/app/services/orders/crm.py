import logging
from copy import deepcopy

from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette import status

from src.app.services.push_notifications import send_order_status_change_notification_if_needed
from src.database.crud import get_order_by_id, update_order
from src.database.models import Order, User
from src.database.schemas import OrderUpdate
from src.integrations.amocrm import get_amocrm_client
from src.integrations.amocrm.constants import CF, CHECKOUT_CHANNEL_ENUMS, CHECKOUT_DELIVERY_ENUMS, CHECKOUT_PAYMENT_ENUMS, NEW_ORDER_STATUS_IDS
from src.integrations.amocrm.schemas.common import AmoValue
from src.integrations.moysklad.order_sync import MOY_SKLAD_INVOICEOUT_STATE_PAID, MOY_SKLAD_STATE_INVOICE_PAID, sync_moysklad_customerorder_state, sync_moysklad_invoiceout_state
from src.app.services.referrals.paid_orders import sync_paid_order_referral_to_app_safe
from src.app.services.benefits.redemption import reverse_order_bonus_safe

from .common import _normalize_phone
from .fulfillment import create_delivery_for_order
from .fulfillment_payloads import normalize_address_for_cf
from src.integrations.moysklad.settlement_checkout import order_settlement
from src.integrations.moysklad.app_invoice import direct_balance_checkout, direct_zero_checkout
from src.integrations.moysklad.amgroup import uses_amgroup
from src.integrations.moysklad.order_sync.attributes import customerorder_promo_code
from src.integrations.moysklad.order_sync.positions import discount_explanation, has_catalog_markdown

log = logging.getLogger(__name__)
amocrm_client = get_amocrm_client()


def _amocrm_payment_label(payment_method: str | None) -> str:
    method = (payment_method or "").strip().lower()
    if method == "sbp": return "IntellectMoney"
    if method == "later": return "Оплата позже"
    return payment_method or "Не указан"


def _format_order_items(items: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    for idx, item in enumerate(items, start=1):
        name = str(item.get("name") or item.get("product_name") or item.get("feature_name") or "Товар").strip()
        quantity = int(item.get("qty") or 1)
        variant = str(item.get("feature_name") or "").strip()
        if variant and variant != name:
            name = f"{name} ({variant})"
        subtotal = Decimal(str(item.get("subtotal") or 0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        lines.append(f"{idx}. {name} {quantity}шт. — {subtotal:.2f}руб.")
    return "\n".join(lines) or "Товары не указаны."


def _checkout_lead_fields(order: Order, address: str) -> dict[int, object]:
    snapshot = order.checkout_snapshot or {}
    settlement = order_settlement(order)
    result: dict[int, object] = {
        CF["shipment_address"]: address,
        CF["composition"]: _format_order_items((snapshot.get("checkout_data") or {}).get("items") or []),
        CF["order_comment"]: "\n".join(filter(None, [order.comment, discount_explanation(order)])) or None,
        CF["order_budget"]: float(settlement["gross_rubles"] if settlement else order.grand_total),
        CF["cash_due"]: float(order.grand_total) if not settlement or settlement.get("status") == "confirmed" else None,
        CF["payment_status"]: AmoValue(enum_id=1233115),
    }
    if promo := customerorder_promo_code(snapshot):
        result[CF["promo_code"]] = promo
    for key, enum_id in (
        ("sales_channel", CHECKOUT_CHANNEL_ENUMS.get(snapshot.get("client_platform"))),
        ("checkout_payment_method", CHECKOUT_PAYMENT_ENUMS.get(order.payment_method)),
        ("delivery_method", CHECKOUT_DELIVERY_ENUMS.get((order.selected_delivery_service or "").upper())),
    ):
        if enum_id is not None:
            result[CF[key]] = AmoValue(enum_id=enum_id)
    return result


async def sync_moysklad_document_links(order: Order, *, customerorder_name: str | None = None, invoice_name: str | None = None) -> None:
    if not (order.checkout_snapshot or {}).get("order_export_version") or not order.amocrm_lead_id:
        return
    fields: dict[int, object] = {}
    if order_id := order.moysklad_customerorder_id:
        fields.update({
            CF["ms_order_id"]: str(order_id),
            CF["ms_order_url"]: f"https://online.moysklad.ru/app/#customerorder/edit?id={order_id}",
            CF["ms_order_number"]: customerorder_name,
        })
    if invoice_id := order.moysklad_invoiceout_id:
        fields.update({
            CF["ms_invoice_id"]: str(invoice_id),
            CF["ms_invoice_url"]: f"https://online.moysklad.ru/app/#invoiceout/edit?id={invoice_id}",
            CF["ms_invoice_number"]: invoice_name,
        })
    if fields:
        await amocrm_client.update_lead_order_fields(int(order.amocrm_lead_id), fields)


def _order_state_patch_for_amocrm_status(status_id: int) -> dict[str, Any]:
    paid_status_ids = getattr(amocrm_client, "PAID_STATUS_IDS", {amocrm_client.STATUS_IDS.get("check_paid")})
    return {
        "status": amocrm_client.STATUS_WORDS.get(status_id, f"Статус {status_id}"),
        "is_active": status_id not in {143, 142, 82657618},
        "is_paid": status_id in paid_status_ids,
        "is_canceled": status_id in {82657618, 143},
        "is_shipped": status_id in {76566302, 76566306},
    }


def _order_has_state_patch(order: Order, patch: dict[str, Any]) -> bool:
    return all(getattr(order, field) == value for field, value in patch.items())


def _payment_status_to_amocrm_status_id(payment_status: str | None) -> int | None:
    normalized = (payment_status or "").strip().lower()
    if not normalized: return None
    if normalized == "paid": return amocrm_client.STATUS_IDS["check_paid"]
    if normalized in {"hold", "partial", "error"}: return amocrm_client.STATUS_IDS.get("waiting_response")
    if normalized == "canceled": return amocrm_client.STATUS_IDS.get("canceled")
    if normalized == "refunded": return amocrm_client.STATUS_IDS.get("refund_declined")
    return None

def _is_delivery_data_error(exc: HTTPException) -> bool:
    if exc.status_code < 500: return True
    detail = exc.detail if isinstance(exc.detail, dict) else {}
    downstream_status = detail.get("status_code")
    try: return int(downstream_status) < 500
    except (TypeError, ValueError): return False

def _format_order_for_amocrm(order_number: str, payload: dict[str, Any], delivery_service: str, tariff: str | None, commentary_text: str, delivery_sum: Decimal, *, grand_total: Decimal | None = None, order_date: datetime | None = None) -> str:
    checkout = payload.get("checkout_data") or {}
    items = checkout.get("items") or []
    delivery = payload.get("selected_delivery") or {}
    contact = payload.get("contact_info") or {}
    address_data = delivery.get("address") or {}
    date_text = (order_date or datetime.now()).strftime("%d.%m.%Y")

    items_block = _format_order_items(items)

    items_total = Decimal(str(checkout.get("total") or 0))
    benefits = payload.get("benefits") or {}
    if grand_total is None:
        goods_total = Decimal(str(benefits.get("total_after_discounts", items_total)))
        grand_total = goods_total + delivery_sum
    goods_total = grand_total - delivery_sum
    settlement = payload.get("settlement_payment")
    if settlement:
        goods_total = Decimal(settlement["gross_rubles"]) - delivery_sum
    discount_total = items_total - goods_total
    base_label = "после скидок каталога, до скидок заказа" if has_catalog_markdown(payload) else "до скидок"
    discount_lines = []
    for application in benefits.get("applications") or []:
        amount = Decimal(str(application.get("discount_amount") or 0))
        if amount <= 0: continue
        kind = application.get("source_kind")
        if kind == "moysklad_settlement":
            continue
        if kind == "app_welcome":
            discount_lines.append(f"Приветственные бонусы приложения: -{amount:.2f} ₽ (скидка на товары, не списание с баланса МС)")
            continue
        label = "Бонусы" if kind == "moysklad_bonus" else f"Скидка / промокод {application.get('code') or ''}".strip()
        discount_lines.append(f"{label}: -{amount:.2f}")
    if discount_total > 0:
        discount_lines.append(f"Всего скидок и бонусов: -{discount_total:.2f}")
    discounts_block = "".join(f"{line}\n" for line in discount_lines)
    balance_block = ""
    payment_label = "Итого к оплате"
    if settlement:
        confirmed = settlement.get("status") == "confirmed"
        paid_from_balance = Decimal(str(settlement.get("balance_rubles") if confirmed else benefits.get("bonus_applied_rubles", 0)))
        balance_block = f"Стоимость заказа с доставкой: {Decimal(settlement['gross_rubles']):.2f}\nОплата с баланса МойСклад: {paid_from_balance:.2f}\n"
        if not confirmed:
            payment_label = "Предварительно к оплате (уточняется по счёту МойСклад)"
    service_normalized = (delivery_service or "").strip().upper()
    tariff_normalized = (tariff or "").strip().lower()
    delivery_mode = (delivery.get("deliveryMode") or "").strip()
    postal_code = address_data.get("postal_code") or ""
    formatted_address = address_data.get("formatted") or address_data.get("address") or address_data.get("name") or ""

    if service_normalized == "CDEK":
        if tariff_normalized == "office": prefix = "Доставка: Пункт выдачи СДЭК"
        elif tariff_normalized == "door": prefix = "Доставка: Курьер СДЭК"
        else: prefix = "Доставка: СДЭК"
        delivery_line = f"{prefix}: {postal_code}, {formatted_address}".strip(", ")

    elif service_normalized == "YANDEX":
        if delivery_mode == "self_pickup": prefix = "Доставка: Пункт выдачи Яндекс"
        else: prefix = "Доставка: Яндекс"
        delivery_line = f"{prefix}: {formatted_address}".strip()

    else: delivery_line = f"Доставка: {formatted_address or service_normalized or 'Не указана'}"

    full_name = " ".join(part for part in [contact.get("surname") or "", contact.get("name") or ""] if part).strip() or "Не указано"
    phone = contact.get("phone") or "Не указан"
    email = contact.get("email") or "Не указан"

    return (
        f"Заказ №{order_number} с Приложения\n"
        f"Дата заказа: {date_text}\n"
        f"Cостав заказа:\n"
        f"{items_block}\n\n"
        f"{delivery_line}\n"
        f"Стоимость товаров {base_label}: {items_total:.2f}\n"
        f"{discounts_block}"
        f"Стоимость товаров после скидок: {goods_total:.2f}\n"
        f"Стоимость доставки: {delivery_sum:.2f}\n"
        f"{balance_block}"
        f"{payment_label}: {grand_total:.2f}\n\n"
        f"Имя клиента: {full_name}\n"
        f"Номер телефона: {phone}\n"
        f"Email: {email}\n\n"
        f"Комментарий к заказу: {commentary_text or 'Не указан'}"
    )


async def sync_settlement_amount_to_crm(session: AsyncSession, order: Order) -> None:
    import asyncio
    import httpx
    from src.integrations.moysklad.settlement_checkout import money
    from src.normalize import coerce_uuid
    from .payment_attempt import settlement_pending
    from .payment_rejection import PaymentRejected

    settlement = order_settlement(order)
    quoted = settlement is not None and "quoted_cash_rubles" in settlement
    if not settlement or settlement.get("status") != "confirmed" or not order.amocrm_lead_id:
        if quoted:
            raise settlement_pending()
        return
    marker = f"{settlement['invoice_id']}:{settlement['cash_rubles']}:{settlement['balance_rubles']}"
    cached = settlement.get("crm_calculation")
    if not quoted and cached == marker:
        return
    widget_owned = uses_amgroup(order)
    price = None if widget_owned else int(money(settlement["gross_rubles"]).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    if quoted:
        lead_id = int(order.amocrm_lead_id)
        oid, iid = order.moysklad_customerorder_id, order.moysklad_invoiceout_id
        gross, cash = money(settlement["gross_rubles"]), money(settlement["cash_rubles"])
        if (not oid or not iid or coerce_uuid(settlement["invoice_id"]) != iid
                or cash != money(settlement["quoted_cash_rubles"]) or cash != money(order.grand_total)):
            raise PaymentRejected("crm_settlement_changed", "Подтверждённый расчёт заказа изменился. Нужна сверка.")

        async def read_fields():
            try:
                lead = await amocrm_client.get_lead(lead_id)
            except (HTTPException, httpx.HTTPError, TimeoutError, ValueError) as exc:
                raise settlement_pending() from exc
            if not isinstance(lead, dict) or not lead.get("id"):
                raise settlement_pending()
            if str(lead["id"]) != str(lead_id) or lead.get("is_deleted"):
                raise PaymentRejected("crm_lead_mismatch", "Не удалось сверить сделку amoCRM.")
            wanted = {CF[k] for k in ("ms_order_id", "ms_invoice_id", "order_budget", "cash_due")}
            fields = {}
            rows = lead.get("custom_fields_values")
            if not isinstance(rows, list):
                raise settlement_pending()
            for row in rows:
                if not isinstance(row, dict) or not str(row.get("field_id")).isdecimal():
                    raise settlement_pending()
                fid = int(row["field_id"])
                if fid not in wanted:
                    continue
                values = row.get("values") or []
                if (fid in fields or not isinstance(values, list) or len(values) > 1
                        or values and (not isinstance(values[0], dict) or "value" not in values[0])):
                    raise PaymentRejected("crm_ambiguous_fields", "Поля сделки amoCRM неоднозначны.")
                fields[fid] = values[0].get("value") if values else None
            for fid, expected in ((CF["ms_order_id"], oid), (CF["ms_invoice_id"], iid)):
                if fields.get(fid) not in (None, "") and coerce_uuid(fields[fid]) != expected:
                    raise PaymentRejected("crm_document_mismatch", "Сделка amoCRM связана с другим документом МойСклад.")
            return fields

        def verified(fields):
            try:
                # The widget can truncate the reporting budget to rubles. Cash due is never rounded.
                reported_gross = money(fields.get(CF["order_budget"]))
                return (coerce_uuid(fields.get(CF["ms_order_id"])) == oid
                        and coerce_uuid(fields.get(CF["ms_invoice_id"])) == iid
                        and money(fields.get(CF["cash_due"])) == cash
                        and reported_gross in (gross, int(gross)))
            except ValueError:
                return False

        async def locked_state():
            await session.refresh(order, attribute_names=["checkout_snapshot", "amocrm_lead_id", "grand_total",
                "moysklad_customerorder_id", "moysklad_invoiceout_id"], with_for_update=True)
            current = order_settlement(order) or {}
            if ((order.amocrm_lead_id, order.moysklad_customerorder_id, order.moysklad_invoiceout_id,
                 order.grand_total) != (lead_id, oid, iid, cash) or any(current.get(k) != settlement.get(k)
                    for k in ("status", "invoice_id", "quoted_cash_rubles", "cash_rubles", "gross_rubles",
                              "balance_rubles", "displayed_spent_rubles"))):
                raise PaymentRejected("crm_settlement_changed", "Подтверждённый расчёт заказа изменился. Нужна сверка.")
            return current

        async def persist(field, value):
            snapshot = deepcopy(order.checkout_snapshot)
            snapshot["settlement_payment"][field] = value
            order.checkout_snapshot = snapshot
            await session.commit()

        attempt = settlement.get("crm_calculation_attempt")
        fields = await read_fields()
        if not verified(fields) and not cached and not attempt:
            if not (fields.get(CF["ms_order_id"]) or fields.get(CF["ms_invoice_id"])):
                # The exporter must establish document ownership before we publish money.
                raise settlement_pending()
            current = await locked_state()
            if current.get("crm_calculation") or current.get("crm_calculation_attempt"):
                raise settlement_pending()
            # A timeout or process restart must never authorize another monetary PATCH.
            attempt = {"marker": marker, "verify_until": datetime.now(timezone.utc).timestamp() + 120}
            await persist("crm_calculation_attempt", attempt)
            update = {CF["order_budget"]: float(gross), CF["cash_due"]: float(cash),
                      CF["balance_spent"]: int(settlement["displayed_spent_rubles"])}
            # Do not overwrite the very link used to prove ownership on the GET.
            if not fields.get(CF["ms_order_id"]):
                update.update({CF["ms_order_id"]: str(oid),
                               CF["ms_order_url"]: f"https://online.moysklad.ru/app/#customerorder/edit?id={oid}"})
            if not fields.get(CF["ms_invoice_id"]):
                update.update({CF["ms_invoice_id"]: str(iid),
                               CF["ms_invoice_url"]: f"https://online.moysklad.ru/app/#invoiceout/edit?id={iid}"})
                if settlement.get("invoice_name"):
                    update[CF["ms_invoice_number"]] = settlement["invoice_name"]
            try:
                await amocrm_client.update_lead_order_fields(lead_id, update, price=price)
            except (HTTPException, httpx.HTTPError, TimeoutError, ValueError) as exc:
                raise settlement_pending() from exc
            fields = await read_fields()
        if not verified(fields):
            # A PATCH acknowledgement can precede amo's visible field updates.
            # Poll through the existing worker/backoff, never reissue the write.
            if (not cached and isinstance(attempt, dict) and attempt.get("marker") == marker
                    and datetime.now(timezone.utc).timestamp() < attempt["verify_until"]):
                raise settlement_pending()
            raise PaymentRejected("crm_settlement_unverified", "Суммы или документы сделки amoCRM не подтверждены. Оплата не создана.")
        if (await locked_state()).get("crm_calculation") == marker:
            return
        # The note is informational. A lost note response must not duplicate the note.
        await persist("crm_calculation", marker)
    elif widget_owned or (order.checkout_snapshot or {}).get("order_export_version"):
        await amocrm_client.update_lead_order_fields(int(order.amocrm_lead_id), {
            CF["order_budget"]: float(settlement["gross_rubles"]),
            CF["cash_due"]: float(settlement["cash_rubles"]),
            CF["balance_spent"]: int(settlement["displayed_spent_rubles"]),
        }, price=price)
        await sync_moysklad_document_links(order, invoice_name=settlement.get("invoice_name"))
    else:
        await amocrm_client.update_lead_price(int(order.amocrm_lead_id), price)
    note = (f"Окончательный расчёт по счёту МойСклад {settlement['invoice_id']}\n"
        f"Заказ {order.order_code} с доставкой: {settlement['gross_rubles']} руб.\n"
        f"Оплата с баланса: {settlement['balance_rubles']} руб.\n"
        f"Целое поле бонусов (округлено вверх): {settlement['displayed_spent_rubles']}\n"
        f"К оплате через платёжный сервис: {settlement['cash_rubles']} руб.")
    if quoted:
        try:
            async with asyncio.timeout(2):
                await amocrm_client.add_lead_note(lead_id, note)
        except Exception:
            log.warning("Unacknowledged settlement note on verified amo lead %s", lead_id, exc_info=True)
        return
    await amocrm_client.add_lead_note(int(order.amocrm_lead_id), note)
    snapshot = deepcopy(order.checkout_snapshot)
    snapshot["settlement_payment"]["crm_calculation"] = marker
    order.checkout_snapshot = snapshot
    await session.commit()

async def ensure_order_has_amocrm_lead(session: AsyncSession, order: Order, *, user: User, single_send: bool = False) -> int:
    if uses_amgroup(order):
        if not order.amocrm_lead_id:
            raise HTTPException(503, "Waiting for amgroup to link the MoySklad order")
        return int(order.amocrm_lead_id)
    promo = customerorder_promo_code(order.checkout_snapshot or {})
    exported = bool(getattr(order, "moysklad_customerorder_id", None))
    if order.amocrm_lead_id:
        if not promo or exported:
            return int(order.amocrm_lead_id)
        existing_lead = await amocrm_client.get_lead(int(order.amocrm_lead_id))
    else:
        existing_lead = await amocrm_client.find_lead_by_order_number(order.order_number)
    if existing_lead is not None:
        fields = {f["field_id"]: [v.get("value") for v in f.get("values") or [] if v.get("value")]
                  for f in existing_lead.get("custom_fields_values") or []}
        changes = {}
        if promo and not exported and not fields.get(CF["ms_order_id"]):
            current = fields.get(CF["promo_code"], [])
            if not current:
                changes[CF["promo_code"]] = promo
            elif current != [promo]:
                raise HTTPException(409, "Промокод в сделке отличается от промокода заказа. Нужна сверка.")
        if explanation := discount_explanation(order):
            current_comment = "\n".join(map(str, fields.get(CF["order_comment"], []))) or order.comment or ""
            if explanation not in current_comment:
                changes[CF["order_comment"]] = "\n".join(filter(None, [current_comment, explanation]))
        if changes:
            await amocrm_client.update_lead_order_fields(int(existing_lead["id"]), changes)
        order.amocrm_lead_id = int(existing_lead["id"])
        await session.flush()
        return int(order.amocrm_lead_id)

    if order.recipient is None: raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Recipient is required")
    lead_name = " ".join(part for part in [order.recipient.name, order.recipient.surname] if part).strip() or f"Заказ #{order.order_number}"
    phone = _normalize_phone(order.recipient.phone) or _normalize_phone(user.phone_number) or order.recipient.phone
    email = (order.recipient.email or user.email or "").strip().lower() or None
    buyer_name = " ".join(filter(None, (getattr(user, "name", None), getattr(user, "surname", None)))).strip()
    buyer_email = (user.email or "").strip().lower() or None
    buyer_phone = _normalize_phone(user.phone_number)
    is_buyer_recipient = bool((buyer_email and buyer_email == email) or (buyer_phone and buyer_phone == phone))
    contact = await amocrm_client.find_or_create_contact(
        lead_name=buyer_name or lead_name,
        phone=buyer_phone or (phone if is_buyer_recipient else None),
        email=buyer_email or (email if is_buyer_recipient else None),
        contact_id=user.contact_id,
    )
    contact_id = contact.get("id") if isinstance(contact, dict) else None
    if contact_id and contact_id != user.contact_id: user.contact_id = int(contact_id)

    address_str = normalize_address_for_cf((order.selected_delivery_payload or {}).get("address")) or order.delivery_string or "Не указан"
    tariff = (
        (order.selected_delivery_payload or {}).get("deliveryMode")
        or ((order.selected_delivery_payload or {}).get("tariff") or {}).get("tariff_name")
        or ((order.selected_delivery_payload or {}).get("tariff") or {}).get("tariff_code")
    )
    order_fields = _checkout_lead_fields(order, address_str)
    note_text = _format_order_for_amocrm(
        order.order_number,
        order.checkout_snapshot or {},
        order.selected_delivery_service,
        tariff,
        order_fields[CF["order_comment"]] or "Не указан",
        order.delivery_total,
        grand_total=order.grand_total,
        order_date=order.created_at,
    )
    if single_send:
        # Retrying an ambiguous CRM POST may create a second deal. Recover it by order number instead.
        await session.scalar(select(Order.id).where(Order.id == order.id).with_for_update())
        await session.refresh(order, attribute_names=["checkout_snapshot", "amocrm_lead_id"])
        if order.amocrm_lead_id:
            return int(order.amocrm_lead_id)
        if (order.checkout_snapshot or {}).get("crm_lead_send_intent"):
            raise HTTPException(503, "Awaiting confirmation of the existing CRM deal")
        order.checkout_snapshot = {**(order.checkout_snapshot or {}), "crm_lead_send_intent": True}
        await session.commit()
    lead = await amocrm_client.create_lead_with_contact_and_note(
        lead_name=lead_name,
        price=int(order.grand_total.quantize(Decimal("1"), rounding=ROUND_HALF_UP)),
        address_str=address_str,
        phone=phone,
        email=email,
        order_number=str(order.order_number),
        delivery_service=order.selected_delivery_service,
        note_text=note_text,
        payment_method=_amocrm_payment_label(order.payment_method),
        status_id=amocrm_client.STATUS_IDS["main"],
        delivery_sum=order.delivery_total,
        contact_id=int(contact_id) if contact_id else None,
        source_tag="заказ с приложения" if (order.checkout_snapshot or {}).get("client_platform") in {"ios", "android"} else None,
        **({"extra_tags": ("Приветственные бонусы приложения",)} if any(
            row.get("source_kind") == "app_welcome" and Decimal(str(row.get("discount_amount") or 0)) > 0
            for row in ((order.checkout_snapshot or {}).get("benefits") or {}).get("applications", [])
        ) else {}),
        order_fields=order_fields,
    )
    order.amocrm_lead_id = int(lead["id"])
    await session.flush()
    return int(order.amocrm_lead_id)

async def _move_lead_to_pending_payment(session: AsyncSession, order: Order, *, qr_invoice_id: str | None = None) -> Order:
    await session.execute(select(Order.id).where(Order.id == order.id).with_for_update())
    await session.refresh(order, attribute_names=["is_paid", "is_canceled", "is_shipped", "payment_status", "status"])
    if order.is_paid or order.is_canceled or order.is_shipped or order.payment_status in {"paid", "refunded"}:
        return order
    qr_changed = False
    if qr_invoice_id:
        await session.refresh(order, attribute_names=["payment_invoice_id", "checkout_snapshot"])
        if str(order.payment_invoice_id or "") != str(qr_invoice_id):
            return order
        snapshot = order.checkout_snapshot or {}
        if snapshot.get("sbp_ready_invoice_id") != str(qr_invoice_id):
            order.checkout_snapshot = {**snapshot, "sbp_ready_invoice_id": str(qr_invoice_id)}
            qr_changed = True
    pending_status_id = amocrm_client.STATUS_IDS.get("pending_payment")
    if uses_amgroup(order):
        if qr_changed:
            from .amgroup_checkout import queue_amgroup_sync
            await queue_amgroup_sync(session, order, f"qr:{qr_invoice_id}")
            if pending_status_id is not None and order.status in {
                amocrm_client.STATUS_WORDS.get(stage) for stage in NEW_ORDER_STATUS_IDS
            }:
                order.status = amocrm_client.STATUS_WORDS[pending_status_id]
            await session.commit()
        return order
    if not order.amocrm_lead_id or pending_status_id is None:
        if qr_changed: await session.commit()
        return order

    pending_patch = _order_state_patch_for_amocrm_status(pending_status_id)
    pending_patch.pop("is_paid", None)
    if _order_has_state_patch(order, pending_patch):
        if qr_changed: await session.commit()
        return order

    previous_status = order.status

    try: await amocrm_client.update_lead_status(int(order.amocrm_lead_id), pending_status_id)
    except Exception:
        log.exception("Failed to update amoCRM lead %s to pending payment status", order.amocrm_lead_id)
        if qr_changed: await session.commit()
        return order

    updated_order = await update_order(session, order, OrderUpdate(**pending_patch), commit=True)
    await send_order_status_change_notification_if_needed(session, previous_status=previous_status, order=updated_order)
    return updated_order


async def _move_lead_to_payment_result_status(session: AsyncSession, order: Order, *, payment_status: str | None) -> Order:
    if (order.is_shipped or order.is_canceled or not order.is_active) and payment_status in {"paid", "hold", "partial", "error"}:
        log.info("Skipping late payment status update for completed order_id=%s payment_status=%s", order.id, payment_status)
        return order
    target_status_id = _payment_status_to_amocrm_status_id(payment_status)
    if not order.amocrm_lead_id or target_status_id is None: return order

    target_patch = _order_state_patch_for_amocrm_status(target_status_id)
    # Financial state is committed by the payment handler before this retryable effect.
    target_patch.pop("is_paid", None)
    if _order_has_state_patch(order, target_patch): return order

    previous_status = order.status

    try: await amocrm_client.update_lead_status(int(order.amocrm_lead_id), target_status_id)
    except Exception:
        log.exception("Failed to update amoCRM lead %s for payment status %s",order.amocrm_lead_id, payment_status)
        raise

    updated_order = await update_order(session, order, OrderUpdate(**target_patch), commit=True)
    await send_order_status_change_notification_if_needed(session, previous_status=previous_status, order=updated_order)
    return updated_order

async def apply_amocrm_status_update(session: AsyncSession, *, order: Order, status_id: int) -> Order:
    from . import manager_payment_reconciliation as manager_payment

    await session.execute(select(Order.id).where(Order.id == order.id).with_for_update())
    await session.refresh(order, attribute_names=["is_paid", "is_canceled", "is_shipped", "payment_status", "payment_provider", "payment_method", "status", "delivery_created_at", "checkout_snapshot", "grand_total", "currency"])
    paid_stage = status_id in amocrm_client.PAID_STATUS_IDS
    if order.payment_status == "refunded" and paid_stage:
        return order
    reconciled = order.is_paid and order.payment_status == "paid" and bool(
        (order.checkout_snapshot or {}).get(manager_payment.RECEIPT))
    if reconciled:
        if not paid_stage:
            if status_id in {amocrm_client.STATUS_IDS["canceled"], amocrm_client.STATUS_IDS["refund_declined"]}:
                await manager_payment.flag_crm_conflict(session, order)
            return order
        stages = [amocrm_client.STATUS_WORDS[stage] for stage in amocrm_client.PAID_STATUS_IDS]
        if order.status in stages and stages.index(amocrm_client.STATUS_WORDS[status_id]) <= stages.index(order.status):
            return order
    direct = direct_zero_checkout(order)
    if paid_stage and not order.is_paid and manager_payment.uses_incoming_signal(order):
        # For the canary, only a verified incoming payment owns manual payment confirmation.
        return order
    if paid_stage and await manager_payment.schedule(session, order, expedite=True):
        # A CRM status wakes the check but cannot itself confirm the payment.
        await session.commit()
        return order
    if (direct or uses_amgroup(order)) and order.payment_method == "sbp" and not order.is_paid and status_id in amocrm_client.PAID_STATUS_IDS:
        # Only the verified gateway receipt may trigger paid/fulfillment effects for a QR.
        return order
    if (status_id in amocrm_client.PAID_STATUS_IDS and direct_balance_checkout(order)
            and order.checkout_snapshot["settlement_payment"].get("status") not in {"ready_for_accounting", "accounted"}):
        return order
    previous_status = order.status
    patch = _order_state_patch_for_amocrm_status(status_id)
    if (order.is_canceled and not patch["is_canceled"] and not order.payment_invoice_id
            and not order.is_paid and order.payment_paid_at is None
            and any(row.get("source_kind") == "app_welcome"
                    for row in ((order.checkout_snapshot or {}).get("benefits") or {}).get("applications", []))):
        raise HTTPException(409, "Приветственные бонусы по отменённому заказу освобождены. Создайте новый заказ.")
    if order.payment_provider in {"intellectmoney", "moysklad_balance"}:
        patch.pop("is_paid", None)
    order = await update_order(session, order, OrderUpdate(**patch), commit=False)

    if (not reconciled and paid_stage and order.delivery_created_at is None
            and (order.is_paid or order.payment_provider not in {"intellectmoney", "moysklad_balance"})):
        try: delivery_patch = await create_delivery_for_order(order)
        except HTTPException as exc:
            if not _is_delivery_data_error(exc): raise
            log.exception(
                "Skipping automatic delivery creation after amoCRM paid status because order data is incomplete order_id=%s order_number=%s delivery_service=%s delivery_payload=%s detail=%s",
                order.id,
                order.order_number,
                order.selected_delivery_service,
                order.selected_delivery_payload,
                exc.detail,
            )
            delivery_patch = {}

        if delivery_patch:
            delivery_patch["delivery_created_at"] = datetime.now(timezone.utc)
            order = await update_order(session, order, OrderUpdate(**delivery_patch), commit=False)

    await session.commit()
    refreshed_order = await get_order_by_id(session, order.id)
    if refreshed_order is None: raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to reload order after amoCRM update")
    if not reconciled and paid_stage:
        await sync_moysklad_customerorder_state(refreshed_order, state_name=MOY_SKLAD_STATE_INVOICE_PAID)
        if not direct:
            await sync_moysklad_invoiceout_state(refreshed_order, state_name=MOY_SKLAD_INVOICEOUT_STATE_PAID)
        await sync_paid_order_referral_to_app_safe(session, order=refreshed_order)
    elif refreshed_order.is_canceled:
        user = await session.get(User, refreshed_order.user_id)
        if user is not None:
            await reverse_order_bonus_safe(session, order=refreshed_order, user=user)
        await sync_paid_order_referral_to_app_safe(session, order=refreshed_order)
    await send_order_status_change_notification_if_needed(session, previous_status=previous_status, order=refreshed_order)
    return refreshed_order
