"""Record money verified at IntellectMoney as a linked MoySklad payment."""
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

import config
from fastapi import HTTPException
from sqlalchemy.dialects.postgresql import insert

from src.database.models import IntegrationRun
from src.integrations.intellectmoney import get_intellectmoney_client
from src.integrations.moysklad.app_invoice import direct_balance_checkout, invoice_less_checkout
from src.integrations.moysklad.client import get_moysklad_client
from src.integrations.moysklad.client.utils import custom_entity_dictionary_id, entity_ref
from src.integrations.moysklad.idempotency import build_sync_id
from src.integrations.moysklad.settlement_checkout import entity_id, money, verify_ruble_currency
from src.normalize import coerce_uuid

OPERATION = "post_intellectmoney_payment"
MOSCOW = ZoneInfo("Europe/Moscow")


def _configured_account(order):
    account_id = coerce_uuid(config.MOY_SKLAD_APP_SBP_PAYMENT_ACCOUNT_ID)
    from_raw = config.MOY_SKLAD_APP_SBP_PAYMENTS_FROM
    if not account_id or not from_raw:
        return None
    try:
        start = datetime.fromisoformat(from_raw)
    except ValueError:
        return None
    return account_id if start.tzinfo and order.created_at >= start else None


def _eligible(order, invoice_id):
    return (bool(invoice_id) and str(order.payment_invoice_id or "") == str(invoice_id)
            and order.payment_method == "sbp" and order.payment_provider == "intellectmoney"
            and order.payment_status == "paid" and order.is_paid and not order.is_canceled
            and order.currency == "RUB" and order.grand_total > 0
            and (order.checkout_snapshot or {}).get("ms_checkout_version") == 2)


def _identity(order, invoice_id):
    return build_sync_id(scope="intellectmoney-paymentin", key=f"{order.id}:{invoice_id}")


async def queue_incoming_payment(db, order, invoice_id):
    if not _configured_account(order) or not _eligible(order, invoice_id):
        return
    await db.execute(insert(IntegrationRun).values(
        provider="moysklad", operation=OPERATION, target_type="order", target_id=str(order.id),
        idempotency_key=f"moysklad:paymentin:{_identity(order, invoice_id)}", status="queued",
        max_attempts=12, next_attempt_at=datetime.now(timezone.utc), input_json={"invoice_id": str(invoice_id)},
    ).on_conflict_do_nothing(index_elements=[IntegrationRun.idempotency_key]))


def _review(detail):
    return HTTPException(409, detail)


async def _confirmed_payment_time(order, invoice_id):
    from .sbp_retries import provider_reference

    gateway = get_intellectmoney_client()
    bank = (await gateway.get_bank_card_payment_state(invoice_id=invoice_id)).get("Result") or {}
    result = (await gateway.get_purchase_info(invoice_id=invoice_id)).get("Result") or {}
    invoice = result.get("Invoice") or {}
    total = invoice.get("TotalAmount") or {}
    left = invoice.get("LeftToPayAmount") or {}
    try:
        if not gateway.shop_id or (str((result.get("Eshop") or {}).get("EshopId")) != str(gateway.shop_id)
                or str(invoice.get("InvoiceId")) != invoice_id
                or str(invoice.get("OrderId")) not in {str(order.id), order.order_code, provider_reference(order)}
                or str(total.get("Currency", "")).upper() not in {"RUB", "RUR"}
                or Decimal(str(total.get("Amount"))) != order.grand_total):
            raise _review("Реквизиты IntellectMoney не совпадают с заказом")
        if (invoice.get("State") != "Paid" or invoice.get("InvoiceRefundsData") != []
                or str(left.get("Currency", "")).upper() not in {"RUB", "RUR"}
                or Decimal(str(left.get("Amount"))) != 0
                or bank.get("PaymentStep") != "Ok" or str(bank.get("PaymentStatus", "5")) != "5"):
            raise HTTPException(503, "IntellectMoney ещё не подтвердил полную оплату без возврата")
        moment = datetime.fromisoformat(invoice["ChangeDate"])
        if moment.tzinfo is None:
            raise ValueError("Missing payment timezone")
    except (KeyError, TypeError, ValueError, InvalidOperation) as exc:
        raise _review("Некорректные данные подтверждения IntellectMoney") from exc
    return moment.astimezone(MOSCOW).strftime("%Y-%m-%d %H:%M:%S")


async def _read_entity(client, path):
    http = await client.client()
    response = await http.get(path)
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, dict) or "errors" in data:
        raise ValueError("Invalid MoySklad payment reference")
    return data


def _named(items, name):
    matches = [item for item in items if item.get("name") == name and not item.get("archived")]
    if len(matches) != 1:
        raise _review(f"В МойСкладе требуется сверить настройку «{name}»")
    return matches[0]


async def _accounting_references(client, organization_id, account_id):
    account = await _read_entity(client, f"/entity/organization/{organization_id}/accounts/{account_id}")
    if entity_id(account) != account_id or account.get("archived") or not account.get("accountNumber"):
        raise _review("Расчётный счёт IntellectMoney не принадлежит организации заказа")
    metadata = await _read_entity(client, "/entity/paymentin/metadata")
    state = _named(metadata.get("states", []), "Оплата")
    fields = await client.get_all("/entity/paymentin/metadata/attributes")
    field = _named(fields, "Способ оплаты")
    dictionary = custom_entity_dictionary_id(field)
    if not dictionary:
        raise _review("Не найден справочник способов оплаты входящего платежа")
    method = _named(await client.get_all(f"/entity/customentity/{dictionary}"), "IntellectMoney")
    return entity_ref(account), entity_ref(state), {**entity_ref(field), "value": entity_ref(method)}


def _check_document(doc, expected_id, agent, organization):
    if (entity_id(doc) != expected_id or doc.get("applicable") is not True or doc.get("deleted")
            or entity_id(doc.get("agent")) != agent or entity_id(doc.get("organization")) != organization
            or (doc.get("state") or {}).get("stateType") == "Unsuccessful"):
        raise _review("Документ МойСклада изменился, нужна сверка оплаты")


async def _basis(client, order, amount):
    remote = await client.get_customer_order(order.moysklad_customerorder_id, expand_invoices=True)
    if not remote:
        raise HTTPException(503, "Заказ ещё не найден в МойСкладе")
    identity = (order.checkout_snapshot or {}).get("moysklad_document_identity") or {}
    agent = coerce_uuid(identity.get("counterparty_id"))
    organization = coerce_uuid(identity.get("organization_id"))
    if not agent or not organization:
        raise _review("Не зафиксированы контрагент или организация заказа")
    _check_document(remote, order.moysklad_customerorder_id, agent, organization)
    ruble = await verify_ruble_currency(client, remote)
    balance = direct_balance_checkout(order)
    direct = invoice_less_checkout(order)
    invoices = [entity_id(ref) for ref in remote.get("invoicesOut") or []]
    if direct:
        if invoices or order.moysklad_invoiceout_id:
            raise _review("У заказа без счёта найден счёт покупателю")
        expected = money(balance["gross_rubles"]) * 100 if balance else amount
        if money(remote.get("sum")) != expected:
            raise _review("Сумма заказа в МойСкладе изменилась")
        return remote, remote, ruble, organization

    invoice_id = order.moysklad_invoiceout_id
    if not invoice_id or not invoices:
        raise HTTPException(503, "Ожидается связь со счётом покупателю в МойСкладе")
    if invoices != [invoice_id]:
        raise _review("Неоднозначный счёт покупателю в МойСкладе")
    invoice = await client.get_invoiceout(invoice_id)
    if not invoice:
        raise HTTPException(503, "Счёт покупателю не найден")
    _check_document(invoice, invoice_id, agent, organization)
    if (entity_id(invoice.get("customerOrder")) != order.moysklad_customerorder_id
            or await verify_ruble_currency(client, invoice) != ruble or money(invoice.get("sum")) != amount):
        raise _review("Счёт МойСклада не совпадает с оплатой IntellectMoney")
    return remote, invoice, ruble, organization


def _related_payments(remote, basis):
    return {entity_id(ref) for doc in (remote, basis) for ref in doc.get("payments") or []}


def _matches(doc, basis, account, method, currency_id, amount):
    operations = doc.get("operations") or []
    attributes = doc.get("attributes") or []
    return (bool(entity_id(doc)) and doc.get("applicable") is True and not doc.get("deleted")
            and entity_id(doc.get("agent")) == entity_id(basis["agent"])
            and entity_id(doc.get("organization")) == entity_id(basis["organization"])
            and entity_id(doc.get("organizationAccount")) == entity_id(account)
            and entity_id((doc.get("rate") or {}).get("currency")) == currency_id
            and money(doc.get("sum")) == amount and len(operations) == 1
            and entity_id(operations[0]) == entity_id(basis) and money(operations[0].get("linkedSum")) == amount
            and any(entity_id(attr) == entity_id(method) and entity_id(attr.get("value")) == entity_id(method["value"])
                    for attr in attributes))


async def _verify_link(client, order, payment_id, amount):
    remote = await client.get_customer_order(order.moysklad_customerorder_id)
    if not remote or money(remote.get("payedSum", 0)) != amount:
        raise HTTPException(503, "МойСклад ещё не отразил сумму входящего платежа в заказе")
    invoice_id = order.moysklad_invoiceout_id
    basis = await client.get_invoiceout(invoice_id) if invoice_id else remote
    if not basis or payment_id not in _related_payments(basis, basis):
        raise HTTPException(503, "МойСклад ещё не подтвердил связь с входящим платежом")


async def post_incoming_payment(order, invoice_id):
    account_id = _configured_account(order)
    if not account_id or not _eligible(order, invoice_id):
        return {"skipped": "ineligible_or_superseded"}
    if not order.moysklad_customerorder_id:
        raise HTTPException(503, "Ожидается заказ покупателя в МойСкладе")
    client = get_moysklad_client()
    payment_id = _identity(order, invoice_id)
    external_code = f"app-sbp-{payment_id}"
    amount = int(order.grand_total * 100)
    remote, basis, currency_id, organization = await _basis(client, order, amount)
    account, state, method = await _accounting_references(client, organization, account_id)
    match = lambda row: _matches(row, basis, account, method, currency_id, amount)
    existing = await client._find_entity_by_external_code("paymentin", external_code)
    links = _related_payments(remote, basis)
    if existing:
        if not match(existing) or links - {entity_id(existing)}:
            raise _review("Ранее созданный входящий платёж не совпадает с заказом")
        await _verify_link(client, order, entity_id(existing), amount)
        return {"paymentin_id": str(entity_id(existing)), "existing": True}
    if links or any(money(doc.get("payedSum", 0)) != 0 for doc in (remote, basis)):
        if len(links) == 1 and (linked_id := next(iter(links))):
            linked = await client._get_entity_by_id("paymentin", linked_id)
            if linked and match(linked):
                await _verify_link(client, order, linked_id, amount)
                return {"paymentin_id": str(linked_id), "existing": True}
        raise _review("У заказа уже есть платёж, нужна сверка перед созданием нового")

    vat = money(basis.get("vatSum"))
    if not 0 <= vat <= amount or (vat and money(basis.get("sum")) != amount):
        raise _review("Требуется сверить НДС при частичном покрытии заказа деньгами")
    document_date = await _confirmed_payment_time(order, invoice_id)
    payload = {
        "syncId": str(payment_id), "externalCode": external_code, "applicable": True,
        "agent": entity_ref(basis["agent"]), "organization": entity_ref(basis["organization"]),
        "organizationAccount": account, "state": state, "rate": {"currency": entity_ref(basis["rate"]["currency"])},
        "sum": amount, "vatSum": int(vat), "moment": document_date, "attributes": [method],
        "paymentPurpose": f"Оплата по СБП через IntellectMoney за заказ {remote['name']}",
        "operations": [{**entity_ref(basis), "linkedSum": amount}],
    }
    if remote.get("salesChannel"):
        payload["salesChannel"] = entity_ref(remote["salesChannel"])
    posted = await client._create_entity("paymentin", payload)
    if not match(posted) or posted.get("externalCode") != external_code:
        raise _review("Ответ МойСклада требует сверки входящего платежа")
    await _verify_link(client, order, entity_id(posted), amount)
    return {"paymentin_id": str(entity_id(posted)), "existing": False}
