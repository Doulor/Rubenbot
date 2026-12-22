"""LLM 失败诊断字段与网络错误切换回归。

2026-12-22 线上事故：gemini-3.8-flash 连接层失败，reply 池有三模型却没
切换。根因是冷却分类只看异常链最深一层，httpx 网络错误的最深 cause 是
httpcore/OSError，认不出就判不可切换。本文件锁住：沿链分类、网络错误
可切换、日志带 error_kind/exc_type/http_status 且不泄错误原文。
"""

from __future__ import annotations

import asyncio
import json
import logging

import httpx
import pytest

from rubenbot.config import LLMConfig
from rubenbot.llm import (
    LLMClient,
    LLMError,
    LLMInvalidResponse,
    LLMResponseError,
    error_diagnostic,
)


def _wrapped(inner: BaseException) -> LLMError:
    outer = LLMError("LLM 调用最终失败")
    outer.__cause__ = inner
    return outer


def _connect_error_with_cause() -> httpx.ConnectError:
    """复刻真实 httpx 连接失败的 cause 链形状（最深是 OSError）。"""
    try:
        try:
            raise OSError(111, "Connection refused")
        except OSError as os_exc:
            raise httpx.ConnectError("connect failed") from os_exc
    except httpx.ConnectError as exc:
        return exc


@pytest.mark.parametrize("exc,kind,status", [
    (_wrapped(_connect_error_with_cause()), "network", None),
    (_wrapped(httpx.ReadTimeout("slow")), "timeout", None),
    (LLMResponseError("x", status=403, quota=True), "quota", 403),
    (LLMResponseError("x", status=403), "auth", 403),
    (LLMResponseError("x", status=401), "auth", 401),
    (LLMResponseError("x", status=429), "rate_limit", 429),
    (LLMResponseError("x", status=408), "timeout", 408),
    (LLMResponseError("x", status=502), "server", 502),
    (LLMResponseError("x", status=404), "model_unavailable", 404),
    (_wrapped(LLMInvalidResponse("no choices")), "invalid_response", None),
    (LLMError("plain"), "unknown", None),
])
def test_error_diagnostic_classifies_along_chain(exc, kind, status):
    fields = error_diagnostic(exc)
    assert fields["error_kind"] == kind
    assert fields.get("http_status") == status
    assert fields["exc_type"]


def _pool_client(behaviors):
    calls: list[str] = []

    def handler(request):
        model = json.loads(request.content)["model"]
        calls.append(model)
        behavior = behaviors[model]
        if isinstance(behavior, Exception):
            raise behavior
        return behavior

    cfg = LLMConfig(api_key="test-key", chat_model="m-a",
                    models={"chat": ["m-a", "m-b"]})
    client = LLMClient(cfg, transport=httpx.MockTransport(handler),
                       retry_delays=(0.0, 0.0))
    return client, calls


def _ok(content="from-b"):
    return httpx.Response(
        200,
        json={"choices": [{"message": {"content": content}}]},
        request=httpx.Request("POST", "http://test/chat/completions"),
    )


def _run(client):
    async def scenario():
        try:
            return await client.complete([{"role": "user", "content": "hi"}])
        finally:
            await client.close()
    return asyncio.run(scenario())


def test_connect_error_with_cause_chain_switches_to_next_model(caplog):
    """回归：连接错误（cause 链最深是 OSError）必须切兜底并进冷却。"""
    client, calls = _pool_client({"m-a": _connect_error_with_cause(), "m-b": _ok()})
    with caplog.at_level(logging.INFO, logger="rubenbot.llm"):
        assert _run(client) == "from-b"
    assert calls == ["m-a", "m-b"]
    text = caplog.text
    assert "result=switch" in text
    assert "error_kind=network" in text
    assert "exc_type=ConnectError" in text
    assert "result=cooldown" in text


def test_http_failure_log_carries_status_without_error_text(caplog):
    secret_text = "quota exhausted for key sk-should-not-appear"
    resp = httpx.Response(
        403, text=json.dumps({"error": {"message": secret_text}}),
        request=httpx.Request("POST", "http://test/chat/completions"),
    )
    client, calls = _pool_client({"m-a": resp, "m-b": _ok()})
    with caplog.at_level(logging.INFO, logger="rubenbot.llm"):
        assert _run(client) == "from-b"
    assert calls == ["m-a", "m-b"]
    text = caplog.text
    assert "error_kind=quota" in text
    assert "http_status=403" in text
    assert "exc_type=LLMResponseError" in text
    assert "sk-should-not-appear" not in text
    assert secret_text not in text
