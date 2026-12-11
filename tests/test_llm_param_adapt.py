"""LLM 参数自适应上游：400 点名参数 / 匿名 400 / 值修正 / 换名 / 记忆。

设计见 rubenbot/llm.py 的 _call_single：上游以 400 拒绝请求参数时，先按
错误点名的参数去掉或改值，同一模型上重试；错误没点名参数时，按
temperature → top_p → frequency_penalty → presence_penalty 的固定顺序
逐个去掉采样类参数重试；成功后按 (provider, model) 记住处理，下次调用
一开始就不发这些参数。全部试完还 400 就抛最初的错误。
"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from rubenbot.config import LLMConfig
from rubenbot.llm import LLMClient, LLMResponseError, ToolUnsupported


def ok_response(content="ok"):
    return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})


def err_response(status, body):
    return httpx.Response(status, json=body, request=httpx.Request("POST", "http://test/chat/completions"))


def tool_ok_response():
    return httpx.Response(
        200,
        json={"choices": [{"message": {"content": "", "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "get_weather", "arguments": "{}"}},
        ]}}]},
        request=httpx.Request("POST", "http://test/chat/completions"),
    )


def client_for(handler, **config) -> LLMClient:
    cfg = LLMConfig(api_key="k", chat_model="m-chat", **config)
    return LLMClient(cfg, transport=httpx.MockTransport(handler), retry_delays=(0.0, 0.0))


def run(coro):
    async def scenario():
        return await coro

    return asyncio.run(scenario())


def bodies_of(calls):
    return [json.loads(request.content) for request in calls]


# ----------------------------------------------------------------------
# 点名 temperature：去掉后成功，且下次调用不再发
# ----------------------------------------------------------------------


def test_named_temperature_400_drops_param_and_learns():
    calls = []

    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            return err_response(400, {"error": {
                "message": "Unsupported parameter: 'temperature'",
                "param": "temperature",
            }})
        return ok_response("好了")

    client = client_for(handler)

    async def scenario():
        try:
            assert await client.complete([{"role": "user", "content": "hi"}]) == "好了"
            # 同一客户端第二次调用：已记住 temperature 不支持，一开始就不发
            assert await client.complete([{"role": "user", "content": "hi"}]) == "好了"
        finally:
            await client.close()

    run(scenario())
    bodies = bodies_of(calls)
    assert len(bodies) == 3
    assert bodies[0]["temperature"] == 0.8
    assert "temperature" not in bodies[1]
    assert "temperature" not in bodies[2]


def test_named_temperature_message_only_drops_param():
    calls = []

    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            return err_response(400, {"error": {"message": "'temperature' is not supported"}})
        return ok_response("ok")

    client = client_for(handler)

    async def scenario():
        try:
            assert await client.complete([{"role": "user", "content": "hi"}]) == "ok"
        finally:
            await client.close()

    run(scenario())
    bodies = bodies_of(calls)
    assert len(bodies) == 2
    assert bodies[0]["temperature"] == 0.8
    assert "temperature" not in bodies[1]


# ----------------------------------------------------------------------
# 匿名 400：按固定顺序去掉 temperature 后成功（Penguin Go 的报错就是匿名的）
# ----------------------------------------------------------------------


def test_anonymous_400_drops_temperature_and_learns():
    calls = []

    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            return err_response(400, {"error": {
                "message": "Model request failed; see the request log for details (HTTP 400, InvalidRequestError)",
            }})
        return ok_response("ok")

    client = client_for(handler)

    async def scenario():
        try:
            assert await client.complete([{"role": "user", "content": "hi"}]) == "ok"
            assert await client.complete([{"role": "user", "content": "hi"}]) == "ok"
        finally:
            await client.close()

    run(scenario())
    bodies = bodies_of(calls)
    assert len(bodies) == 3
    assert bodies[0]["temperature"] == 0.8
    assert "temperature" not in bodies[1]
    assert "temperature" not in bodies[2]


# ----------------------------------------------------------------------
# 值修正：temperature 必须是 1 时置 1 并记住
# ----------------------------------------------------------------------


def test_temperature_must_be_one_sets_value_and_learns():
    calls = []

    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            return err_response(400, {"error": {
                "message": "Unsupported value: 'temperature' must be 1",
            }})
        return ok_response("ok")

    client = client_for(handler)

    async def scenario():
        try:
            assert await client.complete([{"role": "user", "content": "hi"}]) == "ok"
            assert await client.complete([{"role": "user", "content": "hi"}]) == "ok"
        finally:
            await client.close()

    run(scenario())
    bodies = bodies_of(calls)
    assert len(bodies) == 3
    assert bodies[0]["temperature"] == 0.8
    assert bodies[1]["temperature"] == 1
    assert bodies[2]["temperature"] == 1


# ----------------------------------------------------------------------
# max_tokens 被拒：换成 max_completion_tokens
# ----------------------------------------------------------------------


def test_max_tokens_rejected_renames_to_max_completion_tokens():
    calls = []

    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            return err_response(400, {"error": {
                "message": "max_tokens is not supported on this model. Use max_completion_tokens instead.",
                "param": "max_tokens",
            }})
        return ok_response("ok")

    client = client_for(handler)

    async def scenario():
        try:
            assert await client.complete(
                [{"role": "user", "content": "hi"}], max_tokens=100,
            ) == "ok"
            assert await client.complete(
                [{"role": "user", "content": "hi"}], max_tokens=100,
            ) == "ok"
        finally:
            await client.close()

    run(scenario())
    bodies = bodies_of(calls)
    assert len(bodies) == 3
    assert bodies[0]["max_tokens"] == 100
    assert "max_tokens" not in bodies[1]
    assert bodies[1]["max_completion_tokens"] == 100
    assert bodies[2]["max_completion_tokens"] == 100


# ----------------------------------------------------------------------
# frequency_penalty 被点名：只去掉它，temperature 留着
# ----------------------------------------------------------------------


def test_frequency_penalty_named_is_dropped_only():
    calls = []

    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            return err_response(400, {"error": {
                "message": "'frequency_penalty' is not supported",
                "param": "frequency_penalty",
            }})
        return ok_response("ok")

    client = client_for(handler)

    async def scenario():
        try:
            assert await client.complete([{"role": "user", "content": "hi"}]) == "ok"
        finally:
            await client.close()

    run(scenario())
    bodies = bodies_of(calls)
    assert len(bodies) == 2
    assert bodies[0]["frequency_penalty"] == 0.3
    assert "frequency_penalty" not in bodies[1]
    assert bodies[1]["temperature"] == 0.8


# ----------------------------------------------------------------------
# response_format 被点名才去掉
# ----------------------------------------------------------------------


def test_response_format_named_is_dropped():
    calls = []

    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            return err_response(400, {"error": {
                "message": "response_format is not supported",
                "param": "response_format",
            }})
        return ok_response("ok")

    client = client_for(handler)

    async def scenario():
        try:
            assert await client.complete(
                [{"role": "user", "content": "hi"}], json_mode=True,
            ) == "ok"
        finally:
            await client.close()

    run(scenario())
    bodies = bodies_of(calls)
    assert len(bodies) == 2
    assert bodies[0]["response_format"] == {"type": "json_object"}
    assert "response_format" not in bodies[1]


# ----------------------------------------------------------------------
# 非参数原因的 400：原样抛错，不重试
# ----------------------------------------------------------------------


def test_model_not_found_400_raises_original_without_retry():
    calls = []

    def handler(request):
        calls.append(request)
        return err_response(400, {"error": {"message": "The model 'm-chat' does not exist"}})

    client = client_for(handler)

    async def scenario():
        try:
            with pytest.raises(LLMResponseError, match="does not exist"):
                await client.complete([{"role": "user", "content": "hi"}])
        finally:
            await client.close()

    run(scenario())
    assert len(calls) == 1


def test_non_param_400_by_error_param_not_retried():
    calls = []

    def handler(request):
        calls.append(request)
        return err_response(400, {"error": {
            "message": "Unknown model", "param": "model",
        }})

    client = client_for(handler)

    async def scenario():
        try:
            with pytest.raises(LLMResponseError):
                await client.complete([{"role": "user", "content": "hi"}])
        finally:
            await client.close()

    run(scenario())
    assert len(calls) == 1


# ----------------------------------------------------------------------
# 匿名 400 全部试完还失败：抛最初的错误，不掩盖
# ----------------------------------------------------------------------


def test_anonymous_400_exhausted_raises_original():
    calls = []

    def handler(request):
        calls.append(request)
        return err_response(400, {"error": {"message": "Model request failed (HTTP 400)"}})

    client = client_for(handler)

    async def scenario():
        try:
            with pytest.raises(LLMResponseError, match="Model request failed"):
                await client.complete([{"role": "user", "content": "hi"}])
        finally:
            await client.close()

    run(scenario())
    bodies = bodies_of(calls)
    # 首次 + 去 temperature + 去 frequency_penalty，体里再无可去的采样参数
    assert len(bodies) == 3
    assert bodies[0]["temperature"] == 0.8
    assert bodies[0]["frequency_penalty"] == 0.3
    assert "temperature" not in bodies[1]
    assert "frequency_penalty" not in bodies[2]


# ----------------------------------------------------------------------
# 工具调用路径同样自适应，且不误判成 ToolUnsupported
# ----------------------------------------------------------------------


def test_chat_with_tools_adapts_temperature():
    calls = []

    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            return err_response(400, {"error": {"message": "Model request failed (HTTP 400)"}})
        return tool_ok_response()

    client = client_for(handler)
    tools = [{"type": "function", "function": {"name": "get_weather"}}]

    async def scenario():
        try:
            message = await client.chat_with_tools(
                [{"role": "user", "content": "北京天气"}], tools,
            )
            assert message["tool_calls"][0]["function"]["name"] == "get_weather"
        finally:
            await client.close()

    run(scenario())
    bodies = bodies_of(calls)
    assert len(bodies) == 2
    assert bodies[0]["temperature"] == 0.8
    assert "temperature" not in bodies[1]
    assert bodies[1]["tools"] == tools
    assert ("default", "m-chat") not in client._no_tools


def test_tool_unsupported_still_detected_not_adapted():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(
            400, text='{"error": "tools are not supported"}',
            request=httpx.Request("POST", "http://test/chat/completions"),
        )

    client = client_for(handler)

    async def scenario():
        try:
            with pytest.raises(ToolUnsupported):
                await client.chat_with_tools(
                    [{"role": "user", "content": "hi"}], [{"type": "function"}],
                )
        finally:
            await client.close()

    run(scenario())
    assert len(calls) == 1  # 工具不支持不是参数问题，不瞎试


# ----------------------------------------------------------------------
# 池子：自适应在同一模型上重试，不触发换模型；记忆按模型区分
# ----------------------------------------------------------------------


def test_pool_adaptation_does_not_trigger_failover():
    calls = []

    def handler(request):
        calls.append(request)
        body = json.loads(request.content)
        if body["model"] == "m-a" and len([c for c in calls if json.loads(c.content)["model"] == "m-a"]) == 1:
            return err_response(400, {"error": {"message": "Model request failed (HTTP 400)"}})
        return ok_response("ok")

    client = client_for(handler, models={"chat": ["m-a", "m-b"]})

    async def scenario():
        try:
            assert await client.complete([{"role": "user", "content": "hi"}]) == "ok"
        finally:
            await client.close()

    run(scenario())
    models = [json.loads(request.content)["model"] for request in calls]
    assert models == ["m-a", "m-a"]  # 同一模型上自适应，没切到 m-b


def test_adaptation_memory_is_per_model():
    calls = []

    def handler(request):
        calls.append(request)
        body = json.loads(request.content)
        if body["model"] == "m-a" and len(calls) == 1:
            return err_response(400, {"error": {"message": "Model request failed (HTTP 400)"}})
        return ok_response("ok")

    client = client_for(
        handler, models={"chat": ["m-a", "m-b"]}, model_strategy="round_robin",
    )

    async def scenario():
        try:
            assert await client.complete([{"role": "user", "content": "hi"}]) == "ok"
            # 轮询第二轮从 m-b 起：m-b 没被拒过，照常带 temperature
            assert await client.complete([{"role": "user", "content": "hi"}]) == "ok"
        finally:
            await client.close()

    run(scenario())
    bodies = bodies_of(calls)
    assert [b["model"] for b in bodies] == ["m-a", "m-a", "m-b"]
    assert "temperature" not in bodies[1]
    assert bodies[2]["temperature"] == 0.8
