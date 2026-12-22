"""模型池 403 额度切换与失败冷却：分档、跳过、探测、全池冷却兜底。"""

from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest

from rubenbot.config import LLMConfig
from rubenbot.llm import LLMClient, LLMError


def ok(content="ok"):
    return httpx.Response(
        200,
        json={"choices": [{"message": {"content": content}}]},
        request=httpx.Request("POST", "http://test/chat/completions"),
    )


def err(status, text="", headers=None):
    return httpx.Response(
        status, text=text, headers=headers or {},
        request=httpx.Request("POST", "http://test/chat/completions"),
    )


class Pool:
    """按模型名记账的假上游：behaviors[model] 是响应或异常，可中途改。"""

    def __init__(self, behaviors):
        self.behaviors = behaviors
        self.calls: list[str] = []

    def handler(self, request):
        model = json.loads(request.content)["model"]
        self.calls.append(model)
        behavior = self.behaviors[model]
        if isinstance(behavior, Exception):
            raise behavior
        return behavior

    def client(self, models=None, **config):
        cfg = LLMConfig(api_key="k", chat_model="m-a",
                        models=models or {"chat": ["m-a", "m-b"]}, **config)
        return LLMClient(cfg, transport=httpx.MockTransport(self.handler),
                         retry_delays=(0.0, 0.0))


def run(client, role="chat"):
    async def scenario():
        try:
            return await client.complete([{"role": "user", "content": "hi"}], role=role)
        finally:
            await client.close()
    return asyncio.run(scenario())


def run_twice(client):
    async def scenario():
        try:
            first = await client.complete([{"role": "user", "content": "hi"}])
            second = await client.complete([{"role": "user", "content": "hi"}])
            return first, second
        finally:
            await client.close()
    return asyncio.run(scenario())


# ----------------------------------------------------------------------
# 403 额度类切换
# ----------------------------------------------------------------------


@pytest.mark.parametrize("body", [
    '{"error":{"message":"insufficient quota"}}',
    '{"error":{"message":"Gemini 专属额度已用完"}}',
    '{"error":{"message":"insufficient balance, please recharge"}}',
    '{"error":{"message":"quota exhausted"}}',
])
def test_403_quota_switches_to_next_model(body):
    pool = Pool({"m-a": err(403, body), "m-b": ok("from-b")})
    assert run(pool.client()) == "from-b"
    assert pool.calls == ["m-a", "m-b"]


@pytest.mark.parametrize("status,body", [
    (403, '{"error":{"message":"forbidden: account banned"}}'),
    (401, '{"error":{"message":"invalid api key, quota unknown"}}'),
])
def test_non_quota_4xx_does_not_switch(status, body):
    pool = Pool({"m-a": err(status, body), "m-b": ok("from-b")})
    with pytest.raises(LLMError):
        run(pool.client())
    assert pool.calls == ["m-a"]


def test_404_model_unavailable_switches_to_next_model():
    # 上游把模型下架/关停回 404 时，换池里下一个模型能救，不能整轮直接失败。
    body = '{"error":{"message":"model not found"}}'
    pool = Pool({"m-a": err(404, body), "m-b": ok("from-b")})
    assert run(pool.client()) == "from-b"
    assert pool.calls == ["m-a", "m-b"]


# ----------------------------------------------------------------------
# 冷却跳过与分档
# ----------------------------------------------------------------------


def test_failed_model_skipped_next_call_even_if_fallback_succeeded():
    pool = Pool({"m-a": err(500, "boom"), "m-b": ok("from-b")})
    client = pool.client()
    assert run_twice(client) == ("from-b", "from-b")
    # 第二轮直接跳过冷却中的 m-a，不再撞它
    assert pool.calls == ["m-a", "m-b", "m-b"]


def test_cooldown_shared_across_roles():
    pool = Pool({"m-a": err(503, "down"), "m-b": ok("from-b")})
    client = pool.client(models={"chat": ["m-a", "m-b"], "reply": ["m-a", "m-b"]})

    async def scenario():
        try:
            await client.complete([{"role": "user", "content": "hi"}], role="chat")
            return await client.complete([{"role": "user", "content": "hi"}], role="reply")
        finally:
            await client.close()

    assert asyncio.run(scenario()) == "from-b"
    assert pool.calls == ["m-a", "m-b", "m-b"]


def test_cooldown_durations_by_kind_and_backoff():
    pool = Pool({"m-a": ok(), "m-b": ok()})
    client = pool.client()
    d = client._cooldown_duration
    assert d("server_error", 1, None) == 180
    assert d("rate_limit", 1, None) == 300
    assert d("timeout", 1, None) == 600
    assert d("quota", 1, None) == 1800
    # 连续失败翻倍、封顶 3600
    assert d("server_error", 2, None) == 360
    assert d("quota", 2, None) == 3600
    assert d("quota", 5, None) == 3600
    # 429 尊重 Retry-After（仍封顶）
    assert d("rate_limit", 1, 42) == 42
    assert d("rate_limit", 1, 99999) == 3600


def test_429_retry_after_header_respected():
    pool = Pool({"m-a": err(429, "slow down", {"Retry-After": "42"}), "m-b": ok("b")})
    client = pool.client()
    assert run(client) == "b"
    entry = client._cooldown[("default", "m-a")]
    assert 40 < entry["until"] - time.monotonic() <= 42
    assert entry["kind"] == "rate_limit"


def test_quota_403_cools_30_minutes():
    pool = Pool({"m-a": err(403, "额度已用完"), "m-b": ok("b")})
    client = pool.client()
    assert run(client) == "b"
    entry = client._cooldown[("default", "m-a")]
    assert 1790 < entry["until"] - time.monotonic() <= 1800


def test_cooldown_zero_disables():
    pool = Pool({"m-a": err(500, "boom"), "m-b": ok("b")})
    client = pool.client(cooldown_seconds=0)
    assert run_twice(client) == ("b", "b")
    assert pool.calls == ["m-a", "m-b", "m-a", "m-b"]
    assert client._cooldown == {}


# ----------------------------------------------------------------------
# 到期探测
# ----------------------------------------------------------------------


def _expire(client, model="m-a"):
    client._cooldown[("default", model)]["until"] = time.monotonic() - 1


def test_probe_success_recovers_and_clears():
    pool = Pool({"m-a": err(500, "boom"), "m-b": ok("b")})
    client = pool.client()

    async def scenario():
        try:
            assert await client.complete([{"role": "user", "content": "hi"}]) == "b"
            _expire(client)
            pool.behaviors["m-a"] = ok("a-back")
            assert await client.complete([{"role": "user", "content": "hi"}]) == "a-back"
            assert ("default", "m-a") not in client._cooldown
            # 恢复后正常排在池首
            assert await client.complete([{"role": "user", "content": "hi"}]) == "a-back"
        finally:
            await client.close()

    asyncio.run(scenario())
    assert pool.calls == ["m-a", "m-b", "m-a", "m-a"]


def test_probe_failure_recools_with_backoff():
    pool = Pool({"m-a": err(500, "boom"), "m-b": ok("b")})
    client = pool.client()

    async def scenario():
        try:
            await client.complete([{"role": "user", "content": "hi"}])
            _expire(client)
            await client.complete([{"role": "user", "content": "hi"}])
        finally:
            await client.close()

    asyncio.run(scenario())
    entry = client._cooldown[("default", "m-a")]
    assert entry["failures"] == 2
    assert 350 < entry["until"] - time.monotonic() <= 360  # 180 翻倍
    assert pool.calls == ["m-a", "m-b", "m-a", "m-b"]


def test_all_cooling_ignores_cooldown():
    pool = Pool({"m-a": err(500, "boom"), "m-b": err(500, "boom")})
    client = pool.client()

    async def scenario():
        try:
            with pytest.raises(LLMError):
                await client.complete([{"role": "user", "content": "hi"}])
            # 两者都在冷却：第二轮忽略冷却按原顺序试，不比现在更差
            pool.behaviors["m-a"] = ok("a")
            return await client.complete([{"role": "user", "content": "hi"}])
        finally:
            await client.close()

    assert asyncio.run(scenario()) == "a"
    assert pool.calls == ["m-a", "m-b", "m-a"]


def test_concurrent_probe_only_one():
    """到期探测并发只放一个，其余调用继续跳过该模型。"""
    calls: list[str] = []
    gate = asyncio.Event()

    async def handler(request):
        model = json.loads(request.content)["model"]
        calls.append(model)
        if model == "m-a" and len([c for c in calls if c == "m-a"]) > 1:
            await gate.wait()  # 探测挂住，制造并发窗口
            return ok("a-probe")
        if model == "m-a":
            return err(500, "boom")
        return ok("b")

    cfg = LLMConfig(api_key="k", chat_model="m-a", models={"chat": ["m-a", "m-b"]})
    client = LLMClient(cfg, transport=httpx.MockTransport(handler),
                       retry_delays=(0.0, 0.0))

    async def scenario():
        try:
            assert await client.complete([{"role": "user", "content": "hi"}]) == "b"
            _expire(client)
            probe = asyncio.create_task(
                client.complete([{"role": "user", "content": "hi"}]))
            await asyncio.sleep(0.05)
            # 探测在途：并发调用跳过 m-a 直接用 m-b
            assert await client.complete([{"role": "user", "content": "hi"}]) == "b"
            gate.set()
            assert await probe == "a-probe"
        finally:
            await client.close()

    asyncio.run(scenario())
    assert calls == ["m-a", "m-b", "m-a", "m-b"]


def test_timeout_failure_cools_timeout_tier():
    pool = Pool({"m-a": httpx.ReadTimeout("slow"), "m-b": ok("b")})
    client = pool.client()
    assert run(client) == "b"
    entry = client._cooldown[("default", "m-a")]
    assert entry["kind"] == "timeout"
    assert 590 < entry["until"] - time.monotonic() <= 600
