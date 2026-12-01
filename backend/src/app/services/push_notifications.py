import logging
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from config import EXPO_PUSH_API_URL, EXPO_PUSH_TIMEOUT_SECONDS
from src.database.crud import delete_user_push_token, get_user_push_tokens
from src.database.models import Order, UserPushToken
from src.database.models.orders.history import get_order_history_bucket, normalize_order_status
from src.database.models.orders.order import customer_order_number

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class ExpoPushBatchResult:
    accepted_tokens: frozenset[str]
    invalid_tokens: frozenset[str]
    failed_tokens: frozenset[str]

ORDER_STATUS_NOTIFICATION_BODIES = {
    "preparing": "Оформляем заказ. Готовность можно проверить в истории заказов.",
    "created": "Заказ создан. Мы уже взяли его в работу.",
    "invoice_sent": "Ожидаем оплату по заказу.",
    "paid": "Оплату получили. Спасибо за заказ.",
    "waiting_response": "Заказ уже обрабатывается.",
    "packaged": "Заказ упакован и готовится к отправке.",
    "sent": "Заказ передан в доставку.",
    "delivered": "Заказ доставлен.",
    "canceled": "Заказ отменен.",
    "completed": "Заказ завершен.",
    "refund_declined": "Возврат по заказу отклонен.",
}
ORDER_STATUS_PAYMENT_CODES = {"preparing", "created", "invoice_sent"}


def _build_order_status_body(order: Order) -> str:
    from .orders.checkout_readiness import customer_order_status
    status_code = customer_order_status(order)
    return ORDER_STATUS_NOTIFICATION_BODIES.get(status_code, f"Новый статус заказа: {order.status}")


def _build_order_status_data(order: Order) -> dict[str, Any]:
    from .orders.checkout_readiness import customer_order_status
    code = customer_order_status(order)
    return {
        "type": "order_status_changed",
        "order_id": order.id,
        "order_number": customer_order_number(order),
        "status": "Оформляем заказ" if code == "preparing" else order.status,
        "status_code": code,
        "history_bucket": get_order_history_bucket(order),
    }


def _normalize_route_path(path: str | None) -> str | None:
    if not path: return None
    normalized = path.strip()
    if not normalized: return None

    if "://" in normalized:
        parsed = urlsplit(normalized)
        normalized = parsed.path or "/"
    else: normalized = normalized.split("?", maxsplit=1)[0].split("#", maxsplit=1)[0]

    if not normalized.startswith("/"): normalized = f"/{normalized}"
    normalized = normalized.rstrip("/") or "/"
    return normalized


def _as_positive_int(value: Any) -> int | None:
    parsed_number = None
    if isinstance(value, int): parsed_number = value
    elif isinstance(value, str) and value.strip():
        try: parsed_number = int(value)
        except ValueError: parsed_number = None

    if parsed_number is None or parsed_number <= 0:
        return None
    return parsed_number


def _resolve_notification_redirect_path(data: dict[str, Any]) -> str | None:
    notification_type = data.get("type")
    if notification_type == "order_status_changed":
        status_code = data.get("status_code")
        if isinstance(status_code, str) and status_code in ORDER_STATUS_PAYMENT_CODES and _as_positive_int(data.get("order_id")):
            return "/payment"
        return "/profile-history"

    if notification_type in {"restock", "review_reminder"}:
        product_id = _as_positive_int(data.get("product_id"))
        if product_id is not None: return f"/products/{product_id}"
        return "/discover"

    if notification_type == "inactive_customer": return "/discover"
    if notification_type == "abandoned_cart": return "/basket"
    if notification_type == "reward_program_choice": return "/profile-discounts"
    if notification_type == "ai_reply": return "/chat"
    if notification_type == "community_message":
        topic_id = _as_positive_int(data.get("topic_id"))
        return f"/chat/community/{topic_id}" if topic_id else "/chat"
    return None


def _should_skip_push_for_current_path(*, current_path: str | None, data: dict[str, Any]) -> bool:
    redirect_path = _normalize_route_path(_resolve_notification_redirect_path(data))
    if redirect_path is None: return False
    return _normalize_route_path(current_path) == redirect_path


def _build_push_messages(push_tokens, *, title: str, body: str, data: dict[str, Any], channel_id: str = "default") -> list[dict[str, Any]]:
    return [{
        "to": push_token.expo_push_token,
        "title": title,
        "body": body,
        "data": data,
        "sound": "default",
        "channelId": channel_id,
    } for push_token in push_tokens]


async def _send_expo_push_messages(messages: list[dict[str, Any]]) -> ExpoPushBatchResult:
    if not messages:
        return ExpoPushBatchResult(frozenset(), frozenset(), frozenset())
    async with httpx.AsyncClient(timeout=EXPO_PUSH_TIMEOUT_SECONDS) as client:
        response = await client.post(EXPO_PUSH_API_URL, json=messages, headers={
            "Accept": "application/json",
            "Accept-Encoding": "gzip, deflate",
            "Content-Type": "application/json",
        })
        response.raise_for_status()
        payload = response.json()

    message_tokens = {
        str(message["to"])
        for message in messages
        if isinstance(message.get("to"), str)
    }
    accepted_tokens: set[str] = set()
    invalid_tokens: set[str] = set()
    failed_tokens: set[str] = set()
    tickets = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(tickets, list):
        log.warning("Expo push response is missing ticket data: %s", payload)
        return ExpoPushBatchResult(
            accepted_tokens=frozenset(),
            invalid_tokens=frozenset(),
            failed_tokens=frozenset(message_tokens),
        )

    for message, ticket in zip(messages, tickets, strict=False):
        token = message.get("to")
        if not isinstance(token, str):
            continue
        if not isinstance(ticket, dict):
            failed_tokens.add(token)
            continue
        details = ticket.get("details")
        error_code = details.get("error") if isinstance(details, dict) else None
        if error_code == "DeviceNotRegistered":
            invalid_tokens.add(token)
            failed_tokens.add(token)
            continue
        if ticket.get("status") == "ok":
            accepted_tokens.add(token)
        else:
            failed_tokens.add(token)
            log.warning("Expo push notification error: %s", ticket)

    accounted_tokens = accepted_tokens | failed_tokens
    failed_tokens.update(message_tokens - accounted_tokens)
    return ExpoPushBatchResult(
        accepted_tokens=frozenset(accepted_tokens),
        invalid_tokens=frozenset(invalid_tokens),
        failed_tokens=frozenset(failed_tokens),
    )


def _coerce_push_batch_result(
    result: ExpoPushBatchResult | set[str],
    messages: list[dict[str, Any]],
) -> ExpoPushBatchResult:
    if isinstance(result, ExpoPushBatchResult):
        return result
    # Backward-compatible with older tests/adapters where the result contained
    # only invalid tokens: every other submitted token was accepted by Expo.
    submitted = {
        str(message["to"])
        for message in messages
        if isinstance(message.get("to"), str)
    }
    invalid = frozenset(result)
    return ExpoPushBatchResult(
        accepted_tokens=frozenset(submitted - invalid),
        invalid_tokens=invalid,
        failed_tokens=invalid,
    )


async def _delete_invalid_push_tokens(session: AsyncSession, *, push_tokens, invalid_tokens: set[str], commit: bool = True) -> None:
    if not invalid_tokens: return
    removed_any = False
    for push_token in push_tokens:
        if push_token.expo_push_token not in invalid_tokens: continue
        await delete_user_push_token(session, push_token, commit=False)
        removed_any = True

    if removed_any and commit: await session.commit()


async def send_push_to_user(session: AsyncSession, *, user_id: int, title: str, body: str, data: dict[str, Any], channel_id: str = "default", checkout_result: bool = False) -> bool:
    push_tokens = await get_user_push_tokens(session, user_id=user_id)
    if not push_tokens: return False

    target_push_tokens = [push_token for push_token in push_tokens if checkout_result or not _should_skip_push_for_current_path(current_path=push_token.current_path, data=data)]
    if not target_push_tokens: return False

    messages = _build_push_messages(target_push_tokens, title=title, body=body, data=data, channel_id=channel_id)
    result = _coerce_push_batch_result(await _send_expo_push_messages(messages), messages)
    await _delete_invalid_push_tokens(
        session,
        push_tokens=target_push_tokens,
        invalid_tokens=set(result.invalid_tokens),
    )
    if checkout_result and not result.accepted_tokens and result.failed_tokens:
        raise RuntimeError("Checkout notification push was not accepted")
    return bool(result.accepted_tokens)


async def send_push_to_users(session: AsyncSession, *, user_ids: list[int], title: str, body: str, data: dict[str, Any], channel_id: str = "default") -> bool:
    normalized_user_ids = sorted({int(user_id) for user_id in user_ids if int(user_id) > 0})
    if not normalized_user_ids:
        return False
    push_tokens = list((await session.execute(
        select(UserPushToken)
        .where(UserPushToken.user_id.in_(normalized_user_ids))
        .order_by(UserPushToken.updated_at.desc(), UserPushToken.id.desc())
    )).scalars().all())
    target_push_tokens = [push_token for push_token in push_tokens if not _should_skip_push_for_current_path(current_path=push_token.current_path, data=data)]
    if not target_push_tokens:
        return False
    messages = _build_push_messages(target_push_tokens, title=title, body=body, data=data, channel_id=channel_id)
    accepted_tokens: set[str] = set()
    invalid_tokens: set[str] = set()
    # Expo accepts at most 100 notification messages per request. Keep one
    # logical community event durable while safely fanning it out in chunks.
    for offset in range(0, len(messages), 100):
        chunk = messages[offset:offset + 100]
        result = _coerce_push_batch_result(await _send_expo_push_messages(chunk), chunk)
        accepted_tokens.update(result.accepted_tokens)
        invalid_tokens.update(result.invalid_tokens)
    # The outbox processor owns this transaction and its row locks. Do not
    # commit here or another worker could claim the same event mid-delivery.
    await _delete_invalid_push_tokens(session, push_tokens=target_push_tokens, invalid_tokens=invalid_tokens, commit=False)
    return bool(accepted_tokens)


async def send_order_status_change_notification(session: AsyncSession, order: Order) -> None:
    try: await send_push_to_user(session, user_id=order.user_id, title=f"Заказ №{customer_order_number(order)}", body=_build_order_status_body(order), data=_build_order_status_data(order))
    except Exception as e: log.exception(f"Failed to send order status notification for order: {e} %s", order.order_number)
    return None


async def send_order_status_change_notification_if_needed(session: AsyncSession, *, previous_status: str | None, order: Order) -> None:
    if normalize_order_status(previous_status) == normalize_order_status(order.status): return
    await send_order_status_change_notification(session, order)
