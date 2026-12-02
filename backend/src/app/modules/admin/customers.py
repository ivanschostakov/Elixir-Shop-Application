import logging
import shutil
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload, selectinload
from starlette import status

from config import SUPPORT_MEDIA_DIR, ufa_now
from src.app.modules.admin.helpers import ensure_not_stale
from src.app.modules.admin.schemas import (
    AdminNoteCreate,
    AdminNoteRead,
    AdminPage,
    CustomerAttributionRead,
    CustomerConsentRead,
    CustomerDeletePayload,
    CustomerDetail,
    CustomerDeviceRead,
    CustomerEventRead,
    CustomerListItem,
    CustomerMarketingProfileRead,
    CustomerPushTestRead,
    CustomerStatusPayload,
)
from src.app.services.admin import AdminContext, add_admin_audit, require_permission
from src.app.services.admin.customer_counterparty import (
    CounterpartyLinkPayload,
    CounterpartyLinkResult,
    CounterpartySearchResult,
    search_counterparties,
    stage_counterparty_link,
)
from src.app.services.admin.customer_finance import (
    CustomerAmoCRMFinance,
    CustomerMoySkladFinance,
    get_customer_amocrm_finance,
    get_customer_moysklad_finance,
)
from src.app.services.avatar_storage import remove_existing_avatars
from src.database import get_db
from src.database.models import (
    Admin,
    AdminNote,
    Basket,
    BasketItem,
    CustomerAttribution,
    CustomerConsent,
    CustomerMarketingProfile,
    CrmLead,
    CrmConversation,
    FavouredProduct,
    Order,
    OrderBenefitApplication,
    NotificationDispatch,
    ReferralProfile,
    Review,
    User,
    UserDevice,
    UserEvent,
    UserProductRecommendationSignal,
    UserPushToken,
    UserSession,
)
from src.app.services.push_notifications import send_push_to_user
from src.app.services.rate_limit import enforce_rate_limit

admin_customers_router = APIRouter(prefix="/customers", tags=["admin_customers"])
logger = logging.getLogger(__name__)


def _orders_aggregate():
    return select(
        Order.user_id.label("user_id"),
        func.count(Order.id).label("orders_count"),
        func.coalesce(func.sum(Order.grand_total).filter(Order.is_paid.is_(True), Order.is_canceled.is_(False)), 0).label("paid_total"),
        func.max(Order.created_at).label("last_order_at"),
    ).group_by(Order.user_id).subquery()


def _customer_item(user: User, orders_count, paid_total, last_order_at) -> CustomerListItem:
    return CustomerListItem(
        id=user.id,
        username=user.username,
        name=user.name,
        surname=user.surname,
        email=user.email,
        phone_number=user.phone_number,
        is_active=user.is_active,
        is_verified=user.is_verified,
        telegram_username=user.telegram_username,
        orders_count=int(orders_count or 0),
        paid_total=Decimal(paid_total or 0),
        last_order_at=last_order_at,
        last_active_at=user.last_active_at,
        created_at=user.created_at,
        updated_at=user.updated_at,
    )


def _event_read(event: UserEvent) -> CustomerEventRead:
    return CustomerEventRead(
        id=event.id,
        event_id=str(event.event_id),
        event_name=event.event_name,
        source=event.source,
        session_id=event.session_id,
        device_id=event.device_id,
        entity_type=event.entity_type,
        entity_id=event.entity_id,
        occurred_at=event.occurred_at,
        received_at=event.received_at,
        properties=event.properties_json or {},
        attribution=event.attribution_json or {},
    )


@admin_customers_router.get("", response_model=AdminPage[CustomerListItem])
async def list_customers(
    q: str | None = Query(default=None, max_length=100),
    is_active: bool | None = None,
    is_verified: bool | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    _: AdminContext = Depends(require_permission("customers.read")),
) -> AdminPage[CustomerListItem]:
    aggregate = _orders_aggregate()
    filters = []
    if q:
        pattern = f"%{q.strip()}%"
        filters.append(or_(
            User.username.ilike(pattern),
            User.email.ilike(pattern),
            User.phone_number.ilike(pattern),
            User.name.ilike(pattern),
            User.surname.ilike(pattern),
            User.telegram_username.ilike(pattern),
        ))
    if is_active is not None:
        filters.append(User.is_active.is_(is_active))
    if is_verified is not None:
        filters.append(User.is_verified.is_(is_verified))
    total = int((await db.execute(select(func.count(User.id)).where(*filters))).scalar_one())
    rows = (await db.execute(select(
        User,
        aggregate.c.orders_count,
        aggregate.c.paid_total,
        aggregate.c.last_order_at,
    ).outerjoin(aggregate, aggregate.c.user_id == User.id).where(*filters).order_by(User.created_at.desc(), User.id.desc()).offset(offset).limit(limit))).all()
    return AdminPage(items=[_customer_item(*row) for row in rows], total=total, limit=limit, offset=offset)


async def _get_customer_base(db: AsyncSession, customer_id: int):
    aggregate = _orders_aggregate()
    row = (await db.execute(select(
        User,
        aggregate.c.orders_count,
        aggregate.c.paid_total,
        aggregate.c.last_order_at,
    ).outerjoin(aggregate, aggregate.c.user_id == User.id).where(User.id == customer_id))).one_or_none()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer not found")
    return row


async def _customer_detail(db: AsyncSession, customer_id: int) -> CustomerDetail:
    user, orders_count, paid_total, last_order_at = await _get_customer_base(db, customer_id)
    base = _customer_item(user, orders_count, paid_total, last_order_at).model_dump()
    basket_row = (await db.execute(select(
        func.count(BasketItem.id),
        func.coalesce(func.sum(BasketItem.price * BasketItem.quantity), 0),
    ).select_from(Basket).outerjoin(BasketItem, BasketItem.basket_id == Basket.id).where(Basket.user_id == customer_id))).one()
    favourites = int((await db.execute(select(func.count(FavouredProduct.id)).where(FavouredProduct.user_id == customer_id))).scalar_one())
    push_tokens, last_push_token_at = (await db.execute(
        select(
            func.count(UserPushToken.id),
            func.max(UserPushToken.updated_at),
        ).where(UserPushToken.user_id == customer_id)
    )).one()
    referral = (await db.execute(select(ReferralProfile).where(ReferralProfile.user_id == customer_id))).scalar_one_or_none()
    signal_row = (await db.execute(select(
        func.coalesce(func.sum(UserProductRecommendationSignal.view_count), 0),
        func.coalesce(func.sum(UserProductRecommendationSignal.cart_quantity), 0),
    ).where(UserProductRecommendationSignal.user_id == customer_id))).one()
    notes = list((await db.execute(select(AdminNote).options(
        selectinload(AdminNote.author).joinedload(Admin.user),
    ).where(AdminNote.customer_user_id == customer_id).order_by(AdminNote.created_at.desc()))).scalars().all())
    profile = await db.get(CustomerMarketingProfile, customer_id)
    devices = list((await db.execute(
        select(UserDevice)
        .where(UserDevice.user_id == customer_id)
        .order_by(UserDevice.last_seen_at.desc(), UserDevice.id.desc())
    )).scalars().all())
    events = list((await db.execute(
        select(UserEvent)
        .where(UserEvent.user_id == customer_id)
        .order_by(UserEvent.occurred_at.desc(), UserEvent.id.desc())
        .limit(50)
    )).scalars().all())
    consents = list((await db.execute(
        select(CustomerConsent)
        .where(CustomerConsent.user_id == customer_id)
        .order_by(CustomerConsent.last_changed_at.desc(), CustomerConsent.id.desc())
    )).scalars().all())
    attribution = await db.get(CustomerAttribution, customer_id)
    last_push_dispatch_at = (await db.execute(
        select(func.max(NotificationDispatch.sent_at)).where(
            NotificationDispatch.user_id == customer_id,
        )
    )).scalar_one_or_none()
    permissions = {str(device.push_permission or "unknown").lower() for device in devices}
    push_tokens_count = int(push_tokens or 0)
    if push_tokens_count == 0:
        push_delivery_status = "no_token"
    elif permissions and permissions <= {"denied", "unavailable"}:
        push_delivery_status = "permission_denied"
    elif "granted" in permissions or not permissions:
        push_delivery_status = "ready"
    else:
        push_delivery_status = "unknown"

    return CustomerDetail(
        **base,
        contact_id=user.contact_id,
        moysklad_counterparty_id=str(user.moysklad_counterparty_id) if user.moysklad_counterparty_id else None,
        promo_code=user.promo_code,
        basket_items=int(basket_row[0] or 0),
        basket_total=Decimal(basket_row[1] or 0),
        favourites_count=favourites,
        push_tokens_count=push_tokens_count,
        push_delivery_status=push_delivery_status,
        push_reachable=push_delivery_status == "ready",
        last_push_token_at=last_push_token_at,
        last_push_dispatch_at=last_push_dispatch_at,
        referral_discount_base_total=referral.referral_discount_base_total if referral else Decimal("0.00"),
        referral_discount_percent=referral.current_discount_percent if referral else Decimal("0.00"),
        total_product_views=int(signal_row[0] or 0),
        total_cart_quantity=int(signal_row[1] or 0),
        marketing_profile=CustomerMarketingProfileRead.model_validate(profile, from_attributes=True) if profile else None,
        devices=[CustomerDeviceRead.model_validate(device, from_attributes=True) for device in devices],
        recent_events=[_event_read(event) for event in events],
        consents=[CustomerConsentRead.model_validate(consent, from_attributes=True) for consent in consents],
        attribution=CustomerAttributionRead.model_validate(attribution, from_attributes=True) if attribution else None,
        notes=[AdminNoteRead(
            id=note.id,
            body=note.body,
            author_name=(f"{note.author.user.name} {note.author.user.surname}".strip() if note.author else "Удалённый сотрудник"),
            created_at=note.created_at,
            updated_at=note.updated_at,
        ) for note in notes],
    )


@admin_customers_router.post(
    "/{customer_id}/push-test",
    response_model=CustomerPushTestRead,
)
async def send_customer_push_test(
    customer_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    context: AdminContext = Depends(require_permission("customers.manage", write=True)),
) -> CustomerPushTestRead:
    user = await db.get(User, customer_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer not found")
    sent_at = ufa_now()
    accepted = await send_push_to_user(
        db,
        user_id=customer_id,
        title="Elixir Shop · тест push",
        body="Тестовое уведомление доставлено в сервис отправки.",
        data={"type": "admin_push_test"},
    )
    if accepted:
        db.add(NotificationDispatch(
            user_id=customer_id,
            type="admin_push_test",
            dedupe_key=f"admin:{context.user.id}:{sent_at.isoformat()}",
            payload_json={
                "title": "Elixir Shop · тест push",
                "body": "Тестовое уведомление доставлено в сервис отправки.",
                "requested_by_user_id": context.user.id,
            },
            sent_at=sent_at,
        ))
        await add_admin_audit(
            db,
            request,
            context,
            action="customer.push_test",
            entity_type="customer",
            entity_id=customer_id,
            after={"accepted": True, "sent_at": sent_at},
        )
        await db.commit()
        return CustomerPushTestRead(accepted=True, status="accepted", sent_at=sent_at)
    return CustomerPushTestRead(
        accepted=False,
        status="no_token",
        sent_at=None,
    )


@admin_customers_router.get("/{customer_id}", response_model=CustomerDetail)
async def get_customer(
    customer_id: int,
    db: AsyncSession = Depends(get_db),
    _: AdminContext = Depends(require_permission("customers.read")),
) -> CustomerDetail:
    return await _customer_detail(db, customer_id)


@admin_customers_router.get("/{customer_id}/finance/moysklad", response_model=CustomerMoySkladFinance)
async def get_customer_moysklad(
    customer_id: int,
    response: Response,
    db: AsyncSession = Depends(get_db),
    _: AdminContext = Depends(require_permission("customers.read")),
    _orders: AdminContext = Depends(require_permission("orders.read")),
) -> CustomerMoySkladFinance:
    user = await db.get(User, customer_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer not found")
    response.headers["Cache-Control"] = "no-store"
    return await get_customer_moysklad_finance(user.moysklad_counterparty_id)


@admin_customers_router.get("/{customer_id}/moysklad/counterparties", response_model=CounterpartySearchResult)
async def find_customer_counterparties(
    customer_id: int,
    request: Request,
    response: Response,
    reference: str | None = Query(default=None, min_length=1, max_length=250),
    db: AsyncSession = Depends(get_db),
    _: AdminContext = Depends(require_permission("customers.read")),
    _orders: AdminContext = Depends(require_permission("orders.read")),
    context: AdminContext = Depends(require_permission("customers.manage")),
) -> CounterpartySearchResult:
    await enforce_rate_limit(request, scope="admin:moysklad:counterparty_lookup", limit=20, window_seconds=60, key=str(context.user.id))
    user = await db.get(User, customer_id)
    if user is None:
        raise HTTPException(404, "Customer not found")
    response.headers["Cache-Control"] = "no-store"
    return await search_counterparties(db, user, reference=reference)


@admin_customers_router.patch("/{customer_id}/moysklad/counterparty", response_model=CounterpartyLinkResult)
async def link_customer_counterparty(
    customer_id: int,
    payload: CounterpartyLinkPayload,
    request: Request,
    db: AsyncSession = Depends(get_db),
    _: AdminContext = Depends(require_permission("customers.read")),
    _orders: AdminContext = Depends(require_permission("orders.read")),
    context: AdminContext = Depends(require_permission("customers.manage", write=True)),
) -> CounterpartyLinkResult:
    await enforce_rate_limit(request, scope="admin:moysklad:counterparty_link", limit=10, window_seconds=60, key=str(context.user.id))
    user = await db.get(User, customer_id)
    if user is None:
        raise HTTPException(404, "Customer not found")
    candidate = await stage_counterparty_link(db, user, payload)
    await add_admin_audit(
        db, request, context, action="customer.moysklad_link", entity_type="customer", entity_id=customer_id,
        before={"moysklad_counterparty_id": None},
        after={"moysklad_counterparty_id": str(candidate.id), "matched_by": candidate.matched_by, "reason": payload.reason.strip()},
    )
    await db.commit()
    await db.refresh(user)
    return CounterpartyLinkResult(counterparty_id=candidate.id, updated_at=user.updated_at)


@admin_customers_router.get("/{customer_id}/finance/amocrm", response_model=CustomerAmoCRMFinance)
async def get_customer_amocrm(
    customer_id: int,
    response: Response,
    db: AsyncSession = Depends(get_db),
    _: AdminContext = Depends(require_permission("customers.read")),
    _orders: AdminContext = Depends(require_permission("orders.read")),
) -> CustomerAmoCRMFinance:
    user = await db.get(User, customer_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer not found")
    response.headers["Cache-Control"] = "no-store"
    return await get_customer_amocrm_finance(user.contact_id)


@admin_customers_router.get("/{customer_id}/events", response_model=AdminPage[CustomerEventRead])
async def list_customer_events(
    customer_id: int,
    event_name: str | None = Query(default=None, max_length=64),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    _: AdminContext = Depends(require_permission("customers.read")),
) -> AdminPage[CustomerEventRead]:
    if await db.get(User, customer_id) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer not found")
    filters = [UserEvent.user_id == customer_id]
    if event_name:
        filters.append(UserEvent.event_name == event_name.strip())
    total = int((await db.execute(select(func.count(UserEvent.id)).where(*filters))).scalar_one())
    events = list((await db.execute(
        select(UserEvent)
        .where(*filters)
        .order_by(UserEvent.occurred_at.desc(), UserEvent.id.desc())
        .offset(offset)
        .limit(limit)
    )).scalars().all())
    return AdminPage(items=[_event_read(event) for event in events], total=total, limit=limit, offset=offset)


@admin_customers_router.patch("/{customer_id}/status", response_model=CustomerDetail)
async def update_customer_status(
    customer_id: int,
    payload: CustomerStatusPayload,
    request: Request,
    db: AsyncSession = Depends(get_db),
    context: AdminContext = Depends(require_permission("customers.manage", write=True)),
) -> CustomerDetail:
    user = await db.get(User, customer_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer not found")
    ensure_not_stale(actual=user.updated_at, expected=payload.expected_updated_at)
    before = {"is_active": user.is_active, "updated_at": user.updated_at}
    user.is_active = payload.is_active
    if not payload.is_active:
        now = ufa_now()
        rows = list((await db.execute(select(UserSession).where(UserSession.user_id == customer_id, UserSession.revoked_at.is_(None)))).scalars().all())
        for session in rows:
            session.revoked_at = now
    await db.flush()
    await add_admin_audit(db, request, context, action="customer.status", entity_type="customer", entity_id=user.id, before=before, after={"is_active": user.is_active})
    await db.commit()
    return await _customer_detail(db, customer_id)


@admin_customers_router.delete("/{customer_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_customer(
    customer_id: int,
    payload: CustomerDeletePayload,
    request: Request,
    db: AsyncSession = Depends(get_db),
    context: AdminContext = Depends(require_permission("customers.delete", write=True)),
) -> None:
    user = await db.get(User, customer_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer not found")
    ensure_not_stale(actual=user.updated_at, expected=payload.expected_updated_at)

    conversation_ids = list((await db.execute(
        select(CrmConversation.id).where(CrmConversation.customer_user_id == customer_id)
    )).scalars().all())
    leads_count = int((await db.execute(
        select(func.count(CrmLead.id)).where(CrmLead.customer_user_id == customer_id)
    )).scalar_one())
    audit_snapshot = {
        "user_id": user.id,
        "orders_count": int((await db.execute(
            select(func.count(Order.id)).where(Order.user_id == customer_id)
        )).scalar_one()),
        "support_conversations_count": len(conversation_ids),
        "crm_leads_count": leads_count,
    }
    await add_admin_audit(
        db,
        request,
        context,
        action="customer.delete",
        entity_type="customer",
        entity_id=customer_id,
        before=audit_snapshot,
        after={"deleted": True},
    )
    await db.execute(delete(CrmLead).where(CrmLead.customer_user_id == customer_id))
    await db.execute(delete(OrderBenefitApplication).where(OrderBenefitApplication.user_id == customer_id))
    await db.execute(
        update(Review)
        .where(Review.user_id == customer_id)
        .values(user_id=None, guest_name="Удалённый пользователь", guest_email=None, submitter_ip=None)
    )
    await db.delete(user)
    await db.commit()

    try:
        remove_existing_avatars(customer_id)
        for conversation_id in conversation_ids:
            shutil.rmtree(SUPPORT_MEDIA_DIR / str(conversation_id), ignore_errors=True)
    except OSError:
        logger.warning("Failed to remove all customer media for user_id=%s", customer_id, exc_info=True)


@admin_customers_router.post("/{customer_id}/notes", response_model=AdminNoteRead, status_code=status.HTTP_201_CREATED)
async def create_customer_note(
    customer_id: int,
    payload: AdminNoteCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    context: AdminContext = Depends(require_permission("customers.notes", write=True)),
) -> AdminNoteRead:
    if await db.get(User, customer_id) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer not found")
    note = AdminNote(customer_user_id=customer_id, author_user_id=context.user.id, body=payload.body.strip())
    db.add(note)
    await db.flush()
    await add_admin_audit(db, request, context, action="customer.note.create", entity_type="customer", entity_id=customer_id, after={"note_id": note.id, "body": note.body})
    await db.commit()
    await db.refresh(note)
    return AdminNoteRead(id=note.id, body=note.body, author_name=f"{context.user.name} {context.user.surname}".strip(), created_at=note.created_at, updated_at=note.updated_at)
