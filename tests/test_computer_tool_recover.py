"""电脑工具可恢复失败换路继续 + 真机抓网页走代理。

2026-12-22 真人复测：fetch_url 超时一次整轮立刻终止，模型没机会换来源；
真机抓取无代理直连国外站被掐，超时还共用命令的 60 秒。
"""
import asyncio
import io
import json
from collections import deque

import httpx
import pytest

import rubenbot.computer as computer_mod
import rubenbot.computer_fetch as fetch_mod
from rubenbot.adapters.base import MessageEvent
from rubenbot.adapters.console import ConsoleAdapter
from rubenbot.computer_errors import FATAL, RECOVERABLE
from rubenbot.config import ComputerConfig
from rubenbot.core import RubenBot
from rubenbot.persona import Persona


def event(text, sender="console:me", **kwargs):
    return MessageEvent("console", "group", "room", sender, "同一个昵称", text, **kwargs)


def call(name, **args):
    return {"id": name, "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)}}


class Model:
    def __init__(self, steps):
        self.steps = deque(steps)
        self.requests = []

    async def complete(self, messages, **kwargs):
        if kwargs["task"] == "gen_outcome":
            return "那步没走通。"
        data = {"intent": "操作电脑", "basis": "settled", "speak": True,
                "deliver_file": True, "task": "查新闻写成 md 发回当前会话",
                "reason": "对方明确委托"}
        return json.dumps(data, ensure_ascii=False)

    async def chat_with_tools(self, messages, tools, *, tool_choice, **kwargs):
        self.requests.append(list(messages))
        return self.steps.popleft()


@pytest.fixture
def instance(config, store, tmp_path):
    config.computer.enabled = True
    config.database_path = str(tmp_path / "bot.db")
    config.attention.talk_value = 0

    def make(steps):
        llm = Model(steps)
        bot = RubenBot(config, store, llm, Persona("Ruben", "一个群友"))
        adapter = ConsoleAdapter(stdout=io.StringIO())
        bot.register_adapter(adapter)
        adapter.bind(bot.handle_event)
        bot.merger.window = bot.merger.hard_window = 20
        return bot, adapter, llm
    return make


def run(bot, console, text="查新闻写 md 发给我"):
    async def replay():
        await console.dispatch(event(text, mentions_bot=True))
        await bot.flush_merger(all_rounds=True)
    asyncio.run(replay())


def test_fetch_timeout_then_model_switches_source_and_delivers(instance, tmp_path, monkeypatch):
    attempts = []

    async def fake_fetch(url, *, sandbox, output_limit, timeout):
        attempts.append((url, sandbox, timeout))
        if "dead" in url:
            raise ValueError("网页抓取超时")
        return "新闻素材正文"

    monkeypatch.setattr(computer_mod, "fetch_url", fake_fetch)
    path = tmp_path / "news.md"
    steps = [
        {"tool_calls": [call("fetch_url", url="https://dead.example/news")]},
        {"tool_calls": [call("fetch_url", url="https://ok.example/news")]},
        {"tool_calls": [call("write_file", path=str(path), content="# 新闻")]},
        {"tool_calls": [call("send_file", path=str(path))]},
        {"content": "发好了。"},
    ]
    bot, console, llm = instance(steps)
    run(bot, console)
    assert not llm.steps
    # 第一次失败后错误喂回模型并明确让它换路，而不是整轮终止。
    second = "\n".join(str(m.get("content") or "") for m in llm.requests[1])
    assert "网页抓取超时" in second and "换个来源或方法继续" in second
    # 真机抓取 sandbox=False，超时用单独的 fetch 上限（默认 20，不是命令的 60）。
    assert attempts[0][1] is False and attempts[0][2] == 20
    sent_files = [s for _, _, segs in console.sent for s in segs if s.type == "file"]
    assert len(sent_files) == 1 and path.read_text() == "# 新闻"


def test_recoverable_failure_in_batch_does_not_swallow_rest(instance, tmp_path, monkeypatch):
    async def fake_fetch(url, *, sandbox, output_limit, timeout):
        raise ValueError("网页返回 HTTP 503")

    monkeypatch.setattr(computer_mod, "fetch_url", fake_fetch)
    path = tmp_path / "out.md"
    steps = [
        {"tool_calls": [call("fetch_url", url="https://dead.example/"),
                        call("write_file", path=str(path), content="# 稿")]},
        {"tool_calls": [call("send_file", path=str(path))]},
        {"content": "发好了。"},
    ]
    bot, console, llm = instance(steps)
    run(bot, console)
    assert not llm.steps
    assert path.read_text() == "# 稿"
    sent_files = [s for _, _, segs in console.sent for s in segs if s.type == "file"]
    assert len(sent_files) == 1


def test_fatal_failure_terminates_immediately(instance, tmp_path, monkeypatch):
    # 平台不支持附件是不可恢复失败：send_file 一失败就终止说明，
    # 不把错误喂回模型让它反复重试。
    async def no_file(self, *args, **kwargs):
        from rubenbot.adapters.base import CapabilityNotSupported
        raise CapabilityNotSupported("console", "send_file")

    monkeypatch.setattr(ConsoleAdapter, "send_file", no_file)
    path = tmp_path / "out.md"
    steps = [
        {"tool_calls": [call("write_file", path=str(path), content="# 稿")]},
        {"tool_calls": [call("send_file", path=str(path))]},
        {"tool_calls": [call("send_file", path=str(path))]},  # 不该被消费
    ]
    bot, console, llm = instance(steps)
    run(bot, console)
    assert len(llm.steps) == 1
    texts = "".join(seg.render() for _, _, segs in console.sent for seg in segs)
    assert "没走通" in texts


def test_call_failure_kinds(config, store, tmp_path):
    cfg = ComputerConfig(enabled=True)
    base = tmp_path / "sandbox"
    host = event("x")
    guest = event("x", sender="guest-a")

    async def go():
        # 功能关闭 / 非机主读日志 / 访客越界：不可恢复。
        off = await computer_mod.call(ComputerConfig(enabled=False), store, base, host,
                                      None, "list_dir", {"path": "."})
        assert not off.success and off.failure_kind == FATAL
        log = await computer_mod.call(cfg, store, base, guest, None, "read_own_log", {})
        assert not log.success and log.failure_kind == FATAL
        escape = await computer_mod.call(cfg, store, base, guest, None,
                                         "read_file", {"path": "../secret"})
        assert not escape.success and escape.failure_kind == FATAL
        # 文件不存在：可恢复，模型换路径继续。
        missing = await computer_mod.call(cfg, store, base, host, None,
                                          "read_file", {"path": str(tmp_path / "nope.txt")})
        assert not missing.success and missing.failure_kind == RECOVERABLE
        # 平台不支持附件：不可恢复。
        no_adapter = await computer_mod.call(cfg, store, base, host, None,
                                             "send_file", {"path": str(tmp_path / "x.md")})
        assert not no_adapter.success and no_adapter.failure_kind == FATAL

    asyncio.run(go())


class _FakeClient:
    """记录构造参数的假 AsyncClient/Transport，不发真实请求。"""

    instances = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        _FakeClient.instances.append(self)

    async def send(self, request, stream=False):
        return httpx.Response(200, stream=httpx.ByteStream(b"hello"),
                              headers={"content-type": "text/plain"}, request=request)

    async def handle_async_request(self, request):
        return httpx.Response(200, stream=httpx.ByteStream(b"hello"),
                              headers={"content-type": "text/plain"}, request=request)

    async def aclose(self):
        pass


def test_host_fetch_uses_env_proxy_sandbox_does_not(monkeypatch):
    _FakeClient.instances = []
    monkeypatch.setattr(fetch_mod.httpx, "AsyncClient", _FakeClient)
    monkeypatch.setattr(fetch_mod.httpx, "AsyncHTTPTransport", _FakeClient)

    async def pinned(url):
        return url

    monkeypatch.setattr(fetch_mod, "pinned_public_url", pinned)

    # 机主真机：走读环境代理的客户端。
    origin, text = asyncio.run(fetch_mod.fetch_page(
        "https://news.example/", sandbox=False, output_limit=256, timeout=2))
    assert text == "hello" and _FakeClient.instances[-1].kwargs.get("trust_env") is True

    # 访客沙盒：无代理传输 + pin，口径不变。
    origin, text = asyncio.run(fetch_mod.fetch_page(
        "https://news.example/", sandbox=True, output_limit=256, timeout=2))
    assert text == "hello" and _FakeClient.instances[-1].kwargs.get("trust_env") is False


def test_sandbox_ssrf_refusal_is_fatal(monkeypatch):
    async def resolve(loop, host, port, **kwargs):
        import socket
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", port))]

    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", resolve)
    with pytest.raises(ValueError) as exc:
        asyncio.run(fetch_mod.fetch_page(
            "https://internal.example/", sandbox=True, output_limit=256, timeout=2))
    assert getattr(exc.value, "kind", "") == FATAL


def test_fetch_timeout_config_default_and_bounds():
    assert ComputerConfig().fetch_timeout_seconds == 20
    assert ComputerConfig.parse({"fetch_timeout_seconds": 5}).fetch_timeout_seconds == 5
    for bad in (0, 121, True):
        with pytest.raises(ValueError):
            ComputerConfig.parse({"fetch_timeout_seconds": bad})
