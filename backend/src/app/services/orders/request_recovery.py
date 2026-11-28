"""Durable authenticated checkout mapping. Neither lookup nor replay submits work."""
import asyncio
from contextlib import asynccontextmanager
from hashlib import sha256
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from src.database.crud import get_order_by_id
from src.database.models import Order
from src.database.models.orders.order import OrderCheckoutRequest


WAIT_SECONDS = 1.0


@asynccontextmanager
async def checkout_request_session(auth_db: AsyncSession, key: OrderCheckoutRequest):
    # Release the authentication connection before waiting. Pin one connection:
    # a registration/profile commit must not release the checkout lock.
    await auth_db.close()
    digest = sha256(f"checkout-request:{key.user_id}:{key.request_id}".encode()).digest()
    params = {"key": int.from_bytes(digest[:8], "big", signed=True)}
    timeout = asyncio.timeout(WAIT_SECONDS)
    delay = .05
    try:
        async with timeout:
            while True:
                async with auth_db.bind.connect() as conn:
                    maybe_locked = False
                    try:
                        async with AsyncSession(bind=conn, expire_on_commit=False, autoflush=False) as db:
                            order = await recover_order(db, key.user_id, key.request_id, terms=key.terms)
                            if order is None:
                                maybe_locked = True  # Also clean up if the lock reply is lost.
                                maybe_locked = await db.scalar(text("SELECT pg_try_advisory_lock(:key)"), params)
                                if maybe_locked:
                                    order = await recover_order(db, key.user_id, key.request_id, terms=key.terms)
                            if order is not None or maybe_locked:
                                timeout.reschedule(None)  # Only the wait is bounded, never the creator.
                                yield db, order
                                return
                    finally:
                        if maybe_locked and not conn.invalidated:
                            try:
                                await conn.execute(text("SELECT pg_advisory_unlock(:key)"), params)
                            except BaseException:
                                await conn.invalidate()
                                raise
                await asyncio.sleep(delay)  # No connection checked out while a duplicate waits.
                delay = min(.25, delay * 2)
    except TimeoutError:
        if not timeout.expired():
            raise
        raise HTTPException(409, {"code": "checkout_request_in_progress", "retry_after_seconds": 1},
                            headers={"Retry-After": "1"}) from None


async def recover_order(db: AsyncSession, user_id: int, request_id: UUID, *, terms: dict | None = None) -> Order | None:
    stored = await db.get(OrderCheckoutRequest, (user_id, request_id))
    if stored is None:
        return None
    if terms is not None and stored.terms != terms:
        raise HTTPException(409, {"code": "checkout_request_conflict", "message": "Checkout request terms differ"})
    order = await get_order_by_id(db, stored.order_id, user_id=user_id)
    if order is None:
        raise HTTPException(404, "Order not found")
    return order


async def bind_checkout_request(db: AsyncSession, order: Order, key: OrderCheckoutRequest | None):
    if key is not None:
        key.order_id = order.id
        db.add(key)
        await db.flush()
