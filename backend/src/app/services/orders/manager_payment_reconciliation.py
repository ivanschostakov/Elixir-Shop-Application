"""Reconcile a manager-collected payment without running SBP accounting again."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy import String, cast, func, literal, or_, select
from sqlalchemy.dialects.postgresql import insert

import config
from src.app.services.admin.alerts import raise_admin_alert, resolve_admin_alert
from src.app.services.order_review_copy import manager_payment_copy, rubles
from src.database.models import AdminAuditLog, IntegrationRun, Order, OrderBenefitApplication
from src.database.models.orders.history import STATUS_LABELS_BY_CODE, get_order_status_code
from src.integrations.moysklad.app_invoice import direct_balance_checkout
from src.integrations.moysklad.amgroup import uses_amgroup
from src.integrations.moysklad.client import get_moysklad_client
from src.integrations.moysklad.idempotency import build_customerorder_external_code
from src.integrations.moysklad.settlement_checkout import (
    INVOICE_SPENT_ATTRIBUTE, ORDER_SPENT_ATTRIBUTE, SOURCE_KIND, attributes, display_spent_rubles, entity_id, money,
    order_settlement, verify_ruble_currency,
)
from src.integrations.moysklad.webhook_settings import webhook_account
from src.normalize import coerce_uuid

from . import manager_delivery, sbp_retries
from .company_order_payment import manager_payment_ready
from .manual_review import WAITING_RECEIPT
from .payment_rejection import PaymentRejected

OPERATION = "reconcile_manager_payment"
REVIEW = "manager_payment_reconciliation"
RECEIPT = "external_payment_reconciliation"
KEY_PREFIX = "app:manager-payment:"
MAX_AGE = timedelta(days=30)
UNPAID = ("created", "pending", "error", "hold", "partial")
MOSCOW = ZoneInfo("Europe/Moscow")


class _Review(ValueError):
    pass


@dataclass(frozen=True)
class _Evidence:
    invoice_id: UUID | None
    payment_id: UUID
    amount: Decimal
    paid_at: datetime
    shipped: bool
    delivered: bool
    spent: Decimal = Decimal("0.00")


@dataclass(frozen=True)
class VerifiedDashboardCancellation:
    """Operator verified the canceled invoice and its only canceled operation in the provider dashboard."""
    invoice_id: str
    canceled_operation_id: str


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


def native_amgroup_order(order):
    return bool(order and uses_amgroup(order) and
                (order.checkout_snapshot or {}).get("client_platform") in {"ios", "android"})


def uses_incoming_signal(order):
    return _payment_canary(order) or _rollout_managed(order)


def _rollout_enabled():
    return (config.ORDER_SYNC_MS_PAYMENT_MODE == "apply" and config.ORDER_SYNC_MS_PAYMENT_ALL_ENABLED
            and webhook_account() is not None)


def _payment_canary(order):
    codes = _payment_canary_codes()
    return bool(codes and native_amgroup_order(order) and order.order_code in codes)


def _payment_canary_codes():
    if config.ORDER_SYNC_MS_PAYMENT_MODE == "apply" and webhook_account() and not _rollout_enabled():
        return config.ORDER_SYNC_MS_PAYMENT_CANARY_CODES
    return ()


def _rollout_managed(order):
    if not _rollout_enabled() or not native_amgroup_order(order):
        return False
    if manager_payment_ready(order) and order.moysklad_customerorder_id and order.amocrm_lead_id:
        return True
    handoff = manager_delivery.receipt(order)
    if (order.checkout_snapshot.get("ms_checkout_version") != 2 or handoff.get("state") != "confirmed"
            or not order.amocrm_lead_id or not order.moysklad_customerorder_id
            or handoff.get("lead") != str(order.amocrm_lead_id)
            or handoff.get("ms_order") != str(order.moysklad_customerorder_id)):
        return False
    if order.payment_method == "later" and order.payment_provider == "manager":
        return handoff.get("verified") is True and handoff.get("reason") in {"selected_manager", "qr_timeout"}
    return (order.payment_method == "sbp" and order.payment_provider == "intellectmoney"
            and handoff.get("reason") == "payment_reconciliation" and handoff.get("original_method") == "sbp")


def _trigger_allowed(order, expected_payment_id):
    return uses_incoming_signal(order) if expected_payment_id is not None else not _payment_canary(order)


def _eligible_for_trigger(order, now, expected_payment_id):
    accepts = eligible_from_payment if expected_payment_id is not None or _rollout_managed(order) else eligible
    return accepts(order, now)


def eligible_from_payment(order, now):
    if not native_amgroup_order(order):
        return False
    if eligible(order, now):
        return True
    if (not config.LOYALTY_USE_SETTLEMENT_BALANCE or order.created_at < now - MAX_AGE
            or order.is_canceled or order.is_paid or order.currency != "RUB" or order.payment_status not in UNPAID
            or order.payment_method != "later" or order.payment_provider != "manager" or order.payment_invoice_id
            or not order.moysklad_customerorder_id or not order.amocrm_lead_id
            or order.checkout_snapshot.get("ms_checkout_version") != 2
            or order.checkout_snapshot.get(RECEIPT)):
        return False
    if manager_payment_ready(order):
        return True  # The previous chargeable invoice was verified closed before repricing.
    if sbp_retries.tracking(order).get("history"):
        return False
    handoff = manager_delivery.receipt(order)
    return (handoff.get("state") == "confirmed" and handoff.get("verified") is True
            and handoff.get("reason") in {"selected_manager", "qr_timeout"}
            and handoff.get("lead") == str(order.amocrm_lead_id)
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
    if not _trigger_allowed(order, None) or not _eligible_for_trigger(order, now, None):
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
    managed_codes = _payment_canary_codes()
    extra = [(Order.order_code.in_(managed_codes)
              & (Order.checkout_snapshot["crm_order_owner"].astext == "amgroup")
              & Order.checkout_snapshot["client_platform"].astext.in_(("ios", "android"))).is_not(True)] if managed_codes else []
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
        ~Order.checkout_snapshot.has_key(RECEIPT), ~existing, *extra,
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


def _unconfirmed_manager_quote(order, agent):
    settlement = order_settlement(order) or {}
    if (order.payment_provider != "manager" or order.payment_invoice_id
            or settlement.get("status") != "awaiting_invoice"
            or coerce_uuid(settlement.get("counterparty_id")) != agent):
        return None
    quoted_cash = money(settlement["quoted_cash_rubles"])
    gross = money(settlement["gross_rubles"])
    balance = money(settlement["maximum_balance_rubles"])
    if quoted_cash != order.grand_total or quoted_cash + balance != gross:
        raise _Review("Не удалось подтвердить зафиксированные условия оплаты или резерва.")
    return gross, quoted_cash, balance


async def _moysklad_payment(client, order, terms, *, allow_mixed=False, expected_payment_id=None, discover_direct=False):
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
    order_payments = remote.get("payments") or []
    candidate_payment = None
    direct = False
    candidate = expected_payment_id
    if candidate is None and discover_direct and len(order_payments) == 1:
        ref = order_payments[0]
        if (ref.get("meta") or {}).get("type") == "paymentin":
            candidate = entity_id(ref)
    if candidate and any(entity_id(p) == candidate for p in order_payments):
        candidate_payment = await client.get_paymentin(candidate) or {}
        operations = candidate_payment.get("operations") or []
        direct = (len(operations) == 1 and (operations[0].get("meta") or {}).get("type") == "customerorder"
                  and entity_id(operations[0]) == oid)
    invoice = {}
    iid = None
    if not direct:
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
    quote = _unconfirmed_manager_quote(order, agent) if terms is None else None
    if quote:
        expected, quoted_cash, balance = quote
        if balance > 0 and gross == expected * 100:
            raise _Review("Оплата с балансом ещё не сверена. При оформлении к оплате деньгами было "
                          f"{rubles(quoted_cash)}, на баланс приходилось {rubles(balance)}. "
                          f"В МойСкладе по заказу отражено {rubles(paid / 100)}. "
                          "Проверьте фактическое поступление и списание с баланса.")
    else:
        expected = money(terms["gross_rubles"] if terms else order.grand_total)
    issues = []
    if gross != expected * 100:
        issues.append(f"Сумма заказа МойСклада {gross / 100:.2f} ₽ отличается от суммы приложения до списания {expected:.2f} ₽.")
    spend_fields = (attributes(remote).get(ORDER_SPENT_ATTRIBUTE), attributes(invoice).get(INVOICE_SPENT_ATTRIBUTE))
    spent = Decimal("0.00")
    if any(money(v if v not in (None, "") else 0) for v in spend_fields):
        if allow_mixed and terms and not direct:
            spent = money(terms["spend_rubles"])
        shown = display_spent_rubles(spent)
        if (not spent or not terms or coerce_uuid(terms["buyer_id"]) != agent
                or money(terms["cash_rubles"]) != order.grand_total
                or money(terms["cash_rubles"]) + spent != expected
                or any(type(v) not in (int, float, Decimal) or money(v) != shown for v in spend_fields)):
            issues.append("На документах отмечено списание бонусов. Сверьте баланс, не списывая его повторно.")
    if issues:
        raise _Review(" ".join(issues))
    required_cash = gross - spent * 100
    if direct and paid != required_cash:
        raise _Review(f"По заказу подтверждено {rubles(paid / 100)}, а к оплате {rubles(required_cash / 100)}. "
                      "Проверьте остаток, прежде чем запрашивать доплату.")
    if not direct and (paid != required_cash or money(invoice.get("sum")) not in {gross, required_cash}):
        raise _Review(f"Суммы заказа, счёта и оплаты не совпадают. Заказ: {rubles(gross / 100)}, "
                      f"счёт: {rubles(money(invoice.get('sum')) / 100)}, получено: {rubles(paid / 100)}. "
                      "Проверьте, сколько денег поступило, прежде чем просить доплату.")
    if not direct and (paid_on_invoice := money(invoice.get("payedSum"))) != paid:
        raise _Review(f"МойСклад показывает {rubles(paid / 100)} по заказу и {rubles(paid_on_invoice / 100)} по счёту. "
                      "Проверьте, к какому документу привязан платёж. Повторную оплату не запрашивайте.")

    links = (remote if direct else invoice).get("payments") or []
    pid = entity_id(links[0]) if len(links) == 1 else None
    if (not pid or (links[0].get("meta") or {}).get("type") != "paymentin"
            or any(entity_id(ref) != pid for ref in order_payments)
            or (expected_payment_id and pid != expected_payment_id)):
        raise _Review("Не удалось подтвердить единственный входящий платёж по этому документу.")
    if "linkedSum" in links[0] and money(links[0]["linkedSum"]) != paid:
        raise _Review("Сумма входящего платежа, привязанная к счёту, не совпадает с полученной оплатой.")
    payment = candidate_payment if pid == candidate and candidate_payment is not None else await client.get_paymentin(pid) or {}
    operations = payment.get("operations") or []
    valid_payment = _valid_doc(payment, pid, agent, org)
    if ((entity_id(payment) == pid and payment.get("applicable") is False)
            or (valid_payment and (payment.get("state") or {}).get("name") != "Оплата")):
        raise _Review("Входящий платёж в МойСкладе ещё не проведён. "
                      "Проверьте поступление денег. Не просите клиента платить снова.")
    basis_id = oid if direct else iid
    basis_type = "customerorder" if direct else "invoiceout"
    if valid_payment and len(operations) == 1 and entity_id(operations[0]) not in (None, basis_id):
        raise _Review("Платёж связан с другим счётом или заказом в МойСкладе. "
                      "Откройте платёж и проверьте, к какому заказу относятся деньги.")
    if (not valid_payment
            or money(payment.get("sum")) != paid or len(operations) != 1
            or entity_id(operations[0]) != basis_id or (operations[0].get("meta") or {}).get("type") != basis_type
            or money(operations[0].get("linkedSum")) != paid):
        raise _Review("Входящий платёж не проведён или не совпадает со счётом и суммой заказа.")
    ruble = await verify_ruble_currency(client, remote)
    if any(entity_id((doc.get("rate") or {}).get("currency")) != ruble
           for doc in ((payment,) if direct else (invoice, payment))):
        raise _Review("Валюта счёта или входящего платежа отличается от валюты заказа.")
    moment = datetime.fromisoformat(payment["moment"])
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=MOSCOW)
    if not order.created_at <= moment + timedelta(minutes=1) <= datetime.now(timezone.utc) + timedelta(minutes=2):
        raise _Review("Дата платежа не совпадает с периодом заказа.")
    state = (remote.get("state") or {}).get("name")
    shipped = state in {"Груз отправлен", "Груз доставлен / Успех"} and money(remote.get("shippedSum", 0)) == gross
    return _Evidence(iid, pid, money(paid / 100), moment, shipped,
                     shipped and state == "Груз доставлен / Успех", spent)


async def _original_bank_invoice(order, *, dashboard_cancellation=None):
    from . import payments

    if not payments.intellectmoney.shop_id:
        raise HTTPException(503, "Не настроена проверка исходного счёта СБП.")
    try:
        invoice = await payments._verify_provider_purchase(order, order.payment_invoice_id)
    except PaymentRejected as exc:
        raise _Review("Не удалось подтвердить принадлежность старого счёта СБП.") from exc
    left = invoice.get("LeftToPayAmount") or {}
    if dashboard_cancellation is not None:
        if (dashboard_cancellation.invoice_id == str(order.payment_invoice_id)
                and dashboard_cancellation.canceled_operation_id.isascii()
                and dashboard_cancellation.canceled_operation_id.isdecimal()
                and invoice.get("State") == "Refund" and invoice.get("InvoiceRefundsData") == []
                and (invoice.get("PayerAmount") or {}).get("Amount") is None
                and left.get("Currency") in {"RUB", "RUR"} and money(left.get("Amount")) == 0
                and order.payment_status not in {"hold", "partial"}):
            return invoice
        raise _Review("Ручное подтверждение отмены не совпадает с данными исходного счёта СБП.")
    if (order.payment_status in {"hold", "partial"}
            or invoice.get("State") not in {"Created", "Canceled", "Cancelled"}
            or invoice.get("InvoiceRefundsData") != [] or left.get("Currency") not in {"RUB", "RUR"}
            or money(left.get("Amount")) != order.grand_total):
        raise _Review("Старый счёт СБП не подтверждён как полностью неоплаченный. Проверьте возврат или двойную оплату.")
    return invoice


def _old_qr_closed(order, bank):
    return sbp_retries._closed_without_payment(bank, sbp_retries.tracking(order),
                                              str(order.payment_invoice_id), order.grand_total)


def _mixed_enabled(order):
    return (config.ORDER_SYNC_MIXED_MANAGER_ENABLED
            and order.checkout_snapshot.get("client_platform") in {"ios", "android"}
            and order.checkout_snapshot.get("crm_order_owner") == "amgroup")


async def inspect_manager_payment(client, order, *, expected_payment_id=None):
    """Read-only preview. Never posts a payment, releases a reserve or closes a QR."""
    accepts = eligible_from_payment if expected_payment_id else eligible
    if not accepts(order, datetime.now(timezone.utc)):
        return {"outcome": "not_eligible"}
    try:
        terms = direct_balance_checkout(order)
        evidence = await _moysklad_payment(client, order, terms, allow_mixed=True,
                                           expected_payment_id=expected_payment_id)
        if evidence is None:
            return {"outcome": "waiting_for_payment"}
        if expected_payment_id is not None and expected_payment_id != evidence.payment_id:
            return {"outcome": "another_payment_on_invoice"}
        bank = await _original_bank_invoice(order) if order.payment_invoice_id else None
    except _Review as exc:
        return {"outcome": "review", "reason": str(exc)}
    except (KeyError, TypeError, ValueError):
        return {"outcome": "review", "reason": "incomplete_payment_evidence"}
    return {
        "outcome": "verified_documents" if bank is None or _old_qr_closed(order, bank) else "old_qr_not_closed",
        "cash_rubles": str(evidence.amount), "balance_rubles": str(evidence.spent),
        "shipped": evidence.shipped, "delivered": evidence.delivered,
    }


async def _balance_to_release(db, order, terms, *, verified_closed_mixed_payment=False):
    rows = (await db.scalars(select(OrderBenefitApplication).where(
        OrderBenefitApplication.order_id == order.id, OrderBenefitApplication.source_kind == SOURCE_KIND,
    ).with_for_update())).all()
    settle = order.checkout_snapshot.get("settlement_payment") or {}
    if not terms and not money(settle.get("balance_rubles") or 0) and not any(
        row.discount_amount or row.benefit_units or row.external_reference for row in rows
    ):
        return None
    row = rows[0] if len(rows) == 1 else None
    active_reservation = row and row.status == "sbp_reserved" and settle.get("status") == "reserved"
    # A cancel webhook may release the local lock after MoySklad has already
    # accounted for the mixed payment. This does not credit the remote balance.
    released_by_this_qr = (verified_closed_mixed_payment and row and row.status == "sbp_released"
                           and settle.get("status") == "released" and order.payment_invoice_id
                           and row.calculation_snapshot.get("bank_invoice_id") == str(order.payment_invoice_id))
    if (not terms or not row or not (active_reservation or released_by_this_qr) or row.external_reference
            or row.source_external_id != terms["buyer_id"] or row.calculation_snapshot.get("sbp_terms") != terms
            or row.calculation_snapshot.get("verified_customerorder_id") != str(order.moysklad_customerorder_id)
            or row.discount_amount != money(terms["spend_rubles"])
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


async def reconcile(db, order_id, *, expected_payment_id=None, dashboard_cancellation=None):
    order = await db.get(Order, order_id)
    if order is not None and not _trigger_allowed(order, expected_payment_id):
        return {"skipped": "wrong_payment_trigger"}
    if not _eligible_for_trigger(order, datetime.now(timezone.utc), expected_payment_id):
        return {"skipped": "ineligible_or_already_paid"}
    if dashboard_cancellation is not None and not order.payment_invoice_id:
        return {"skipped": "no_original_qr_for_verified_cancellation"}
    stamp = order.updated_at
    await db.commit()
    waiting_for_qr_close = False
    rollout = _rollout_managed(order)
    try:
        terms = direct_balance_checkout(order)
        evidence = await _moysklad_payment(get_moysklad_client(), order, terms, allow_mixed=_mixed_enabled(order),
                                           expected_payment_id=expected_payment_id, discover_direct=rollout)
        if evidence is None:
            return {"waiting_for_payment": True}
        bank = await _original_bank_invoice(order, dashboard_cancellation=dashboard_cancellation) if order.payment_invoice_id else None
        waiting_for_qr_close = bool(bank is not None and (expected_payment_id or evidence.spent or rollout)
                                    and not (dashboard_cancellation or _old_qr_closed(order, bank)))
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
    if (not _trigger_allowed(order, expected_payment_id)
            or not _eligible_for_trigger(order, datetime.now(timezone.utc), expected_payment_id)):
        return {"skipped": "ineligible_or_already_paid"}
    if order.updated_at != stamp:
        return {"waiting_for_payment": True}
    if problem:
        return await _review(db, order, problem)
    await db.execute(select(func.pg_advisory_xact_lock(
        func.hashtextextended(f"manager-payment:{evidence.payment_id}", 0),
    )))
    duplicate_checks = [
        Order.moysklad_customerorder_id == order.moysklad_customerorder_id,
        Order.checkout_snapshot[RECEIPT]["moysklad_payment_id"].astext == str(evidence.payment_id),
    ]
    if evidence.invoice_id:
        duplicate_checks.append(Order.moysklad_invoiceout_id == evidence.invoice_id)
    if await db.scalar(select(Order.id).where(Order.id != order.id, or_(*duplicate_checks)).limit(1)):
        return await _review(db, order, "Платёж, счёт или заказ МойСклада уже привязан к другому заказу приложения.")
    try:
        reserve = await _balance_to_release(db, order, terms, verified_closed_mixed_payment=bool(
            evidence.spent and bank is not None and not waiting_for_qr_close,
        ))
        if evidence.spent and (reserve is None or reserve.discount_amount != evidence.spent):
            raise _Review("Подтверждённое списание не совпадает с резервом этого заказа.")
    except (ValueError, TypeError, KeyError):
        return await _review(db, order, "Состояние местного резерва бонусов требует ручной сверки.")

    if waiting_for_qr_close:
        order.checkout_snapshot = {**order.checkout_snapshot, WAITING_RECEIPT: {
            "bank_invoice": str(order.payment_invoice_id), "payment_id": str(evidence.payment_id),
            "cash_rubles": str(evidence.amount), "spent_rubles": str(evidence.spent),
        }}
        result = await _review(db, order, "Оплата в МойСкладе подтверждена, но старый QR ещё не закрыт. Не принимайте повторную оплату.")
        return {**result, "waiting_for_qr_close": True, "waiting_for_payment": True}

    _accept(db, order, evidence, bank, reserve, dashboard_cancellation=dashboard_cancellation)
    if expected_payment_id or rollout:
        from .amgroup_checkout import queue_amgroup_sync

        await queue_amgroup_sync(db, order, f"verified-paymentin:{evidence.payment_id}")
    await resolve_admin_alert(db, fingerprint=f"sbp-retry-handoff:{order.id}")
    await resolve_admin_alert(db, fingerprint=f"{KEY_PREFIX}review:{order.id}")
    await db.commit()
    return {"order_id": order.id, "paid": True}


def _accept(db, order, evidence, bank, reserve, *, dashboard_cancellation=None):
    snap = dict(order.checkout_snapshot)
    snap.pop(WAITING_RECEIPT, None)
    old_invoice = str(order.payment_invoice_id) if order.payment_invoice_id else None
    ms_invoice = str(evidence.invoice_id) if evidence.invoice_id else None
    old_status = order.payment_status
    old_amount = str(order.grand_total)
    record = {
        "source": "moysklad_incoming_payment", "moysklad_invoice_id": ms_invoice,
        "moysklad_payment_id": str(evidence.payment_id), "paid_rubles": str(evidence.amount),
        "paid_at": evidence.paid_at.isoformat(), "reconciled_at": datetime.now(timezone.utc).isoformat(),
        "original_bank_invoice": old_invoice, "original_bank_invoice_state": bank["State"] if bank else None,
        "local_balance_released_rubles": str(reserve.discount_amount) if reserve and not evidence.spent else "0.00",
        "balance_confirmed_rubles": str(evidence.spent),
    }
    if dashboard_cancellation:
        record["bank_canceled_operation"] = dashboard_cancellation.canceled_operation_id
    for key in ("direct_balance_checkout", "direct_zero_checkout"):
        if key in snap:
            record[f"original_{key}"] = snap.pop(key)
    if "settlement_payment" in snap:
        settlement = snap["settlement_payment"]
        record["original_settlement"] = settlement
        snap["settlement_payment"] = {**settlement, "status": "confirmed", "balance_rubles": str(evidence.spent),
            "gross_rubles": str(evidence.amount + evidence.spent), "cash_rubles": str(evidence.amount),
            "displayed_spent_rubles": display_spent_rubles(evidence.spent),
            "invoice_id": ms_invoice}
        snap["settlement_payment"].pop("quoted_cash_rubles", None)
    tracking = sbp_retries.tracking(order)
    history = list(tracking.get("history", []))
    if old_invoice and bank:
        history.append({"invoice_id": old_invoice, "reference": str(bank["OrderId"])})
    snap[sbp_retries.KEY] = {**tracking, "history": history, "qr_invoice": None}
    order.checkout_snapshot = {**snap, RECEIPT: record}
    if reserve:
        reserve.status = "applied" if evidence.spent else "sbp_released"
        if evidence.spent:
            reserve.external_reference = str(order.moysklad_customerorder_id)
            reserve.applied_at = evidence.paid_at
    previous_stage = get_order_status_code(order)
    if evidence.delivered and previous_stage != "completed":
        order.status = STATUS_LABELS_BY_CODE["delivered"][0]
    elif previous_stage not in {"packaged", "sent", "delivered", "completed"}:
        order.status = STATUS_LABELS_BY_CODE["sent" if evidence.shipped else "paid"][0]
    order.is_shipped = order.is_shipped or evidence.shipped
    order.is_paid = True
    order.payment_status, order.payment_error, order.payment_paid_at = "paid", "", evidence.paid_at
    order.payment_method, order.payment_provider, order.payment_invoice_id = "later", "manager", None
    if evidence.invoice_id:
        order.moysklad_invoiceout_id = evidence.invoice_id
    order.grand_total = evidence.amount
    db.add(AdminAuditLog(action="order.manager_payment.reconciled", entity_type="order", entity_id=str(order.id),
        before_json={"payment_status": old_status, "grand_total": old_amount, "bank_invoice": old_invoice},
        after_json={"payment_status": "paid", "grand_total": str(evidence.amount)},
        context_json={"invoice_id": ms_invoice, "payment_id": str(evidence.payment_id),
                      "balance_released": record["local_balance_released_rubles"],
                      **({"bank_canceled_operation": dashboard_cancellation.canceled_operation_id} if dashboard_cancellation else {})}))
