from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from config import TELEGRAM_COMMUNITY_CHAT_ID, TELEGRAM_COMMUNITY_ENABLED, ufa_now
from src.database.models import CommunityTelegramCommandCleanup
from src.integrations.telegram import TelegramBotAPIError, TelegramBotClient, get_telegram_bot_client

from .common import log
from .telegram_helpers import _telegram_message_is_already_absent


async def schedule_reaction_command_cleanup(db: AsyncSession, *, chat_id: int, message_id: int) -> None:
    statement = insert(CommunityTelegramCommandCleanup).values(
        telegram_chat_id=chat_id, telegram_message_id=message_id, delete_at=ufa_now() + timedelta(seconds=15),
    ).on_conflict_do_nothing()
    await db.execute(statement)


async def delete_next_reaction_command(
    db: AsyncSession, *, telegram_client: TelegramBotClient | None = None,
) -> bool:
    if not TELEGRAM_COMMUNITY_ENABLED or not TELEGRAM_COMMUNITY_CHAT_ID:
        return False
    job = await db.scalar(
        select(CommunityTelegramCommandCleanup).where(
            CommunityTelegramCommandCleanup.telegram_chat_id == TELEGRAM_COMMUNITY_CHAT_ID,
            CommunityTelegramCommandCleanup.delete_at <= ufa_now(),
        ).order_by(CommunityTelegramCommandCleanup.delete_at).limit(1).with_for_update(skip_locked=True)
    )
    if job is None:
        return False
    client = telegram_client or get_telegram_bot_client()
    try:
        await client.call(
            "deleteMessage", data={"chat_id": job.telegram_chat_id, "message_id": job.telegram_message_id}, timeout=5.0,
        )
    except (TelegramBotAPIError, TimeoutError, OSError) as exc:
        retry_after = None
        retryable = True
        if isinstance(exc, TelegramBotAPIError):
            retry_after = exc.retry_after
            retryable = bool(exc.retryable or retry_after)
        if retryable and job.attempts < 5:
            job.attempts += 1
            job.delete_at = ufa_now() + timedelta(seconds=max(retry_after or 5 * job.attempts, 1))
            await db.commit()
            return True
        if not isinstance(exc, TelegramBotAPIError) or not _telegram_message_is_already_absent(exc):
            log.warning("Telegram reaction command cleanup failed message_id=%s", job.telegram_message_id)
    await db.delete(job)
    await db.commit()
    return True
