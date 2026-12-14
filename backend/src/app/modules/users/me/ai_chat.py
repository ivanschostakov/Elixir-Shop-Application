from typing import TYPE_CHECKING, Literal
from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from sqlalchemy.ext.asyncio import AsyncSession
from starlette import status

from config import AI_CHAT_MAX_AUDIO_BYTES
from src.app.modules.auth.dependencies import get_current_user, trace_current_user_ai
from src.app.modules.users.me.ai_maintenance import maintenance_chat, require_ai_expert_online
from src.app.modules.users.me.schemas import (
    AIChatActionPayload,
    AIChatActionResponse,
    AIChatResponse,
    AIChatTranscriptionResponse,
    AIChatTurnMetaRead,
)
from src.app.services.app_integrity import require_app_integrity
from src.app.services.ai.chat import perform_user_ai_chat_action, send_user_chat_message
from src.app.services.ai.security import ensure_app_ai_access, record_app_ai_activity
from src.app.services.ai.data_consent import AIDataConsentPayload, get_ai_data_consent, set_ai_data_consent, require_ai_data_consent
from src.app.services.basket import _get_serialized_basket
from src.app.services.upload_limits import read_upload_file_limited
from src.database.crud.ai.chat import get_ai_chat_by_user_id
from src.database import get_db
from src.database.models import User
from src.integrations.ai import get_professor_client

if TYPE_CHECKING:
    from src.integrations.ai.client import ProfessorClient

ai_chat_router = APIRouter(prefix="/ai-chat", tags=["ai_chat"], dependencies=[Depends(trace_current_user_ai)])


@ai_chat_router.get("/data-consent")
async def read_ai_data_consent(db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user)):
    return await get_ai_data_consent(db, current_user.id)


@ai_chat_router.post("/data-consent")
async def update_ai_data_consent(payload: AIDataConsentPayload, db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user)):
    return await set_ai_data_consent(db, current_user.id, payload)


@ai_chat_router.get("/attachments/{attachment_id}")
async def download_private_attachment(attachment_id: int, db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user)):
    from pathlib import Path
    from fastapi.responses import FileResponse
    from sqlalchemy import select
    from src.database.models import Attachment, AIMessage
    attachment = (await db.execute(select(Attachment).join(AIMessage).where(Attachment.id == attachment_id, AIMessage.user_id == current_user.id))).scalar_one_or_none()
    if attachment is None or not Path(attachment.path).is_file():
        raise HTTPException(404, "Вложение не найдено")
    return FileResponse(attachment.path, media_type=attachment.mime_type or "application/octet-stream", filename=attachment.original_filename or attachment.filename, headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})


@ai_chat_router.get("", response_model=AIChatResponse, status_code=status.HTTP_200_OK)
async def get_my_ai_chat(db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user), _app_integrity: None = Depends(require_app_integrity("ai-chat:read"))) -> AIChatResponse:
    if notice := maintenance_chat(current_user.id, "ordinary"):
        return notice
    chat = await get_ai_chat_by_user_id(db, current_user.id)
    return AIChatResponse(chat=chat, last_turn=None)


@ai_chat_router.post("", response_model=AIChatResponse, status_code=status.HTTP_200_OK)
async def send_my_ai_chat_message(request: Request, text: str = Form(...), attachments: list[UploadFile] | None = File(default=None), chat_mode: Literal["ordinary"] | None = Form(default=None), db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user), professor_client: "ProfessorClient" = Depends(get_professor_client), _app_integrity: None = Depends(require_app_integrity("ai-chat:send"))) -> AIChatResponse:
    if notice := maintenance_chat(current_user.id, "ordinary"):
        return notice
    await require_ai_data_consent(db, current_user.id)
    import config
    if config.AI_COMPANION_ENABLED and chat_mode != "ordinary":
        from src.app.services.ai.companion.service import profile_for
        profile = await profile_for(db, current_user.id)
        if profile and profile.enabled:
            raise HTTPException(409, "Используйте режим сопровождения в обновлённом мобильном приложении")
    normalized_text = text.strip()
    if not normalized_text: raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="text must not be empty")
    await ensure_app_ai_access(db, request=request, user=current_user)
    await record_app_ai_activity(
        db,
        request=request,
        user=current_user,
        event_type="message_requested",
        details={"message_length": len(normalized_text), "attachments_count": len(attachments or [])},
    )
    result = await send_user_chat_message(
        db, user=current_user, text=normalized_text, attachments=attachments, professor_client=professor_client,
        allow_commerce=True,
    )
    basket = await _get_serialized_basket(request, db, current_user) if result.basket_updated else None
    return AIChatResponse(chat=result.chat, last_turn=AIChatTurnMetaRead(**result.turn_meta), basket=basket)


@ai_chat_router.post("/actions", response_model=AIChatActionResponse, status_code=status.HTTP_200_OK)
async def perform_my_ai_chat_action(payload: AIChatActionPayload, request: Request, db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user), _app_integrity: None = Depends(require_app_integrity("ai-chat:action"))) -> AIChatActionResponse:
    await ensure_app_ai_access(db, request=request, user=current_user)
    await record_app_ai_activity(
        db,
        request=request,
        user=current_user,
        event_type="action_requested",
        details={"message_id": payload.message_id, "action_id": payload.action_id},
    )
    result = await perform_user_ai_chat_action(db, user=current_user, message_id=payload.message_id, action_id=payload.action_id, action_token=payload.action_token, quantity=payload.quantity)
    basket = await _get_serialized_basket(request, db, current_user) if result.basket_updated else None
    return AIChatActionResponse(chat=result.chat, last_turn=None, basket=basket, basket_item_id=result.basket_item_id)


@ai_chat_router.post("/transcribe", response_model=AIChatTranscriptionResponse, status_code=status.HTTP_200_OK)
async def transcribe_my_ai_chat_voice_message(request: Request, audio: UploadFile = File(...), db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user), professor_client: "ProfessorClient" = Depends(get_professor_client), _app_integrity: None = Depends(require_app_integrity("ai-chat:transcribe"))) -> AIChatTranscriptionResponse:
    require_ai_expert_online()
    await require_ai_data_consent(db, current_user.id)
    await ensure_app_ai_access(db, request=request, user=current_user)
    await record_app_ai_activity(db, request=request, user=current_user, event_type="transcription_requested")
    content = await read_upload_file_limited(audio, max_bytes=AI_CHAT_MAX_AUDIO_BYTES, label="Audio upload")
    if not content: raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="audio must not be empty")

    filename = (audio.filename or "voice.m4a").strip() or "voice.m4a"
    text = await professor_client.transcribe_audio_bytes(filename=filename, content=content)
    if not text: raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="audio could not be transcribed")
    return AIChatTranscriptionResponse(text=text)
