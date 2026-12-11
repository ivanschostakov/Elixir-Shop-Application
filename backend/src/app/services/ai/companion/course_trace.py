import json
import logging
from contextlib import contextmanager
from contextvars import ContextVar
from time import time
from uuid import uuid4

from openai import APIError, APIStatusError

import config

logger = logging.getLogger("openai.course_draft.trace")
_trace: ContextVar[tuple[int, str] | None] = ContextVar("course_draft_trace", default=None)
_protected_keys = {"authorization", "cookie", "set-cookie", "api_key", "access_token", "refresh_token",
                   "selection_token", "preview_token"}


def trace_enabled(user_id: int) -> bool:
    return user_id == config.AI_COURSE_DRAFT_TRACE_USER_ID and time() < config.AI_COURSE_DRAFT_TRACE_UNTIL


@contextmanager
def trace_course_draft(user_id: int):
    token = _trace.set((user_id, uuid4().hex))
    try:
        yield
    finally:
        _trace.reset(token)


def _decode_body(value):
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            pass
    return value


def _log_body(value):
    if isinstance(value, dict):
        return {
            key: "[redacted]" if key.lower() in _protected_keys
            else _log_body(_decode_body(item) if key in {"input", "text"} else item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_log_body(item) for item in value]
    return value


def log_course_draft(step, direction, body, *, status=None, call_id=None):
    if (trace := _trace.get()) is None:
        return
    user_id, trace_id = trace
    logger.info("Course draft %s %s | trace=%s | user_id=%s | call=%s | status=%s | body=\n%s",
                step, direction, trace_id, user_id, call_id, status,
                json.dumps(_log_body(body), ensure_ascii=False, indent=4, default=str))


async def trace_openai_call(step, resource, method, **body):
    if _trace.get() is None:
        return await getattr(resource, method)(**body)
    call_id = uuid4().hex
    log_course_draft(step, "request", body, call_id=call_id)
    try:
        raw = await getattr(resource.with_raw_response, method)(**body)
    except APIStatusError as error:
        error_body = _decode_body(error.response.text) if error.status_code not in {401, 403} else {"error": type(error).__name__}
        log_course_draft(step, "response", error_body, status=error.status_code, call_id=call_id)
        raise
    except (APIError, TimeoutError) as error:
        log_course_draft(step, "response", {"error": type(error).__name__}, call_id=call_id)
        raise
    log_course_draft(step, "response", _decode_body(raw.text), status=raw.status_code, call_id=call_id)
    return raw.parse()
