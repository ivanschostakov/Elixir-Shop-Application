from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

CommunityAccessState = Literal["granted", "telegram_link_required", "membership_required", "temporarily_unavailable"]
CommunityDeliveryStatus = Literal["queued", "sending", "sent", "failed", "delivery_unknown"]


class CommunityGroupRead(BaseModel):
    title: str
    image_url: str | None = None


class CommunityStatusRead(BaseModel):
    enabled: bool
    access: CommunityAccessState
    group: CommunityGroupRead | None = None
    action_url: str | None = None


class CommunityAuthorRead(BaseModel):
    id: int
    full_name: str
    avatar_url: str | None = None
    is_current_user: bool = False


class CommunityAttachmentRead(BaseModel):
    id: int
    kind: Literal["image", "document"]
    filename: str
    mime_type: str | None = None
    size_bytes: int
    media_url: str | None = None
    available_in_telegram: bool = False


class CommunityReplyPreviewRead(BaseModel):
    id: int
    author_id: int | None = None
    author_name: str
    text: str


class CommunityReactionRead(BaseModel):
    emoji: str
    count: int = Field(ge=1)
    reacted_by_me: bool = False


class CommunityReactionTogglePayload(BaseModel):
    emoji: str = Field(min_length=1, max_length=16)


class CommunityMessageRead(BaseModel):
    id: int
    topic_id: int
    author: CommunityAuthorRead
    text: str
    attachments: list[CommunityAttachmentRead] = Field(default_factory=list)
    reply_to: CommunityReplyPreviewRead | None = None
    reactions: list[CommunityReactionRead] = Field(default_factory=list)
    unsupported_type: str | None = None
    telegram_url: str | None = None
    delivery_status: CommunityDeliveryStatus
    is_edited: bool = False
    is_deleted: bool = False
    can_react: bool = True
    can_edit: bool = False
    can_delete: bool = False
    edited_at: datetime | None = None
    created_at: datetime


class CommunityMessagePageRead(BaseModel):
    blocked_author_ids: list[int] = Field(default_factory=list)
    messages: list[CommunityMessageRead]
    has_more: bool = False
    oldest_id: int | None = None
    newest_id: int | None = None
    sync_cursor: datetime
    sync_cursor_id: int = 0


class CommunityTopicRead(BaseModel):
    id: int
    name: str
    icon_color: int | None = None
    icon_custom_emoji_id: str | None = None
    is_closed: bool
    last_message: CommunityMessageRead | None = None
    unread_count: int = 0


class CommunityNotificationSettingsRead(BaseModel):
    muted: bool = True
    muted_topic_ids: list[int] = Field(default_factory=list)


class CommunityNotificationUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    muted: bool = Field(strict=True)


class CommunityTopicListRead(BaseModel):
    notifications: CommunityNotificationSettingsRead = Field(default_factory=CommunityNotificationSettingsRead)
    blocked_author_ids: list[int] = Field(default_factory=list)
    topics: list[CommunityTopicRead]
    total_unread: int = 0


class CommunityMarkReadPayload(BaseModel):
    last_message_id: int = Field(ge=1)


class CommunityMarkReadResponse(BaseModel):
    ok: bool = True


class CommunityMessageEditPayload(BaseModel):
    text: str = Field(min_length=1, max_length=4096)


class CommunityReportPayload(BaseModel):
    reason: Literal["spam", "harassment", "dangerous_content", "inappropriate_content", "other"]
    details: str = Field(default="", max_length=1000)


class CommunityReportReceipt(BaseModel):
    id: int
    status: Literal["pending", "dismissed", "removed"]
