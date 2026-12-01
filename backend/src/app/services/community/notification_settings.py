from fastapi import HTTPException
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from config import TELEGRAM_COMMUNITY_CHAT_ID
from src.database.models import CommunityNotificationMute, CommunityTopic, User
from src.database.schemas.community import CommunityNotificationSettingsRead


async def get_community_notification_settings(db: AsyncSession, *, user: User) -> CommunityNotificationSettingsRead:
    rows = (await db.execute(select(CommunityNotificationMute.topic_id, CommunityNotificationMute.muted).where(
        CommunityNotificationMute.user_id == user.id,
        CommunityNotificationMute.telegram_chat_id == TELEGRAM_COMMUNITY_CHAT_ID,
    ))).all()
    return CommunityNotificationSettingsRead(
        muted=next((muted for topic_id, muted in rows if topic_id is None), True),
        muted_topic_ids=sorted(topic_id for topic_id, muted in rows if topic_id is not None and muted),
    )


async def set_community_notification_muted(db: AsyncSession, *, user: User, muted: bool, topic_id: int | None = None) -> CommunityNotificationSettingsRead:
    if not TELEGRAM_COMMUNITY_CHAT_ID:
        raise HTTPException(404, "Community is unavailable")
    # Serialize concurrent switches from different devices and duplicate requests.
    await db.execute(select(User.id).where(User.id == user.id).with_for_update())
    if topic_id is not None:
        topic = await db.get(CommunityTopic, topic_id)
        if topic is None or topic.telegram_chat_id != TELEGRAM_COMMUNITY_CHAT_ID or topic.is_deleted or topic.is_hidden:
            raise HTTPException(404, "Community topic not found")
    scope = (CommunityNotificationMute.user_id == user.id,
        CommunityNotificationMute.telegram_chat_id == TELEGRAM_COMMUNITY_CHAT_ID,
        CommunityNotificationMute.topic_id == topic_id)
    if muted or topic_id is None:
        existing = (await db.execute(select(CommunityNotificationMute).where(*scope))).scalar_one_or_none()
        if existing is None:
            db.add(CommunityNotificationMute(user_id=user.id, telegram_chat_id=TELEGRAM_COMMUNITY_CHAT_ID, topic_id=topic_id, muted=muted))
        else:
            existing.muted = muted
    else:
        await db.execute(delete(CommunityNotificationMute).where(*scope))
    await db.commit()
    return await get_community_notification_settings(db, user=user)
