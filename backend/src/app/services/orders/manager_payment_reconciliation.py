"""Reconcile a manager-collected payment without running SBP accounting again."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import String, cast, func, literal, or_, select
from sqlalchemy.dialects.postgresql import insert

import config
from src.app.services.admin.alerts import raise_admin_alert, resolve_admin_alert
from src.app.services.order_review_copy import manager_payment_copy, rubles
from src.database.models import AdminAuditLog, IntegrationRun, Order, OrderBenefitApplication
from src.database.models.orders.history import STATUS_LABELS_BY_CODE, get_order_status_code
from src.integrations.moysklad.app_invoice import direct_balance_checkout
from src.integrations.moysklad.client import get_moysklad_client
from src.integrations.moysklad.idempotency import build_customerorder_external_code
from src.integrations.moysklad.settlement_checkout import (
    INVOICE_SPENT_ATTRIBUTE, ORDER_SPENT_ATTRIBUTE, SOURCE_KIND, attributes, display_spent_rubles, entity_id, money,
    verify_ruble_currency,
)
from src.normalize import coerce_uuid

from . import manager_delivery, sbp_retries
from .payment_rejection import PaymentRejected

OPERATION = "reconcile_manager_payment"
REVIEW = "manager_payment_reconciliation"
RECEIPT = "external_payment_reconciliation"
KEY_PREFIX = "app:manager-payment:"
MAX_AGE = timedelta(days=30)
UNPAID = ("created", "pending", "error", "hold", "partial")


class _Review(ValueError):
    pass


@dataclass(frozen=True)
class _Evidence:
    invoice_id: UUID
    payment_id: UUID
    amount: Decimal
    paid_at: datetime
    shipped: bool
    delivered: bool


def eligible(order, now):
    if not (order and config.LOYALTY_USE_SETTLEMENT_BALANCE and order.created_at >= now - MAX_AGE
            and not (order.is_paid or order.is_canceled)
            and order.currency == "RUB" and order.payment_status in UNPAID
            and order.payment_method == "sbp" and order.payment_provider == "intellectmoney"
            and order.payment_invoice_id and order.moysklad_customerorder_id and order.amocrm_lead_id
            and order.checkout_snapshot.get("ms_checkout_version") == 2
            and not order.checkout_snapshot.get(RECEIPT)):
        return False
    handoff = manager_delivery.receipt(order)
    return (handoff.get("state") == "confirmed" and handoff.get("reason") == "payment_reconciliation"
            and handoff.get("original_method") == "sbp" and handoff.get("lead") == str(order.amocrm_lead_id)
            and handoff.get("ms_order") == str(order.moysklad_customerorder_id))


def _queue(ids, now, *, expedite=False):
    query = insert(IntegrationRun).values([{
        "provider": "app", "operation": OPERATION, "target_type": "order", "target_id": str(order_id),
        "idempotency_key": f"{KEY_PREFIX}{order_id}", "status": "queued", "next_attempt_at": now,
        "max_attempts": 500, "input_json": {},
    } for order_id in ids])
    if expedite:
        return query.on_conflict_do_update(
            index_elements=[IntegrationRun.idempotency_key], set_={"next_attempt_at": now},
            where=(IntegrationRun.status.in_(("queued", "retrying")) & (IntegrationRun.next_attempt_at > now)),
        )
    return query.on_conflict_do_nothing(index_elements=[IntegrationRun.idempotency_key])


async def schedule(db, order, *, expedite=False):
    now = datetime.now(timezone.utc)
    if not eligible(order, now):
        return False
    await db.execute(_queue([order.id], now, expedite=expedite))
    return True


async def discover(db, *, limit=20):
    if not config.LOYALTY_USE_SETTLEMENT_BALANCE:
        return
    now = datetime.now(timezone.utc)
    handoff = Order.checkout_snapshot["manager_delivery"]
    existing = select(IntegrationRun.id).where(
        IntegrationRun.idempotency_key == literal(KEY_PREFIX) + cast(Order.id, String),
    ).exists()
    ids = (await db.scalars(select(Order.id).where(
        Order.created_at >= now - MAX_AGE, Order.is_paid.is_(False), Order.is_canceled.is_(False),
        Order.currency == "RUB", Order.payment_method == "sbp", Order.payment_provider == "intellectmoney",
        Order.payment_status.in_(UNPAID), Order.payment_invoice_id.is_not(None),
        Order.moysklad_customerorder_id.is_not(None), Order.amocrm_lead_id.is_not(None),
        Order.checkout_snapshot["ms_checkout_version"].astext == "2",
        handoff["state"].astext == "confirmed", handoff["reason"].astext == "payment_reconciliation",
        handoff["original_method"].astext == "sbp",
        handoff["lead"].astext == cast(Order.amocrm_lead_id, String),
        handoff["ms_order"].astext == cast(Order.moysklad_customerorder_id, String),
        ~Order.checkout_snapshot.has_key(RECEIPT), ~existing,
    ).order_by(Order.id).limit(limit))).all()
    if ids:
        await db.execute(_queue(ids, now))
    await db.commit()


def next_poll(now, started_at):
    elapsed = now - started_at
    return now + timedelta(minutes=5 if elapsed < timedelta(hours=1)
                           else 30 if elapsed < timedelta(days=1) else 120)


def _valid_doc(doc, doc_id, agent, org):
    return (entity_id(doc) == doc_id and doc.get("applicable") is True and not doc.get("deleted")
            and entity_id(doc.get("agent")) == agent and entity_id(doc.get("organization")) == org
            and (doc.get("state") or {}).get("stateType") != "Unsuccessful")


async def _moysklad_payment(client, order, terms):
    identity = order.checkout_snapshot.get("moysklad_document_identity") or {}
    agent, org = (coerce_uuid(identity.get(x)) for x in ("counterparty_id", "organization_id"))
    oid = order.moysklad_customerorder_id
    remote = await client.get_customer_order(oid)
    if not remote:
        raise _Review("Связанный заказ МойСклада не найден.")
    paid = money(remote.get("payedSum"))
    if not paid:
        return None
    if (not agent or not org or not _valid_doc(remote, oid, agent, org)
            or remote.get("externalCode") != build_customerorder_external_code(order_id=order.id)):
        raise _Review("Контрагент, организация или ID заказа в МойСкладе не совпадают.")
    invoices = remote.get("invoicesOut") or []
    iid = entity_id(invoices[0]) if len(invoices) == 1 else None
    if not iid or order.moysklad_invoiceout_id not in (None, iid):
        if not invoices:
            raise _Review("У заказа нет связанного счёта в МойСкладе. Проверьте связанные документы.")
        if len(invoices) > 1:
            raise _Review("У заказа несколько счетов в МойСкладе. Проверьте, к какому привязан платёж.")
        raise _Review("У заказа не найден один однозначно связанный счёт МойСклада.")
    invoice = await client.get_invoiceout(iid) or {}
    if not _valid_doc(invoice, iid, agent, org) or entity_id(invoice.get("customerOrder")) != oid:
        raise _Review("Счёт МойСклада не принадлежит этому заказу, организации или контрагенту.")

    gross = money(remote.get("sum"))
    expected = money(terms["gross_rubles"] if terms else order.grand_total)
    issues = []
    if gross != expected * 100:
        issues.append(f"Сумма заказа МойСклада {gross / 100:.2f} ₽ отличается от суммы приложения до списания {expected:.2f} ₽.")
    if any(money(attributes(doc).get(attr) or 0) for doc, attr in (
        (remote, ORDER_SPENT_ATTRIBUTE), (invoice, INVOICE_SPENT_ATTRIBUTE),
    )):
        issues.append("На документах отмечено списание бонусов. Сверьте баланс, не списывая его повторно.")
    if issues:
        raise _Review(" ".join(issues))
    if not paid == gross == money(invoice.get("sum")) == money(invoice.get("payedSum")):
        raise _Review(f"Суммы заказа, счёта и оплаты не совпадают. Заказ: {rubles(gross / 100)}, "
                      f"счёт: {rubles(money(invoice.get('sum')) / 100)}, получено: {rubles(paid / 100)}. "
                      "Проверьте, сколько денег поступило, прежде чем просить доплату.")

    links = invoice.get("payments") or []
    pid = entity_id(links[0]) if len(links) == 1 else None
    if (not pid or (links[0].get("meta") or {}).get("type") != "paymentin"
            or any(entity_id(ref) != pid for ref in remote.get("payments") or [])):
        raise _Review("Не удалось подтвердить единственный входящий платёж по этому счёту.")
    payment = await client._get_entity_by_id("paymentin", pid) or {}
    operations = payment.get("operations") or []
    valid_payment = _valid_doc(payment, pid, agent, org)
    if ((entity_id(payment) == pid and payment.get("applicable") is False)
            or (valid_payment and (payment.get("state") or {}).get("name") != "Оплата")):
        raise _Review("Входящий платёж в МойСкладе ещё не проведён. "
                      "Проверьте поступление денег. Не просите клиента платить снова.")
    if valid_payment and len(operations) == 1 and entity_id(operations[0]) not in (None, iid):
        raise _Review("Платёж связан с другим счётом в МойСкладе. "
                      "Откройте платёж и проверьте, к какому заказу относятся деньги.")
    if (not valid_payment
            or money(payment.get("sum")) != paid or len(operations) != 1
            or entity_id(operations[0]) != iid or money(operations[0].get("linkedSum")) != paid):
        raise _Review("Входящий платёж не проведён или не совпадает со счётом и суммой заказа.")
    ruble = await verify_ruble_currency(client, remote)
    if any(entity_id((doc.get("rate") or {}).get("currency")) != ruble for doc in (invoice, payment)):
        raise _Review("Валюта счёта или входящего платежа отличается от валюты заказа.")
    moment = datetime.fromisoformat(payment["moment"])
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=config.UFA_TZ)
    if not order.created_at <= moment + timedelta(minutes=1) <= datetime.now(timezone.utc) + timedelta(minutes=2):
        raise _Review("Дата платежа не совпадает с периодом заказа.")
    state = (remote.get("state") or {}).get("name")
    shipped = state in {"Груз отправлен", "Груз доставлен / Успех"} and money(remote.get("shippedSum", 0)) == gross
    return _Evidence(iid, pid, paid / 100, moment, shipped, shipped and state == "Груз доставлен / Успех")


async def _original_bank_invoice(order):
    from . import payments

    if not payments.intellectmoney.shop_id:
        raise HTTPException(503, "Не настроена проверка исходного счёта СБП.")
    try:
        invoice = await payments._verify_provider_purchase(order, order.payment_invoice_id)
    except PaymentRejected as exc:
        raise _Review("Не удалось подтвердить принадлежность старого счёта СБП.") from exc
    left = invoice.get("LeftToPayAmount") or {}
    if (order.payment_status in {"hold", "partial"}
            or invoice.get("State") not in {"Created", "Canceled", "Cancelled"}
            or invoice.get("InvoiceRefundsData") != [] or left.get("Currency") not in {"RUB", "RUR"}
            or money(left.get("Amount")) != order.grand_total):
        raise _Review("Старый счёт СБП не подтверждён как полностью неоплаченный. Проверьте возврат или двойную оплату.")
    return invoice


async def _balance_to_release(db, order, terms):
    rows = (await db.scalars(select(OrderBenefitApplication).where(
        OrderBenefitApplication.order_id == order.id, OrderBenefitApplication.source_kind == SOURCE_KIND,
    ).with_for_update())).all()
    settle = order.checkout_snapshot.get("settlement_payment") or {}
    if not terms and not money(settle.get("balance_rubles") or 0) and not any(
        row.discount_amount or row.benefit_units or row.external_reference for row in rows
    ):
        return None
    row = rows[0] if len(rows) == 1 else None
    if (not terms or not row or row.status != "sbp_reserved" or row.external_reference
            or row.source_external_id != terms["buyer_id"] or row.calculation_snapshot.get("sbp_terms") != terms
            or row.calculation_snapshot.get("verified_customerorder_id") != str(order.moysklad_customerorder_id)
            or row.discount_amount != money(terms["spend_rubles"]) or settle.get("status") != "reserved"
            or row.benefit_units != display_spent_rubles(terms["spend_rubles"])
            or money(settle.get("balance_rubles")) != row.discount_amount
            or money(settle.get("cash_rubles")) != order.grand_total):
        raise _Review("Состояние местного резерва бонусов требует ручной сверки.")
    return row


async def _review(db, order, detail):
    title, message = manager_payment_copy(detail)
    await raise_admin_alert(db, severity="error", source="moysklad", code=REVIEW,
        title_ru=title[:240], title_en="Review payment collected by a manager", message=message,
        fingerprint=f"{KEY_PREFIX}review:{order.id}", entity_type="order", entity_id=order.id,
        path=f"/sales/orders/{order.id}")
    await db.commit()
    return {"manager_review": True}


async def flag_crm_conflict(db, order):
    await _review(db, order, "amoCRM прислала отмену или возврат по уже подтверждённой оплате. Сверьте входящий платёж.")


async def reconcile(db, order_id):
    order = await db.get(Order, order_id)
    if not eligible(order, datetime.now(timezone.utc)):
        return {"skipped": "ineligible_or_already_paid"}
    stamp = order.updated_at
    await db.commit()
    try:
        terms = direct_balance_checkout(order)
        evidence = await _moysklad_payment(get_moysklad_client(), order, terms)
        if evidence is None:
            return {"waiting_for_payment": True}
        bank = await _original_bank_invoice(order)
        problem = None
    except _Review as exc:
        problem = str(exc)
    except (KeyError, TypeError, ValueError):
        problem = "В документах оплаты или резерва нет всех необходимых данных."
    except HTTPException as exc:
        if exc.status_code != 409:
            raise
        problem = "Не удалось подтвердить зафиксированные условия оплаты или резерва."

    # A bank callback or a manual correction may have won while the APIs were queried.
    order = await db.get(Order, order_id, populate_existing=True, with_for_update=True)
    if not eligible(order, datetime.now(timezone.utc)):
        return {"skipped": "ineligible_or_already_paid"}
    if order.updated_at != stamp:
        return {"waiting_for_payment": True}
    if problem:
        return await _review(db, order, problem)
    await db.execute(select(func.pg_advisory_xact_lock(
        func.hashtextextended(f"manager-payment:{evidence.payment_id}", 0),
    )))
    if await db.scalar(select(Order.id).where(Order.id != order.id, or_(
        Order.moysklad_customerorder_id == order.moysklad_customerorder_id,
        Order.moysklad_invoiceout_id == evidence.invoice_id,
        Order.checkout_snapshot[RECEIPT]["moysklad_payment_id"].astext == str(evidence.payment_id),
    )).limit(1)):
        return await _review(db, order, "Платёж, счёт или заказ МойСклада уже привязан к другому заказу приложения.")
    try:
        reserve = await _balance_to_release(db, order, terms)
    except (ValueError, TypeError, KeyError):
        return await _review(db, order, "Состояние местного резерва бонусов требует ручной сверки.")

    _accept(db, order, evidence, bank, reserve)
    await resolve_admin_alert(db, fingerprint=f"sbp-retry-handoff:{order.id}")
    await resolve_admin_alert(db, fingerprint=f"{KEY_PREFIX}review:{order.id}")
    await db.commit()
    return {"order_id": order.id, "paid": True}


def _accept(db, order, evidence, bank, reserve):
    snap = dict(order.checkout_snapshot)
    old_invoice = str(order.payment_invoice_id)
    old_status = order.payment_status
    old_amount = str(order.grand_total)
    record = {
        "source": "moysklad_incoming_payment", "moysklad_invoice_id": str(evidence.invoice_id),
        "moysklad_payment_id": str(evidence.payment_id), "paid_rubles": str(evidence.amount),
        "paid_at": evidence.paid_at.isoformat(), "reconciled_at": datetime.now(timezone.utc).isoformat(),
        "original_bank_invoice": old_invoice, "original_bank_invoice_state": bank["State"],
        "local_balance_released_rubles": str(reserve.discount_amount) if reserve else "0.00",
    }
    for key in ("direct_balance_checkout", "direct_zero_checkout"):
        if key in snap:
            record[f"original_{key}"] = snap.pop(key)
    if "settlement_payment" in snap:
        settlement = snap["settlement_payment"]
        record["original_settlement"] = settlement
        snap["settlement_payment"] = {**settlement, "status": "confirmed", "balance_rubles": "0.00",
            "gross_rubles": str(evidence.amount), "cash_rubles": str(evidence.amount), "displayed_spent_rubles": 0,
            "invoice_id": str(evidence.invoice_id)}
        snap["settlement_payment"].pop("quoted_cash_rubles", None)
    tracking = sbp_retries.tracking(order)
    history = [*tracking.get("history", []), {"invoice_id": old_invoice, "reference": str(bank["OrderId"])}]
    snap[sbp_retries.KEY] = {**tracking, "history": history, "qr_invoice": None}
    order.checkout_snapshot = {**snap, RECEIPT: record}
    if reserve:
        reserve.status = "sbp_released"
    previous_stage = get_order_status_code(order)
    if evidence.delivered and previous_stage != "completed":
        order.status = STATUS_LABELS_BY_CODE["delivered"][0]
    elif previous_stage not in {"packaged", "sent", "delivered", "completed"}:
        order.status = STATUS_LABELS_BY_CODE["sent" if evidence.shipped else "paid"][0]
    order.is_shipped = order.is_shipped or evidence.shipped
    order.is_paid = True
    order.payment_status, order.payment_error, order.payment_paid_at = "paid", "", evidence.paid_at
    order.payment_method, order.payment_provider, order.payment_invoice_id = "later", "manager", None
    order.moysklad_invoiceout_id, order.grand_total = evidence.invoice_id, evidence.amount
    db.add(AdminAuditLog(action="order.manager_payment.reconciled", entity_type="order", entity_id=str(order.id),
        before_json={"payment_status": old_status, "grand_total": old_amount, "bank_invoice": old_invoice},
        after_json={"payment_status": "paid", "grand_total": str(evidence.amount)},
        context_json={"invoice_id": str(evidence.invoice_id), "payment_id": str(evidence.payment_id),
                      "balance_released": record["local_balance_released_rubles"]}))
