import hmac
import json

from cryptography.fernet import Fernet, InvalidToken
from fastapi import HTTPException
from pydantic import ValidationError

import config
from .schemas import HealthNotes


def cipher():
    try:
        return Fernet(config.AI_COMPANION_HEALTH_KEY.encode("ascii"))
    except (UnicodeError, ValueError):
        return None


def require_cipher():
    if (value := cipher()) is None:
        raise HTTPException(503, "Медицинские записи пока недоступны")
    return value


def fingerprint(payload: bytes):
    require_cipher()
    return hmac.digest(config.AI_COMPANION_HEALTH_KEY.encode("ascii"), b"health-notes/action:" + payload, "sha256").hex()


def read(value: str | None):
    engine = require_cipher()
    if not value:
        return HealthNotes()
    try:
        record = json.loads(engine.decrypt(value.encode("ascii")))
        return HealthNotes.model_validate(record["notes"])
    except (InvalidToken, UnicodeError, ValueError, KeyError, TypeError, ValidationError):
        raise HTTPException(503, "Не удалось открыть медицинские записи") from None


def write(previous, updates, consent, now):
    if updates is None:
        return None
    if consent != "health-notes-v1":
        raise HTTPException(422, "Подтвердите сохранение медицинских данных")
    notes = {**read(previous).model_dump(), **updates.model_dump(exclude_unset=True)}
    if not any(notes.values()):
        return None
    record = json.dumps({"notes": notes, "consent": consent, "saved_at": now.isoformat()}, ensure_ascii=False)
    return require_cipher().encrypt(record.encode("utf-8")).decode("ascii")
