from datetime import datetime, timezone
from typing import Literal

from fastapi import HTTPException

import config
from src.database.schemas import AIChatWithMessagesRead
from src.database.schemas.ai.message import AIMessageRead

from .schemas.ai_chat import AIChatResponse


NOTICE = (
    "Наш ИИ-эксперт временно недоступен — проводим технические доработки. "
    "Приносим извинения за неудобства! "
    "*По окончании техработ сообщим вам первыми.*\n\n"
    "Для расчётов по дозировке вы можете воспользоваться "
    "[**калькулятором на нашем сайте**](https://elixirpeptide.ru/calc/).\n\n"
    "Если необходимы дозировки пептидов — [ссылка здесь](https://elixirpeptide.ru/personal/dozirovki/?login=yes).\n\n"
    "За консультацией врача можно обратиться в приложении ElixirPeptide: "
    "откройте чат и выберите ветку «Врачебная консультация».\n\n"
    "📲 Скачать приложение:\n\n"
    "[Android — Google Play](https://play.google.com/store/apps/details?id=com.elixirpeptide.elixirpeptide)\n\n"
    "[iPhone — App Store](https://apps.apple.com/ru/app/elixir-peptide/id6817568156) "
    "или [наш чат в Telegram](https://t.me/peptide_rus).\n\n"
    "Спасибо за понимание! 💙"
)


def maintenance_chat(user_id: int, scope: Literal["ordinary", "mentor"]) -> AIChatResponse | None:
    if not config.AI_EXPERT_MAINTENANCE:
        return None
    now = datetime.now(timezone.utc)
    # Present the notice as an assistant turn to already-installed clients, without writing a chat to the database.
    message = AIMessageRead(
        id=-2_147_483_648, chat_id=user_id, user_id=user_id, text=NOTICE, sender="ai",
        created_at=now, updated_at=now,
    )
    return AIChatResponse(maintenance=True, chat=AIChatWithMessagesRead(
        id=user_id, user_id=user_id, scope=scope, conversation_id="maintenance",
        created_at=now, updated_at=now, messages=[message],
    ))


def require_ai_expert_online() -> None:
    if config.AI_EXPERT_MAINTENANCE:
        raise HTTPException(503, detail={"code": "ai_maintenance", "message": "Наш ИИ-эксперт временно недоступен — проводим технические доработки."})
