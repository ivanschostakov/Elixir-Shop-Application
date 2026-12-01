"""Verify the order itself when no MoySklad invoice will authorize the cash amount."""
import httpx
from fastapi import HTTPException
from sqlalchemy import select

from src.database.models import OrderBenefitApplication, User
from src.integrations.moysklad.app_invoice import invoice_less_checkout, verify_owned_order
from src.integrations.moysklad.amgroup import uses_amgroup
from src.integrations.moysklad.settlement_checkout import entity_id, money, SOURCE_KIND
from .payment_attempt import PaymentDocuments, settlement_pending
from .payment_rejection import PaymentRejected
from .stock_reservations import require_exported_reservation, verify_remote_reservation


async def verify_zero_order(db, order):
    await verify_invoice_less_order(db, order)


async def verify_invoice_less_order(db, order):
    if not invoice_less_checkout(order) or not (order.amocrm_lead_id or uses_amgroup(order)):
        raise PaymentRejected("zero_order_unverified", "Zero-spend checkout has no verified handoff")
    require_exported_reservation(order)
    documents = PaymentDocuments(with_stock=True)
    try:
        await verify_remote_reservation(order, documents=documents)
        remote = await documents.order(order.moysklad_customerorder_id)
        if (order.moysklad_invoiceout_id or remote.get("invoicesOut")
                or order.checkout_snapshot.get("ms_invoice_post_status")):
            raise ValueError("Unexpected invoice on the invoice-less channel")
        buyer = await db.get(User, order.user_id, populate_existing=True)
        if not buyer or buyer.moysklad_counterparty_id != entity_id(remote.get("agent")):
            raise ValueError("Buyer link changed")
        await verify_owned_order(order, remote, documents.client)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 429:
            raise settlement_pending(rate_limit=exc.response) from exc
        raise HTTPException(503, "Cannot verify the MoySklad order") from exc
    except httpx.RequestError as exc:
        raise HTTPException(503, "Cannot verify the MoySklad order") from exc
    except (ValueError, KeyError, TypeError, ArithmeticError) as exc:
        raise PaymentRejected("zero_order_unverified", "Invoice-less order requires reconciliation") from exc


async def finalize_zero_application(db, order):
    # Creation recorded the automatic wallet quote as pending. It was never a debit.
    if order.checkout_snapshot["direct_zero_checkout"]["mode"] != "automatic":
        return
    app = (await db.execute(select(OrderBenefitApplication).where(
        OrderBenefitApplication.order_id == order.id, OrderBenefitApplication.source_kind == SOURCE_KIND,
    ).with_for_update())).scalar_one()
    if (app.status not in {"pending", "applied"} or app.external_reference
            or app.source_external_id != order.checkout_snapshot["direct_zero_checkout"]["buyer_id"]
            or money(app.discount_amount) != 0 or money(app.benefit_units) != 0):
        raise PaymentRejected("zero_application_changed", "Balance application requires reconciliation")
    app.status = "applied"
    app.calculation_snapshot = {**(app.calculation_snapshot or {}), "exact_balance_rubles": "0.00",
                                "verified_customerorder_id": str(order.moysklad_customerorder_id)}
