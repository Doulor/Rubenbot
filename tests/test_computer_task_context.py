"""电脑任务上下文与轮次预算：指代型委托拿到任务摘要，交付型任务轮次内收尾。

2026-12-22 真人复测：机主说「再来一次」，执行轮只拿到这四个字，
模型 list_dir 探索耗尽 4 轮预算，文件没写没发。
"""
import asyncio
import io
import json
from collections import deque

import pytest

from rubenbot.adapters.base import MessageEvent
from rubenbot.adapters.console import ConsoleAdapter
from rubenbot.computer import task_messages
from rubenbot.config import ComputerConfig
from rubenbot.core import RubenBot
from rubenbot.expression import MAX_TASK, parse_plan
from rubenbot.persona import Persona


def test_parse_plan_keeps_task_summary_capped():
    raw = json.dumps({
        "intent": "操作电脑", "basis": "settled", "speak": True, "deliver_file": True,
        "task": "查最近一周 Anthropic 的新闻\n写成 md 文件发回当前会话" + "长" * 300,
        "reason": "对方让我重试写新闻 md 的委托",
    }, ensure_ascii=False)
    plan = parse_plan(raw, "展开", [], computer_route=True)
    assert plan.intent == "操作电脑" and plan.deliver_file
    assert plan.task.startswith("查最近一周 Anthropic 的新闻 写成 md 文件发回当前会话")
    assert len(plan.task) == MAX_TASK and "\n" not in plan.task


def test_task_messages_referential_gets_summary():
    msgs = task_messages("再来一次", "查 Anthropic 新闻写成 md 发回当前会话", "重试委托")
    assert msgs[0]["role"] == "system"
    assert "再来一次" in msgs[1]["content"]
    assert "查 Anthropic 新闻写成 md 发回当前会话" in msgs[1]["content"]


def test_task_messages_referential_falls_back_to_reason():
    msgs = task_messages("继续。", "", "对方明确让我重试写新闻 md 的委托")
    assert "重试写新闻 md" in msgs[1]["content"]


def test_task_messages_full_task_without_summary_unchanged():
    text = "查一下最近一周 Anthropic 的新闻，写成 md 文件发给我"
    msgs = task_messages(text, "", "明确委托")
    assert msgs[1]["content"] == text


def test_default_rounds_cover_fetch_write_send():
    # 查资料+写文件+发文件天然 5–7 轮，默认 4 会在交付前耗尽。
    assert ComputerConfig().max_task_rounds == 8


def event(text, sender="console:me", **kwargs):
    return MessageEvent("console", "group", "room", sender, "同一个昵称", text, **kwargs)


def call(name, **args):
    return {"id": name, "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)}}


class Model:
    """策划给任务摘要，执行步按剧本走；记录每次工具轮的输入。"""

    def __init__(self, steps, task="查最近一周 Anthropic 的新闻，写成 md 文件发回当前会话"):
        self.steps = deque(steps)
        self.task = task
        self.requests = []

    async def complete(self, messages, **kwargs):
        if kwargs["task"] == "gen_outcome":
            return "那步没走通。"
        assert kwargs["task"] == "gen_stage1"
        if "【操作委托】" not in messages[-1]["content"]:
            return '{"intent":"沉默","speak":false}'
        data = {"intent": "操作电脑", "basis": "settled", "speak": True,
                "deliver_file": True, "task": self.task, "reason": "对方让我重试委托"}
        return json.dumps(data, ensure_ascii=False)

    async def chat_with_tools(self, messages, tools, *, tool_choice, **kwargs):
        self.requests.append(list(messages))
        return self.steps.popleft()


@pytest.fixture
def instance(config, store, tmp_path):
    config.computer.enabled = True
    config.database_path = str(tmp_path / "bot.db")
    config.attention.talk_value = 0

    def make(steps, **kw):
        llm = Model(steps, **kw)
        bot = RubenBot(config, store, llm, Persona("Ruben", "一个群友"))
        adapter = ConsoleAdapter(stdout=io.StringIO())
        bot.register_adapter(adapter)
        adapter.bind(bot.handle_event)
        return bot, adapter, llm
    return make


def test_referential_retry_executes_with_summary_not_guest_words(instance, store, tmp_path):
    path = tmp_path / "anthropic.md"
    steps = [
        {"tool_calls": [call("run_command", command="echo 新闻素材")]},
        {"tool_calls": [call("write_file", path=str(path), content="# Anthropic 新闻")]},
        {"tool_calls": [call("send_file", path=str(path))]},
        {"content": "发好了。"},
    ]
    bot, console, llm = instance(steps)
    bot.merger.window = bot.merger.hard_window = 20

    async def replay():
        await console.dispatch(event("访客的秘密旁白别外传", "guest-a"))
        await console.dispatch(event("再来一次", mentions_bot=True))
        await bot.flush_merger(all_rounds=True)

    asyncio.run(replay())
    assert not llm.steps
    first = llm.requests[0]
    joined = "\n".join(str(m.get("content") or "") for m in first)
    # 执行模型拿到任务本身，但不带他人的原话。
    assert "查最近一周 Anthropic 的新闻" in joined
    assert "访客的秘密旁白" not in joined
    # 首轮就知道预算。
    assert "工具预算" in joined and "8 轮" in joined
    assert path.read_text() == "# Anthropic 新闻"
    sent_files = [s for _, _, segs in console.sent for s in segs if s.type == "file"]
    assert len(sent_files) == 1


def test_deliver_task_gets_closing_note_and_finishes_in_budget(instance, config, tmp_path):
    config.computer.max_task_rounds = 4
    path = tmp_path / "out.md"
    steps = [
        {"tool_calls": [call("list_dir", path=str(tmp_path))]},
        {"tool_calls": [call("run_command", command="echo 素材")]},
        # 剩 2 轮收到收尾提示后，同一轮 write+send 一起发。
        {"tool_calls": [call("write_file", path=str(path), content="正文"),
                        call("send_file", path=str(path))]},
    ]
    bot, console, llm = instance(steps)
    asyncio.run(console.dispatch(event("再来一次", mentions_bot=True)))
    assert not llm.steps
    closing = "\n".join(str(m.get("content") or "") for m in llm.requests[2])
    assert "只剩 2 轮" in closing and "send_file" in closing
    sent_files = [s for _, _, segs in console.sent for s in segs if s.type == "file"]
    assert len(sent_files) == 1 and path.read_text() == "正文"
