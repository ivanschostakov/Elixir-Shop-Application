import asyncio
import base64
import json
import logging
import os
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from email import policy
from email.parser import BytesParser
from logging.handlers import RotatingFileHandler
from pathlib import Path
from uuid import uuid4

import httpx
from openai import DefaultAsyncHttpxClient

import config


logger = logging.getLogger("openai.account_trace")
diagnostics = logging.getLogger(__name__)
SECRET_KEYS = {
    "authorization", "cookie", "set_cookie", "api_key", "x_api_key", "access_token", "refresh_token",
    "selection_token", "preview_token", "action_token", "client_secret", "token", "password",
}
EMBEDDED_JSON_KEYS = {"input", "text", "arguments", "output", "content"}


@dataclass(frozen=True)
class TraceScope:
    user_id: int
    route: str
    trace_id: str


_scope: ContextVar[TraceScope | None] = ContextVar("ai_account_trace", default=None)


@contextmanager
def trace_ai_account(user_id: int, route: str):
    scope = TraceScope(user_id, route, uuid4().hex) if user_id > 0 and user_id == config.AI_REQUEST_TRACE_USER_ID else None
    token = _scope.set(scope)
    try:
        yield
    finally:
        _scope.reset(token)


class PrivateTraceHandler(RotatingFileHandler):
    def _open(self):
        return open(self.baseFilename, self.mode, encoding=self.encoding, errors=self.errors,
                    opener=lambda path, flags: os.open(path, flags, 0o600))

    def handleError(self, record):
        diagnostics.warning("Could not write the private AI trace file")


def configure_trace_logging(logs_dir: Path, formatter: logging.Formatter):
    if config.AI_REQUEST_TRACE_USER_ID <= 0 or logger.handlers:
        return
    handler = PrivateTraceHandler(
        logs_dir / f"ai-account-{config.AI_REQUEST_TRACE_USER_ID}.log",
        maxBytes=64 * 1024 * 1024, backupCount=3, encoding="utf-8", delay=True,
    )
    handler.setFormatter(formatter)
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False


def _secret_key(key):
    return key.lower().replace("-", "_") in SECRET_KEYS


def _redact(value):
    if isinstance(value, dict):
        cleaned = {}
        for key, item in value.items():
            if _secret_key(key):
                cleaned[key] = "[redacted]"
                continue
            if key in EMBEDDED_JSON_KEYS and isinstance(item, str) and item.lstrip().startswith(("{", "[")):
                try:
                    item = json.loads(item)
                except ValueError:
                    pass
            cleaned[key] = _redact(item)
        return cleaned
    if isinstance(value, list):
        return [_redact(item) for item in value]
    return value


def _binary(data: bytes):
    return {"encoding": "base64", "bytes": len(data), "content": base64.b64encode(data).decode("ascii")}


def _body(data: bytes, content_type: str):
    if not data:
        return None
    if content_type.startswith("multipart/form-data"):
        message = BytesParser(policy=policy.default).parsebytes(
            f"Content-Type: {content_type}\r\n\r\n".encode() + data
        )
        if message.is_multipart():
            fields = []
            for part in message.iter_parts():
                name = part.get_param("name", header="content-disposition")
                filename = part.get_filename()
                payload = part.get_payload(decode=True) or b""
                value = "[redacted]" if name and _secret_key(name) else _binary(payload) if filename else _body(payload, part.get_content_type())
                fields.append({"name": name, "filename": filename, "content_type": part.get_content_type(), "value": value})
            return fields
    if content_type.startswith(("application/json", "text/")):
        try:
            return _redact(json.loads(data))
        except ValueError:
            try:
                return data.decode("utf-8")
            except UnicodeError:
                pass
    return _binary(data)


def _log(scope: TraceScope, call_id: str, direction: str, details: dict, data: bytes = b"", content_type: str = ""):
    try:
        logger.info(
            "AI %s | user_id=%s | trace=%s | call=%s | route=%s\n%s",
            direction, scope.user_id, scope.trace_id, call_id, scope.route,
            json.dumps({**details, "content_type": content_type, "body": _body(data, content_type)}, ensure_ascii=False, indent=4),
        )
    except (ValueError, OSError, RecursionError) as exc:
        diagnostics.warning("Could not format AI trace | call=%s | error=%s", call_id, type(exc).__name__)


class TracingOpenAIHttpClient(DefaultAsyncHttpxClient):
    async def send(self, request: httpx.Request, **kwargs) -> httpx.Response:
        scope = _scope.get()
        if scope is None:
            return await super().send(request, **kwargs)
        call_id = uuid4().hex
        details = {
            "method": request.method,
            "path": request.url.path,
            "query": [(key, "[redacted]" if _secret_key(key) else value) for key, value in request.url.params.multi_items()],
        }
        try:
            await asyncio.to_thread(_log, scope, call_id, "request", details, await request.aread(), request.headers.get("content-type", ""))
            response = await super().send(request, **kwargs)
            await asyncio.to_thread(_log, scope, call_id, "response", {
                **details, "status": response.status_code, "provider_request_id": response.headers.get("x-request-id"),
            }, await response.aread(), response.headers.get("content-type", ""))
        except (httpx.HTTPError, asyncio.CancelledError) as exc:
            await asyncio.to_thread(_log, scope, call_id, "error", {**details, "error": type(exc).__name__})
            raise
        return response
