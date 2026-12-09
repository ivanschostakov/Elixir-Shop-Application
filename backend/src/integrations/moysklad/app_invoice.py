"""App-owned invoices and frozen zero-spend orders on a single-writer channel."""
from collections import Counter
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit
import config
from fastapi import HTTPException

from src.normalize import coerce_uuid
from .idempotency import build_customerorder_external_code, build_sync_id
from .settlement_checkout import (
    INVOICE_SPENT_ATTRIBUTE, ORDER_SPENT_ATTRIBUTE, entity_id, money, verify_ruble_currency,
)


class OwnedPaymentDocumentConflict(HTTPException):
    def __init__(self):
        super().__init__(409, "App invoice identity, balance or amount mismatch; reconciliation required")


def _isolated_channel(channel_id=None, *, balance=False):
    from .order_sync.attributes import _STANDARD_CHANNEL_IDS
    channel = coerce_uuid(channel_id if balance else config.MOY_SKLAD_APP_INVOICE_CHANNEL_ID)
    shared = set(_STANDARD_CHANNEL_IDS.values())
    if balance:
        shared.add(config.MOY_SKLAD_APP_INVOICE_CHANNEL_ID)
    for href in (config.MOY_SKLAD_SALES_CHANNEL_HREF, config.MOY_SKLAD_IOS_SALES_CHANNEL_HREF,
                 config.MOY_SKLAD_ANDROID_SALES_CHANNEL_HREF, config.MOY_SKLAD_TELEGRAM_SALES_CHANNEL_HREF):
        if href:
            shared.add(urlsplit(href).path.rstrip("/").rsplit("/", 1)[-1])
    if channel and channel in {coerce_uuid(value) for value in shared}:
        raise ValueError("The app invoice channel cannot also be a shared checkout channel")
    return channel


def eligible(snapshot):
    benefits = snapshot.get("benefits") or {}
    settlement = snapshot.get("settlement_payment")
    try:
        if "direct_zero_checkout" in snapshot:
            return settlement is None and snapshot["direct_zero_checkout"] == _zero_terms(snapshot)
        if settlement is None:
            return benefits.get("use_bonus_rubles") is False and money(benefits.get("settlement_balance_rubles")) == 0
        return (settlement.get("version") == 1 and settlement.get("mode") == "automatic"
                and benefits.get("use_bonus_rubles") is True
                and settlement.get("requested_balance_rubles") is None
                and money(settlement.get("maximum_balance_rubles")) == 0
                and money(benefits.get("settlement_balance_rubles")) == 0)
    except (ValueError, KeyError, TypeError):
        return False


def _zero_terms(snapshot):
    b = snapshot["benefits"]
    mode = b["balance_redemption_mode"]
    wallet = b.get("settlement_balance_rubles")
    if (snapshot["payment_method"] not in {"sbp", "later"} or mode not in {"automatic", "explicit"}
            or b["use_bonus_rubles"] is not (mode == "automatic")
            or money(b["bonus_applied_rubles"]) != 0 or money(b["bonus_applied_points"]) != 0
            or (mode == "automatic" or wallet is not None) and money(wallet) != 0
            or mode == "automatic" and (not coerce_uuid(b.get("settlement_counterparty_id"))
                or b["settlement_counterparty_id"] != snapshot.get("ms_buyer_at_checkout"))
            or money(b["cash_total"]) <= 0):
        raise ValueError("Not a frozen zero-spend quote")
    applications = [row for row in b["applications"] if row["source_kind"] in {"moysklad_settlement", "moysklad_bonus"}]
    if (len(applications) != int(mode == "automatic") or any(
        row["source_kind"] != "moysklad_settlement" or money(row["discount_amount"]) != 0
        or money(row["benefit_units"]) != 0 or row.get("source_external_id") != b["settlement_counterparty_id"]
        for row in applications
    )):
        raise ValueError("Nonzero or unknown balance application")
    return {"version": 1, "method": snapshot["payment_method"], "mode": mode, "currency": "RUB",
            "cash_rubles": str(money(b["cash_total"])), "spend_rubles": "0.00",
            "buyer_id": snapshot.get("ms_buyer_at_checkout"), "channel_id": snapshot["app_invoice_channel_id"]}


def freeze_zero_checkout(snapshot, *, currency):
    """Only a new resolved quote may opt into the invoice-less document contract."""
    channel = _isolated_channel()
    if not channel or currency != "RUB":
        return
    try:
        terms = _zero_terms({**snapshot, "app_invoice_channel_id": str(channel)})
    except (ValueError, TypeError, KeyError):
        return
    settlement = snapshot.get("settlement_payment")
    if settlement and (not eligible(snapshot) or money(settlement["quoted_cash_rubles"]) != money(terms["cash_rubles"])
                       or money(settlement["gross_rubles"]) != money(terms["cash_rubles"])):
        return
    # No ledger debit to finalize. In particular, do not manufacture a processed invoice.
    snapshot.pop("settlement_payment", None)
    snapshot.update(app_invoice_channel_id=str(channel), direct_zero_checkout=terms)


def direct_zero_checkout(order):
    snapshot = getattr(order, "checkout_snapshot", None) or {}
    if "direct_zero_checkout" not in snapshot:
        return False
    terms = snapshot["direct_zero_checkout"]
    handoff = snapshot.get("manager_delivery") or {}
    method = (handoff.get("original_method") if handoff.get("state") == "confirmed"
              and order.payment_method == "later" and order.payment_provider == "manager" else order.payment_method)
    if (not isinstance(terms, dict) or not eligible(snapshot) or terms["method"] != method
            or terms["currency"] != order.currency or money(terms["cash_rubles"]) != money(order.grand_total)
            or snapshot.get("ms_checkout_version") != 2 or snapshot.get("order_export_version") != 1):
        raise HTTPException(409, "Frozen zero-spend checkout terms changed")
    return True


def _balance_terms(snapshot):
    settlement = snapshot["settlement_payment"]
    benefits = snapshot["benefits"]
    buyer = coerce_uuid(settlement.get("counterparty_id"))
    debit = money(settlement["maximum_balance_rubles"])
    gross = money(settlement["gross_rubles"])
    cash = money(settlement["quoted_cash_rubles"])
    requested = settlement.get("requested_balance_rubles")
    channel = coerce_uuid(snapshot.get("app_invoice_channel_id"))
    if (snapshot.get("payment_method") != "sbp" or snapshot.get("crm_order_owner") != "amgroup"
            or snapshot.get("ms_checkout_version") != 2 or snapshot.get("order_export_version") != 1
            or settlement.get("version") != 1 or settlement.get("mode") not in {"automatic", "explicit"}
            or benefits.get("use_bonus_rubles") is not True or not buyer or not channel
            or buyer != coerce_uuid(snapshot.get("ms_buyer_at_checkout"))
            or buyer != coerce_uuid(benefits.get("settlement_counterparty_id"))
            or debit <= 0 or cash <= 0 or cash + debit != gross
            or money(benefits.get("bonus_applied_rubles")) != debit
            or money(benefits.get("settlement_balance_rubles")) < debit
            or (settlement["mode"] == "automatic" and requested is not None)
            or (settlement["mode"] == "explicit" and money(requested) != debit)):
        raise ValueError("Not an approved balance-funded SBP quote")
    return {"version": 1, "buyer_id": str(buyer), "channel_id": str(channel),
            "gross_rubles": str(gross), "spend_rubles": str(debit), "cash_rubles": str(cash)}


def freeze_balance_checkout(snapshot, *, currency, automatic):
    configured = config.MOY_SKLAD_APP_BALANCE_CHANNEL_ID
    settlement = snapshot.get("settlement_payment")
    if (not configured or not automatic or currency != "RUB" or snapshot.get("payment_method") != "sbp"
            or snapshot.get("crm_order_owner") != "amgroup" or not settlement
            or money(settlement["maximum_balance_rubles"]) == 0 or money(settlement["quoted_cash_rubles"]) == 0):
        return
    channel = _isolated_channel(configured, balance=True)
    if not channel:
        raise ValueError("Invalid app balance sales channel")
    terms = _balance_terms({**snapshot, "app_invoice_channel_id": str(channel)})
    snapshot.update(app_invoice_channel_id=str(channel), direct_balance_checkout=terms)


def direct_balance_checkout(order):
    snapshot = getattr(order, "checkout_snapshot", None) or {}
    if "direct_balance_checkout" not in snapshot:
        return None
    try:
        terms = _balance_terms(snapshot)
        if (snapshot["direct_balance_checkout"] == terms and order.currency == "RUB"
                and money(order.grand_total) == money(terms["cash_rubles"])):
            return terms
    except (ValueError, TypeError, KeyError):
        pass
    raise HTTPException(409, "Frozen balance checkout terms changed")


def invoice_less_checkout(order):
    return bool(direct_balance_checkout(order)) or direct_zero_checkout(order)


def zero_position_terms(positions):
    # Preserve four-element terms for frozen orders which used net prices.
    groups = Counter()
    for row in positions:
        assortment = row["assortment"]
        aid = entity_id(assortment)
        kind = assortment["meta"]["type"]
        qty, price = money(row["quantity"]), money(row["price"])
        try:
            rate = Decimal(str(row.get("discount")))
        except InvalidOperation as exc:
            raise ValueError("Invalid zero-spend position discount") from exc
        if (not aid or kind not in {"variant", "product", "service"} or not qty
                or qty != int(qty) or price != int(price) or not rate.is_finite()
                or not 0 <= rate <= 100 or rate != rate.quantize(Decimal("0.00000001"))
                or (kind == "service" and rate != 0)):
            raise ValueError("Unverified zero-spend order position")
        key = (kind, str(aid), int(price))
        groups[key + ((format(rate.normalize(), "f"),) if rate else ())] += int(qty)
    if not groups:
        raise ValueError("Missing zero-spend order positions")
    return [[*key, count] for key, count in sorted(groups.items())]


def assign_invoice_channel(snapshot):
    if config.MOY_SKLAD_APP_INVOICE_CHANNEL_ID and eligible(snapshot):
        channel = _isolated_channel()
        if channel is None:
            raise ValueError("Invalid app invoice channel")
        snapshot["app_invoice_channel_id"] = str(channel)


def owned_channel(order):
    snapshot = order.checkout_snapshot or {}
    if terms := direct_balance_checkout(order):
        # The channel is frozen per order. Disabling the feature stops new
        # orders without invalidating QR attempts and callbacks already in flight.
        channel = _isolated_channel(terms["channel_id"], balance=True)
        if not channel:
            raise HTTPException(409, "Invalid frozen balance sales channel")
        return channel
    if "direct_zero_checkout" in snapshot:
        direct_zero_checkout(order)
    if "app_invoice_channel_id" not in snapshot:
        return None
    channel = coerce_uuid(snapshot["app_invoice_channel_id"])
    if (not channel or channel != _isolated_channel()
            or snapshot.get("ms_checkout_version") != 2 or snapshot.get("order_export_version") != 1
            or not eligible(snapshot)):
        raise HTTPException(409, "App invoice ownership or approved terms changed")
    return channel


def verify_owned_document(order, row, *, invoice=False):
    code = build_customerorder_external_code(order_id=order.id)
    if invoice:
        code += ":invoiceout"
    scope = "invoiceout" if invoice else "customerorder"
    identity = order.checkout_snapshot["moysklad_document_identity"]
    settlement = order.checkout_snapshot.get("settlement_payment")
    expected_agent = coerce_uuid(identity.get("counterparty_id"))
    expected_org = coerce_uuid(identity.get("organization_id"))
    channel = owned_channel(order)
    balance = direct_balance_checkout(order)
    gross = money(balance["gross_rubles"]) if balance else money(order.grand_total)
    if (not channel or not row or not expected_agent or not expected_org
            or entity_id(row.get("salesChannel")) != channel
            or invoice and order.checkout_snapshot.get("ms_invoice_post_status") != "submitted"
            or row.get("externalCode") != code
            or (row.get("syncId") and coerce_uuid(row["syncId"]) != build_sync_id(scope=scope, key=code))
            or entity_id(row.get("agent")) != expected_agent or entity_id(row.get("organization")) != expected_org
            or (settlement and (coerce_uuid(settlement["counterparty_id"]) != expected_agent
                                or coerce_uuid(settlement.get("organization_id")) != expected_org
                                or money(settlement["gross_rubles"]) != gross))
            or balance and invoice
            or order.currency != "RUB" or money(order.grand_total) <= 0
            or money(row.get("sum")) != gross * 100
            or row.get("deleted") or row.get("applicable") is not True
            or (row.get("state") or {}).get("stateType") == "Unsuccessful"
            or money(row.get("payedSum")) != 0 or money(row.get("shippedSum", 0 if invoice else None)) != 0
            or money((row.get("rate") or {}).get("value", 1)) != 1
            or any(money(a.get("value")) != 0 for a in row.get("attributes", [])
                   if a.get("id") in {ORDER_SPENT_ATTRIBUTE, INVOICE_SPENT_ATTRIBUTE})):
        raise OwnedPaymentDocumentConflict()


async def verify_owned_order(order, remote, client):
    verify_owned_document(order, remote)
    if entity_id(remote) != order.moysklad_customerorder_id:
        raise HTTPException(409, "Unexpected MoySklad order")
    currency = await verify_ruble_currency(client, remote)
    settlement = order.checkout_snapshot.get("settlement_payment")
    direct = direct_zero_checkout(order)
    balance = direct_balance_checkout(order)
    if direct or balance:
        buyer = balance["buyer_id"] if balance else order.checkout_snapshot["direct_zero_checkout"]["buyer_id"]
        if buyer and coerce_uuid(buyer) != entity_id(remote["agent"]):
            raise HTTPException(409, "Frozen buyer differs from the exported buyer")
        if zero_position_terms(remote["positions"]["rows"]) != order.checkout_snapshot.get("ms_zero_position_terms"):
            raise HTTPException(409, "Frozen prices changed")
    if not balance and (direct or settlement or config.LOYALTY_USE_SETTLEMENT_BALANCE):
        from src.app.services.benefits.moysklad_bonus import get_moysklad_settlement_wallet
        automatic = direct and order.checkout_snapshot["direct_zero_checkout"]["mode"] == "automatic"
        await get_moysklad_settlement_wallet(entity_id(remote["agent"]), moysklad_client=client,
                                             zero_programs={1, 2} if settlement or automatic else {0, 1, 2},
                                             allow_debt=automatic and order.payment_method == "sbp")
    return currency
