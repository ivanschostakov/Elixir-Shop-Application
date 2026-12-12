import asyncio
import base64
import logging
import stat
from collections import Counter
from types import SimpleNamespace

import httpx
import pytest
from fastapi import Depends, FastAPI, Request

import config
from src.app.modules.auth.dependencies import get_current_user, trace_current_user_ai
from src.app.services.ai.request_trace import TracingOpenAIHttpClient, configure_trace_logging, logger, trace_ai_account
from src.integrations.ai.client import ProfessorClient


@pytest.fixture
def trace_file(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "AI_REQUEST_TRACE_USER_ID", 17)
    monkeypatch.setattr(logger, "handlers", [])
    monkeypatch.setattr(logger, "level", logger.level)
    monkeypatch.setattr(logger, "propagate", logger.propagate)
    configure_trace_logging(tmp_path, logging.Formatter("%(message)s"))
    yield tmp_path / "ai-account-17.log"
    for handler in logger.handlers:
        handler.close()


def test_authenticated_trace_is_scoped_to_one_user_and_includes_provider_retries(trace_file):
    attempts = Counter()

    async def provider(request):
        body = request.read().decode()
        marker = "selected" if "selected-account" in body else "other"
        attempts[marker] += 1
        if marker == "selected" and attempts[marker] == 1:
            return httpx.Response(503, headers={"retry-after": "0.01"}, json={"error": "retry this attempt"})
        return httpx.Response(200, json={"text": "selected reply" if marker == "selected" else "other reply"})

    async def actor(request: Request):
        return SimpleNamespace(id=int(request.headers["x-test-user"]))

    async def run():
        app = FastAPI()
        app.dependency_overrides[get_current_user] = actor
        transport = TracingOpenAIHttpClient(transport=httpx.MockTransport(provider))
        async with ProfessorClient(api_key="secret-header-value", proxy_url=None, http_client=transport, max_retries=1) as provider_client:
            @app.post("/ai", dependencies=[Depends(trace_current_user_ai)])
            async def call(request: Request):
                result = await provider_client.post("/responses", cast_to=object, body=await request.json())
                return result

            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://app.test") as client:
                traced, untraced = await asyncio.gather(
                    client.post("/ai", headers={"x-test-user": "17"}, json={
                        "instructions": "selected-account prompt",
                        "input": [{"type": "function_call_output", "output": '{"value":"tool result","action_token":"nested-secret"}'}],
                    }),
                    client.post("/ai", headers={"x-test-user": "18"}, json={"instructions": "other-account prompt"}),
                )
                assert traced.json() == {"text": "selected reply"}
                assert untraced.json() == {"text": "other reply"}
            await provider_client.post("/responses", cast_to=object, body={"input": "outside scope"})

    asyncio.run(run())
    log = trace_file.read_text()
    assert stat.S_IMODE(trace_file.stat().st_mode) == 0o600
    assert log.count("AI request | user_id=17") == 2
    assert log.count("AI response | user_id=17") == 2
    assert '    "status": 503' in log and '    "status": 200' in log
    assert "selected-account prompt" in log and "selected reply" in log and "tool result" in log
    assert '"action_token": "[redacted]"' in log
    for excluded in ("user_id=18", "other-account", "other reply", "nested-secret", "secret-header-value", "outside scope"):
        assert excluded not in log
    assert attempts == {"selected": 2, "other": 2}


def test_trace_includes_full_multipart_files_and_transport_errors(trace_file):
    content = b"\xff\x00test audio"

    async def provider(request):
        if request.url.path == "/fail":
            raise httpx.ConnectError("network unavailable", request=request)
        assert content in request.read()
        return httpx.Response(200, json={"text": "transcribed"})

    async def run():
        async with TracingOpenAIHttpClient(transport=httpx.MockTransport(provider), base_url="https://provider.test") as client:
            with trace_ai_account(17, "/ai/transcribe"):
                await client.post("/audio/transcriptions", data={"model": "whisper-1"}, files={"file": ("voice.m4a", content, "audio/mp4")})
                with pytest.raises(httpx.ConnectError):
                    await client.post("/fail", json={"input": "failed call"})

    asyncio.run(run())
    log = trace_file.read_text()
    for text in ("whisper-1", "voice.m4a", base64.b64encode(content).decode(), "transcribed", "failed call", "ConnectError"):
        assert text in log
