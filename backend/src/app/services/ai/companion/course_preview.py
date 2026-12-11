import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException
from jose import JWTError, jwt

from config import AI_CHAT_ACTION_SECRET


def course_digest(data) -> str:
    encoded = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    return hmac.new(AI_CHAT_ACTION_SECRET.encode(), b"mentor-course:" + encoded, hashlib.sha256).hexdigest()


def sign_course_preview(kind: str, user_id: int, profile_id: int, **claims) -> str:
    return jwt.encode({
        **claims, "sub": str(user_id), "profile": profile_id, "type": kind, "aud": "mentor-course",
        "exp": datetime.now(timezone.utc) + timedelta(hours=1),
    }, AI_CHAT_ACTION_SECRET, algorithm="HS256")


def read_course_preview(token: str, kind: str, user_id: int, profile_id: int) -> dict:
    try:
        claims = jwt.decode(token, AI_CHAT_ACTION_SECRET, algorithms=["HS256"], audience="mentor-course")
        if claims.get("type") == kind and claims.get("sub") == str(user_id) and claims.get("profile") == profile_id:
            return claims
    except JWTError:
        pass
    raise HTTPException(409, "Подборка устарела. Получите новое предложение.")


def course_plan_digest(answers, focus, catalog_plan, tracking_plan, presentation=None, intake_proposal=None) -> str:
    return course_digest({
        "answers": answers.model_dump(mode="json"),
        "focus": focus,
        "catalog_plan": catalog_plan.model_dump(mode="json"),
        "tracking_plan": tracking_plan.model_dump(mode="json"),
        **({"presentation": presentation.model_dump(mode="json")} if presentation is not None else {}),
        **({"intake_proposal": intake_proposal.model_dump(mode="json")} if intake_proposal is not None else {}),
    })
