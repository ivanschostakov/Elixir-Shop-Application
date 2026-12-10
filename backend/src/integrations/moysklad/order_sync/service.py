from datetime import datetime, timedelta, timezone
from copy import deepcopy
from decimal import Decimal
from typing import Any
import httpx
from fastapi import HTTPException
from fastapi.encoders import jsonable_encoder
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from config import MOY_SKLAD_ORDER_SYNC_ENABLED
from src.database.models import IntegrationRun, Order, User
from src.normalize import coerce_uuid, optional_str
from src.integrations.moysklad.client import get_moysklad_client
from src.integrations.moysklad.app_invoice import invoice_less_checkout, owned_channel, verify_owned_document, verify_owned_order, zero_position_terms
from src.integrations.moysklad.amgroup import uses_amgroup
from src.integrations.moysklad.idempotency import build_counterparty_external_code, build_customerorder_external_code, build_sync_id
from src.integrations.moysklad.schemas import MoySkladOrderSyncResult, MoySkladCounterpartySyncResult
from src.integrations.moysklad.identity import CounterpartyReviewRequired
from src.app.services.counterparty_review import queue_counterparty_review
from src.integrations.moysklad.settlement_checkout import order_settlement, entity_id, money, verify_ruble_currency
from .common import log
from .contacts import _counterparty_email, _counterparty_phone, _full_name
from .organization import _resolve_organization_id
from .positions import _build_customerorder_positions, _load_assortment_refs
from .description import _build_customerorder_description, _build_order_description
from .address import _shipment_address, _shipment_address_full
from .attributes import _invoiceout_external_code, _invoiceout_name, _is_intellectmoney_payment, _moysklad_attr_values, _moysklad_custom_attr_refs, _resolve_customerorder_refs


def _customerorder_send_mode(order):
    snapshot = order.checkout_snapshot or {}
    if snapshot.get("ms_checkout_version") != 2:
        return "legacy"
    if order.moysklad_customerorder_id or snapshot.get("ms_post_status") == "submitted":
        return "recover"
    hold = snapshot.get("stock_reservation") or {}
    if hold.get("status") == "held" and (not hold.get("remote_export_attempted") or snapshot.get("ms_post_status") == "rejected"):
        return "first"
    return "recover"


def _rejected_post(exc, entity):
    return (exc.request.method == "POST" and exc.request.url.path.endswith(f"/entity/{entity}")
            and exc.response.status_code in {400, 401, 403, 422, 429})


async def _claim_invoice_post(session, order):
    # Caller owns the order lock. An unknown POST outcome is recovered by lookup only.
    if (order.checkout_snapshot or {}).get("ms_invoice_post_status") == "submitted":
        raise HTTPException(503, "Previous MoySklad invoice submission is awaiting reconciliation")
    terms = (order.checkout_snapshot, order.moysklad_customerorder_id, order.grand_total, order.payment_method)
    order.checkout_snapshot = {**order.checkout_snapshot, "ms_invoice_post_status": "submitted"}
    await session.commit()
    await session.execute(select(Order.id).where(Order.id == order.id).with_for_update())
    await session.refresh(order, attribute_names=["is_canceled", "is_paid", "is_shipped", "payment_status",
        "payment_invoice_id", "payment_provider", "payment_method", "grand_total", "moysklad_customerorder_id",
        "checkout_snapshot", "moysklad_invoiceout_id"])
    if (order.is_canceled or order.is_paid or order.is_shipped or order.payment_invoice_id
            or order.payment_provider not in {None, "manager"} or order.payment_status not in {"draft", "pending"}
            or order.moysklad_invoiceout_id or (order.checkout_snapshot.get("stock_reservation") or {}).get("status") != "exported"
            or (order.checkout_snapshot, order.moysklad_customerorder_id, order.grand_total, order.payment_method) !=
               ({**terms[0], "ms_invoice_post_status": "submitted"}, *terms[1:])):
        raise ValueError("Order changed before invoice submission")


async def _mark_remote_export(session, order, cid, client):
    """Called under the order row lock; commit the handoff before sending the document."""
    hold = (order.checkout_snapshot or {}).get("stock_reservation") or {}
    settlement = order_settlement(order)
    mark_stock = hold.get("status") == "held" and not hold.get("remote_export_attempted")
    claim_balance = False
    if settlement and not order.moysklad_customerorder_id and not settlement.get("export_started"):
        try:
            claim_balance = money(settlement.get("maximum_balance_rubles")) > 0
        except ValueError as exc:
            raise HTTPException(409, "Не удалось подтвердить лимит списания. Заказ требует сверки.") from exc
    first_send = _customerorder_send_mode(order) == "first"
    if mark_stock or claim_balance or first_send:
        snapshot = dict(order.checkout_snapshot)
        if first_send:
            snapshot["ms_post_status"] = "submitted"
        if claim_balance:
            from src.app.services.orders.settlement_payment import check_balance_use
            # Workers retry without the checkout request lock. Serialize the check and
            # durable intent before the first remote POST (including a lost response).
            await session.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(f"balance-export:{cid}", 0))))
            await check_balance_use(session, counterparty_id=cid, amount=settlement["maximum_balance_rubles"],
                                    exclude_order_id=order.id, client=client)
            snapshot["settlement_payment"] = {**settlement, "export_started": True}
        if mark_stock:
            snapshot["stock_reservation"] = {**hold, "remote_export_attempted": True}
        order.checkout_snapshot = snapshot
        await session.commit()
        return True
    return False


async def sync_order_to_moysklad(session: AsyncSession, *, order: Order, user: User) -> MoySkladOrderSyncResult:
    if not MOY_SKLAD_ORDER_SYNC_ENABLED: return MoySkladOrderSyncResult(enabled=False, skipped_reason="disabled")
    from src.app.services.orders.manual_review import flag_identity, identity_review
    if identity_review(order):
        return MoySkladOrderSyncResult(enabled=True, skipped_reason="identity_review")
    if (order.checkout_snapshot or {}).get("stock_reservation", {}).get("status") == "released":
        return MoySkladOrderSyncResult(enabled=True, skipped_reason="reservation_expired")

    moysklad_client = get_moysklad_client()
    if not moysklad_client.is_configured(): return MoySkladOrderSyncResult(enabled=True, skipped_reason="client_not_configured")
    if not order.items: return MoySkladOrderSyncResult(enabled=True, skipped_reason="empty_order")

    organization_id = await _resolve_organization_id(moysklad_client)
    if organization_id is None: return MoySkladOrderSyncResult(enabled=True, skipped_reason="organization_not_found")

    user_id = int(user.__dict__.get("id") or user.id)
    benefits = (order.checkout_snapshot or {}).get("benefits") or {}
    if benefits.get("ms_order_promo") and str(user.moysklad_counterparty_id) != benefits.get("ms_promo_buyer_id"):
        raise ValueError("MoySklad referral buyer changed; refusing to relink order")
    counterparty_external_code = build_counterparty_external_code(user_id=user_id)
    counterparty_sync_id = build_sync_id(scope="counterparty", key=counterparty_external_code)
    settlement = order_settlement(order)
    linked_buyer = coerce_uuid((order.checkout_snapshot or {}).get("ms_buyer_at_checkout"))
    if linked_buyer is not None and linked_buyer != user.moysklad_counterparty_id:
        raise ValueError("MoySklad buyer link changed after checkout; manual review required")
    if settlement:
        expected_id = coerce_uuid(settlement.get("counterparty_id"))
        if expected_id is None or user.moysklad_counterparty_id != expected_id: raise ValueError("Settlement counterparty changed; refuse to relink funds")
        counterparty = await moysklad_client.get_counterparty(expected_id)
        if not counterparty or counterparty.get("archived") or entity_id(counterparty) != expected_id: raise ValueError("Settlement counterparty is unavailable")
        counterparty_result = MoySkladCounterpartySyncResult(expected_id, counterparty_external_code)
        await session.execute(select(Order.id).where(Order.id == order.id).with_for_update())
        await session.refresh(order, attribute_names=["checkout_snapshot"])
        snapshot = deepcopy(order.checkout_snapshot)
        snapshot["settlement_payment"]["organization_id"] = str(organization_id)
        order.checkout_snapshot = snapshot
        await session.commit()
    elif linked_buyer is not None and (order.checkout_snapshot or {}).get("ms_checkout_version") == 2:
        # No customer update is needed. Validate this identity on the returned document.
        counterparty_result = MoySkladCounterpartySyncResult(linked_buyer, counterparty_external_code)
    else:
        try:
            counterparty_result = await moysklad_client.resolve_or_sync_counterparty(
                existing_counterparty_id=user.moysklad_counterparty_id, external_code=counterparty_external_code,
                sync_id=counterparty_sync_id, name=_full_name(user, order), email=_counterparty_email(user, order),
                phone=_counterparty_phone(user, order), actual_address=None)
        except CounterpartyReviewRequired as exc:
            await queue_counterparty_review(exc, user_id=user_id)
            if not order.is_paid and not order.payment_invoice_id and not order.moysklad_customerorder_id:
                await session.execute(select(Order.id).where(Order.id == order.id).with_for_update())
                await session.refresh(order, attribute_names=["checkout_snapshot", "is_paid", "is_canceled",
                    "is_shipped", "payment_status", "payment_invoice_id", "moysklad_customerorder_id"])
                if not order.payment_invoice_id and not order.moysklad_customerorder_id:
                    await flag_identity(session, order, exc)
                    await session.commit()
            raise

    if user.moysklad_counterparty_id != counterparty_result.counterparty_id:
        user.moysklad_counterparty_id = counterparty_result.counterparty_id
        await session.flush()
        await session.commit()

    await session.execute(select(Order.id).where(Order.id == order.id).with_for_update())
    await session.refresh(order, attribute_names=["checkout_snapshot"])
    if (order.checkout_snapshot or {}).get("stock_reservation", {}).get("status") == "released":
        raise ValueError("Stock reservation expired during export")
    order.checkout_snapshot = dict(order.checkout_snapshot or {}, moysklad_document_identity={
        "counterparty_id": str(counterparty_result.counterparty_id), "organization_id": str(organization_id),
    })
    await session.refresh(order, attribute_names=["moysklad_customerorder_id", "moysklad_invoiceout_id"])
    variant_ids = [int(item.variant_id) for item in order.items]
    assortment_refs = await _load_assortment_refs(session, variant_ids=variant_ids)
    positions, missing_variant_ids = _build_customerorder_positions(moysklad_client=moysklad_client, assortment_refs=assortment_refs, order=order,)
    for position in positions:
        if (position.get("assortment", {}).get("meta", {}).get("type")) != "service":
            position["reserve"] = position["quantity"]

    if missing_variant_ids:
        unique_missing = sorted(set(missing_variant_ids))
        log.warning("Skipping MoySklad order sync because assortment refs are missing for variants=%s order_id=%s", unique_missing, order.id)
        return MoySkladOrderSyncResult(enabled=True, skipped_reason="missing_assortment_refs", counterparty=counterparty_result,)

    if not positions: return MoySkladOrderSyncResult(
        enabled=True,
        skipped_reason="empty_positions",
        counterparty=counterparty_result,
    )

    standard_export = (order.checkout_snapshot or {}).get("order_export_version") == 1
    channel = owned_channel(order)
    if (settlement or standard_export) and Decimal(order.delivery_total) > 0:
        delivery_services = await moysklad_client.get_all("/entity/service", filter="name=Доставка заказа;archived=false")
        if len(delivery_services) != 1 or entity_id(delivery_services[0]) is None: raise ValueError("A unique MoySklad delivery service is required")
        positions.append(moysklad_client.build_customerorder_position(assortment_entity_type="service", assortment_id=entity_id(delivery_services[0]), quantity=1, unit_price=Decimal(order.delivery_total), discount=Decimal("0")))

    customerorder_external_code = build_customerorder_external_code(order_id=order.id)
    customerorder_sync_id = build_sync_id(scope="customerorder", key=customerorder_external_code)
    refs = await _resolve_customerorder_refs(moysklad_client, order)
    if channel:
        refs["sales_channel"] = {"meta": {"type": "saleschannel", "mediaType": "application/json",
                                          "href": moysklad_client.entity_href("saleschannel", channel)}}
    if refs["store"] is None: return MoySkladOrderSyncResult(enabled=True, skipped_reason="store_not_configured", counterparty=counterparty_result)
    if refs["state"] is None: return MoySkladOrderSyncResult(enabled=True, skipped_reason="state_not_configured", counterparty=counterparty_result)
    if refs["sales_channel"] is None: return MoySkladOrderSyncResult(enabled=True, skipped_reason="sales_channel_not_configured", counterparty=counterparty_result)
    custom_refs = await _moysklad_custom_attr_refs(moysklad_client, order)
    if standard_export and ("payment_method" not in custom_refs or "delivery_method" not in custom_refs):
        raise ValueError("MoySklad payment or delivery method is missing from the order directory")
    invoice_less = invoice_less_checkout(order)
    if invoice_less:
        prices = zero_position_terms(positions)
        if "ms_zero_position_terms" not in order.checkout_snapshot and _customerorder_send_mode(order) == "first":
            order.checkout_snapshot = {**order.checkout_snapshot, "ms_zero_position_terms": prices}
        if prices != order.checkout_snapshot.get("ms_zero_position_terms"):
            raise HTTPException(409, "Exported order positions changed")
    attr_values = _moysklad_attr_values(order)
    if invoice_less and "balance_consent" in attr_values:
        attr_values["balance_consent"] = False
        if "balance_amount_kopecks" in attr_values:
            attr_values["balance_amount_kopecks"] = 0
    attributes = moysklad_client.build_customerorder_attributes(values=attr_values, custom_refs=custom_refs)
    send_mode = _customerorder_send_mode(order)
    if benefits.get("ms_order_promo") and not order.moysklad_customerorder_id and send_mode != "recover":
        from src.app.services.referrals.ms_codes import verify_referral_export
        await verify_referral_export(benefits, buyer_id=counterparty_result.counterparty_id, client=moysklad_client)
    full_address = await _shipment_address_full(order, moysklad_client=moysklad_client)
    if await _mark_remote_export(session, order, counterparty_result.counterparty_id, moysklad_client):
        await session.execute(select(Order.id).where(Order.id == order.id).with_for_update())
        await session.refresh(order, attribute_names=["checkout_snapshot", "moysklad_customerorder_id", "is_canceled"])
        if order.is_canceled or (order.checkout_snapshot.get("stock_reservation") or {}).get("status") == "released":
            raise ValueError("Reservation canceled before export")
    try:
        customerorder_result = await moysklad_client.resolve_or_sync_customerorder(existing_customerorder_id=order.moysklad_customerorder_id, external_code=customerorder_external_code, sync_id=customerorder_sync_id, organization_id=organization_id, counterparty_id=counterparty_result.counterparty_id, positions=positions, moment=order.created_at, description=_build_customerorder_description(order, user), shipment_address=_shipment_address(order), shipment_address_full=full_address, attributes=attributes, store=refs["store"], state=refs["state"], sales_channel=refs["sales_channel"], **({"send_mode": send_mode} if send_mode != "legacy" else {}))
    except httpx.HTTPStatusError as exc:
        # These replies reject the write. A timeout, 409 or 5xx is ambiguous: only look it up.
        if send_mode == "first" and _rejected_post(exc, "customerorder"):
            order.checkout_snapshot = {**order.checkout_snapshot, "ms_post_status": "rejected"}
            await session.commit()
        raise
    new_customerorder_link = order.moysklad_customerorder_id != customerorder_result.customerorder_id
    if new_customerorder_link:
        order.moysklad_customerorder_id = customerorder_result.customerorder_id
        order.moysklad_customerorder_number = optional_str(customerorder_result.name)
        if uses_amgroup(order):
            from src.app.services.orders.amgroup_checkout import queue_amgroup_sync
            await queue_amgroup_sync(session, order, "exported")
        await session.flush()
        await session.commit()
    hold = (order.checkout_snapshot or {}).get("stock_reservation") or {}
    remote = None
    if hold.get("status") == "held":
        expand_invoices = send_mode != "legacy" and not settlement and standard_export
        remote = await moysklad_client.get_customer_order(customerorder_result.customerorder_id, expand=True,
            **({"expand_invoices": True} if expand_invoices else {}))
        if send_mode != "legacy" and (
            entity_id(remote) != customerorder_result.customerorder_id or not remote or remote.get("applicable") is not True or remote.get("sum") is None
            or remote.get("deleted") or (remote.get("state") or {}).get("stateType") == "Unsuccessful"
            or entity_id(remote.get("agent")) != counterparty_result.counterparty_id or entity_id(remote.get("organization")) != organization_id
        ):
            raise ValueError("MoySklad order changed before reserve confirmation")
        if send_mode != "legacy":
            moysklad_client._validate_document_sum(remote, positions)
        if new_customerorder_link and not order.moysklad_customerorder_number and entity_id(remote) == customerorder_result.customerorder_id:
            order.moysklad_customerorder_number = optional_str(remote.get("name"))
        remote_positions = (remote or {}).get("positions", {}).get("rows", [])
        reserved = bool(remote_positions) and len(remote_positions) == (remote or {}).get("positions", {}).get("meta", {}).get("size", len(remote_positions)) and all(
            p.get("reserve", 0) >= p.get("quantity", 0) for p in remote_positions
            if (p.get("assortment", {}).get("meta", {}).get("type")) != "service")
        expected_quantities = {}
        actual_quantities = {}
        for position in positions:
            href = position["assortment"]["meta"]["href"]
            expected_quantities[href] = expected_quantities.get(href, 0) + position["quantity"]
        for position in remote_positions:
            href = position["assortment"]["meta"]["href"]
            actual_quantities[href] = actual_quantities.get(href, 0) + position["quantity"]
        reserved = reserved and expected_quantities == actual_quantities
        if reserved:
            from src.app.services.orders.stock_reservations import acknowledge_remote_reservation
            if send_mode != "legacy" and settlement and not channel:
                from src.app.services.orders.invoice_preparation import queue_invoice_preparation
                await queue_invoice_preparation(session, order)
            await acknowledge_remote_reservation(session, order, remote_quantities=expected_quantities)
        else:
            raise ValueError("MoySklad stock reservation has not been confirmed")
    invoiceout_result = None
    if not invoice_less and (channel or (not settlement and (_is_intellectmoney_payment(order) or standard_export))):
        await session.execute(select(Order.id).where(Order.id == order.id).with_for_update())
        await session.refresh(order, attribute_names=["moysklad_invoiceout_id", "checkout_snapshot"])
        if (order.checkout_snapshot or {}).get("stock_reservation", {}).get("status") == "released":
            raise ValueError("Stock reservation expired before invoice export")
        order_id = int(order.__dict__.get("id") or order.id)
        invoiceout_external_code = _invoiceout_external_code(order_id)
        invoiceout_sync_id = build_sync_id(scope="invoiceout", key=invoiceout_external_code)
        invoice_attributes = [
            {"meta": {"href": moysklad_client.entity_href("invoiceout/metadata/attributes", attr_id),
                      "type": "attributemetadata", "mediaType": "application/json"},
             "value": {"meta": {"href": custom_refs[key], "type": "customentity", "mediaType": "application/json"}}}
            for key, attr_id in (("payment_method", "5e19b6f1-9237-11f1-0a80-165d0006d805"),
                                 ("delivery_method", "c30a00ec-9238-11f1-0a80-1e970007bc2a"))
            if key in custom_refs
        ] if standard_export else None
        optimizations = {}
        if send_mode != "legacy":
            async def before_create():
                if channel:
                    from src.app.services.orders.payment_attempt import PaymentDocuments
                    from src.app.services.orders.stock_reservations import verify_remote_reservation
                    documents = PaymentDocuments(moysklad_client, with_stock=True)
                    latest = await documents.order(customerorder_result.customerorder_id)
                    await verify_owned_order(order, latest, moysklad_client)
                    if latest.get("invoicesOut"):
                        raise HTTPException(409, "MoySklad invoice appeared before submission; reconciliation required")
                    await verify_remote_reservation(order, documents=documents)
                else:
                    # A shared-channel robot may have linked its invoice during the
                    # external-code lookup. On retry the resolver will validate it.
                    latest = await moysklad_client.get_customer_order(customerorder_result.customerorder_id)
                    if (entity_id(latest) != customerorder_result.customerorder_id or latest.get("deleted")
                            or latest.get("applicable") is not True or (latest.get("state") or {}).get("stateType") == "Unsuccessful"
                            or entity_id(latest.get("agent")) != counterparty_result.counterparty_id
                            or entity_id(latest.get("organization")) != organization_id
                            or money(latest.get("sum")) != money(order.grand_total) * 100
                            or money(latest.get("payedSum", 0)) or money(latest.get("shippedSum", 0))):
                        raise HTTPException(409, "MoySklad order changed before SBP invoice submission")
                    if latest.get("invoicesOut"):
                        raise HTTPException(503, "MoySklad invoice appeared; retry lookup on the same order")
                await _claim_invoice_post(session, order)
            optimizations = {"prefetched_order": remote, "before_create": before_create}
        try:
            invoiceout_result = await moysklad_client.resolve_or_sync_invoiceout(
                existing_invoiceout_id=order.moysklad_invoiceout_id, external_code=invoiceout_external_code,
                sync_id=invoiceout_sync_id, name=_invoiceout_name(order), organization_id=organization_id,
                counterparty_id=counterparty_result.counterparty_id, positions=positions,
                customerorder_id=customerorder_result.customerorder_id, moment=order.created_at,
                description=_build_order_description(order), store=refs["store"], sales_channel=refs["sales_channel"],
                attributes=invoice_attributes, create_if_missing=bool(channel) or (
                    not settlement and _is_intellectmoney_payment(order)), **optimizations)
        except httpx.HTTPStatusError as exc:
            if send_mode != "legacy" and _rejected_post(exc, "invoiceout"):
                order.checkout_snapshot = {**order.checkout_snapshot, "ms_invoice_post_status": "rejected"}
                await session.commit()
            raise
        if channel:
            from src.app.services.orders.payment_attempt import PaymentDocuments
            documents = PaymentDocuments(moysklad_client, expand_invoices=True)
            linked_order = await documents.order(customerorder_result.customerorder_id)
            verify_owned_document(order, linked_order)
            iid = invoiceout_result.invoiceout_id
            if (entity_id(linked_order) != customerorder_result.customerorder_id
                    or [entity_id(r) for r in linked_order.get("invoicesOut") or []] != [iid]):
                raise HTTPException(409, "App invoice link not confirmed; reconciliation required")
            linked_invoice = await documents.invoice(iid)
            verify_owned_document(order, linked_invoice, invoice=True)
            if (entity_id(linked_invoice) != iid or entity_id(linked_invoice.get("customerOrder")) != entity_id(linked_order)
                    or entity_id(linked_invoice["rate"]["currency"]) != await verify_ruble_currency(moysklad_client, linked_order)):
                raise HTTPException(409, "App invoice does not match its order")

    needs_commit = False
    if order.moysklad_customerorder_id != customerorder_result.customerorder_id:
        order.moysklad_customerorder_id = customerorder_result.customerorder_id
        order.moysklad_customerorder_number = optional_str(customerorder_result.name)
        needs_commit = True
    if invoiceout_result is not None and order.moysklad_invoiceout_id != invoiceout_result.invoiceout_id:
        order.moysklad_invoiceout_id = invoiceout_result.invoiceout_id
        if uses_amgroup(order):
            from src.app.services.orders.amgroup_checkout import queue_amgroup_sync
            await queue_amgroup_sync(session, order, f"invoice:{order.moysklad_invoiceout_id}")
        needs_commit = True
    if needs_commit:
        await session.flush()
        await session.commit()

    if standard_export and not uses_amgroup(order):
        from src.app.services.orders.crm import sync_moysklad_document_links
        await sync_moysklad_document_links(order, customerorder_name=customerorder_result.name,
                                            invoice_name=invoiceout_result.name if invoiceout_result else None)

    return MoySkladOrderSyncResult(enabled=True, counterparty=counterparty_result, customerorder=customerorder_result, invoiceout=invoiceout_result,)


async def sync_order_to_moysklad_safe(session: AsyncSession, *, order: Order, user: User) -> MoySkladOrderSyncResult:
    order_id = int(order.__dict__.get("id") or order.id)
    try:
        result = await sync_order_to_moysklad(session, order=order, user=user)
        if result.skipped_reason:
            if result.enabled:
                await _record_automatic_order_sync(
                    session,
                    order_id=order_id,
                    status="queued",
                    error=f"MoySklad order sync skipped: {result.skipped_reason}",
                    counters=result.as_dict(),
                    enqueue=True,
                )
        else:
            await _record_automatic_order_sync(
                session,
                order_id=order_id,
                status="success",
                counters=result.as_dict(),
            )
        return result
    except CounterpartyReviewRequired as error:
        # The manager alert has already been committed. A background retry
        # cannot decide ownership, so leave the run available for manual retry.
        await _record_automatic_order_sync(session, order_id=order_id, status="error", error=error.detail)
        return MoySkladOrderSyncResult(enabled=MOY_SKLAD_ORDER_SYNC_ENABLED, skipped_reason="identity_review")
    except Exception as error:
        order_id = order.__dict__.get("id")
        user_id = user.__dict__.get("id")
        requires_rollback = not session.is_active
        if requires_rollback:
            try: await session.rollback()
            except Exception: log.exception("MoySklad rollback after sync failure also failed order_id=%s user_id=%s", order_id, user_id)
        log.exception("MoySklad order sync failed order_id=%s user_id=%s rollback=%s", order_id, user_id, requires_rollback)
        try:
            await _record_automatic_order_sync(
                session,
                order_id=int(order_id or order.id),
                status="queued",
                error=str(error)[:8000] or error.__class__.__name__,
                enqueue=True,
                retry_error=error,
            )
        except Exception: log.exception("Failed to queue MoySklad order sync retry order_id=%s", order_id)
        return MoySkladOrderSyncResult(enabled=MOY_SKLAD_ORDER_SYNC_ENABLED, skipped_reason="sync_error")


async def _record_automatic_order_sync(session: AsyncSession, *, order_id: int, status: str, counters: dict[str, Any] | None = None, error: str | None = None, enqueue: bool = False, retry_error: Exception | None = None,) -> IntegrationRun:
    idempotency_key = f"order:auto:moysklad:{order_id}"
    existing = (await session.execute(select(IntegrationRun).where(IntegrationRun.idempotency_key == idempotency_key))).scalar_one_or_none()
    if existing is not None: return existing

    delay = 0
    if enqueue:
        from src.app.services.admin.jobs import retry_delay_for_error
        from src.app.services.orders.checkout_lifecycle import WINDOW
        delay = max(60, retry_delay_for_error(retry_error, 1)) if retry_error is not None else 60
        # At the deadline the worker expires the intent without another remote attempt.
        delay = min(delay, int(WINDOW.total_seconds()))
    now = datetime.now(timezone.utc)
    run = IntegrationRun(provider="moysklad", operation="moysklad_order_sync", status=status, target_type="order", target_id=str(order_id), attempts=0, max_attempts=3, counters_json=jsonable_encoder(counters or {}), error=error, idempotency_key=idempotency_key, started_at=now, finished_at=now if status in {"success", "error"} else None, next_attempt_at=now + timedelta(seconds=delay) if enqueue else None,)
    session.add(run)
    await session.flush()
    await session.commit()
    if enqueue:
        try:
            from src.app.services.admin.jobs import enqueue_integration_run

            await enqueue_integration_run(run.id, delay_seconds=delay)
        except Exception as enqueue_error:
            run.status = "queued"
            run.error = f"Failed to enqueue MoySklad retry: {enqueue_error}"[:8000]
            run.finished_at = None
            await session.commit()
            raise
    return run
