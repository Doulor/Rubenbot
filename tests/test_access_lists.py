"""收消息的黑白名单：名单拦下的是来源本身，不进流水、不回消息。"""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from conftest import RecordingAdapter, ScriptedLLM
from rubenbot.adapters.base import MessageEvent
from rubenbot.config import AccessConfig, Config, normalize_access_ids
from rubenbot.core import RubenBot
from rubenbot.persona import Persona
from rubenbot.web.config_schema import (
    ConfigValidationError,
    assign_pages,
    structured_config,
    validate_structured,
)


# ----------------------------------------------------------------------
# 单元：名单解析与判定
# ----------------------------------------------------------------------


def test_access_defaults_allow_everything():
    cfg = AccessConfig()
    assert cfg.block_reason("snowluma", "private", "1125257581", "2737855297") is None
    assert cfg.block_reason("snowluma", "group", "1125257581", "2737855297") is None


def test_access_blacklist_user_blocks_private_and_group():
    cfg = AccessConfig.parse({"blacklist": {"users": ["111"]}})
    assert cfg.block_reason("snowluma", "private", "", "111") == "blacklisted_user"
    assert cfg.block_reason("snowluma", "group", "1125257581", "111") == "blacklisted_user"
    assert cfg.block_reason("snowluma", "group", "1125257581", "222") is None


def test_access_blacklist_group_blocks_only_that_group():
    cfg = AccessConfig.parse({"blacklist": {"groups": ["799147355"]}})
    assert cfg.block_reason("snowluma", "group", "799147355", "222") == "blacklisted_group"
    assert cfg.block_reason("snowluma", "group", "1125257581", "222") is None
    assert cfg.block_reason("snowluma", "private", "", "222") is None


def test_access_whitelist_user_allows_only_listed_sender():
    cfg = AccessConfig.parse({"whitelist": {"users": ["2737855297"]}})
    assert cfg.block_reason("snowluma", "private", "", "2737855297") is None
    assert cfg.block_reason("snowluma", "group", "1125257581", "2737855297") is None
    assert cfg.block_reason("snowluma", "private", "", "999") == "not_whitelisted"
    assert cfg.block_reason("snowluma", "group", "1125257581", "999") == "not_whitelisted"


def test_access_whitelist_group_allows_only_listed_group():
    cfg = AccessConfig.parse({"whitelist": {"groups": ["1125257581"]}})
    assert cfg.block_reason("snowluma", "group", "1125257581", "999") is None
    assert cfg.block_reason("snowluma", "group", "799147355", "999") == "not_whitelisted"
    assert cfg.block_reason("snowluma", "private", "", "999") == "not_whitelisted"


def test_access_blacklist_beats_whitelist():
    cfg = AccessConfig.parse({
        "whitelist": {"users": ["111"], "groups": ["1125257581"]},
        "blacklist": {"users": ["111"], "groups": ["1125257581"]},
    })
    assert cfg.block_reason("snowluma", "private", "", "111") == "blacklisted_user"
    assert cfg.block_reason("snowluma", "group", "1125257581", "222") == "blacklisted_group"
    # 黑名单只拦命中项：白名单里的群、没进黑名单的人照常放行
    assert cfg.block_reason("snowluma", "group", "1125257581", "222") == "blacklisted_group"
    assert cfg.block_reason("snowluma", "private", "", "222") == "not_whitelisted"


def test_access_console_channel_is_exempt():
    cfg = AccessConfig.parse({"whitelist": {"users": ["2737855297"]}})
    assert cfg.block_reason("console", "private", "", "console:me") is None
    cfg = AccessConfig.parse({"blacklist": {"users": ["console:me"]}})
    assert cfg.block_reason("console", "private", "", "console:me") is None


def test_access_parse_accepts_plain_numbers_and_ignores_bad_tables():
    cfg = AccessConfig.parse({"whitelist": {"users": [2737855297, " 111 "]}})
    assert cfg.whitelist.users == ["2737855297", "111"]
    assert AccessConfig.parse({"whitelist": "not-a-table"}).whitelist.users == []
    assert AccessConfig.parse({"blacklist": {"users": [None]}}).blacklist.users == []
    assert AccessConfig.parse("not-a-table").blacklist.users == []
    assert AccessConfig.parse(None).whitelist.groups == []


def test_normalize_access_ids_rejects_bad_values():
    assert normalize_access_ids([123, " 456 "]) == ["123", "456"]
    for bad in ({}, "123", [None], None, [True], [1.5], ["   "], [[]]):
        with pytest.raises(ValueError):
            normalize_access_ids(bad)


# ----------------------------------------------------------------------
# 配置往返：YAML ↔ WebUI 结构化表单
# ----------------------------------------------------------------------


def test_access_config_roundtrip_and_validation():
    values = {
        "whitelist": {"users": ["2737855297"], "groups": ["1125257581"]},
        "blacklist": {"users": [], "groups": ["799147355"]},
    }
    cfg = Config.from_dict(validate_structured({"access": values}))
    out = structured_config(cfg)["access"]
    assert out == values
    # 字段归到聊天页（归类完整性测试会兜底，但这里点名）
    assert {
        "access.whitelist.users", "access.whitelist.groups",
        "access.blacklist.users", "access.blacklist.groups",
    } <= set(assign_pages(structured_config(Config()))["chat"])
    for table in ("whitelist", "blacklist"):
        for key in ("users", "groups"):
            for bad in ({}, "123", [None], None, [True], [1.5], ["   "]):
                payload = {"access": {table: {key: bad}}}
                with pytest.raises(ConfigValidationError):
                    validate_structured(payload)
                assert getattr(Config.from_dict(payload).access, table) == getattr(
                    Config().access, table
                )
    # WebUI 提交纯数字也认
    cfg = Config.from_dict(validate_structured({"access": {"blacklist": {"users": [123]}}}))
    assert cfg.access.blacklist.users == ["123"]


# ----------------------------------------------------------------------
# 集成：真实消息入口回放
# ----------------------------------------------------------------------


def _msg(sender, room="1125257581", chat_type="group", text="你好", **opts):
    return MessageEvent("recording", chat_type, room, sender, sender, text, **opts)


def _bot_setup(config, store):
    config.decision.min_reply_interval_seconds = 0
    config.decision.refractory_enabled = config.decision.proactive_window_enabled = False
    plan = '{"basis":"common","speak":true,"intent":"短附和","reason":"测试跟评"}'
    llm = ScriptedLLM({"fast": [plan] * 10, "chat": ["还行"] * 10})
    bot = RubenBot(config, store, llm, Persona("Ruben", "群友"))
    adapter = RecordingAdapter()
    bot.register_adapter(adapter)
    return bot, adapter, llm


def test_blacklisted_user_gets_no_reply_and_no_record(config, store):
    bot, adapter, llm = _bot_setup(config, store)
    bot.plugins = Mock()
    bot.prepare_voice = AsyncMock()
    bot.observe_emotion = Mock()
    config.access.blacklist.users = ["111"]
    asyncio.run(bot.handle_event(_msg("111", mentions_bot=True)))
    asyncio.run(bot.handle_event(_msg("111", chat_type="private", room="111")))
    assert not adapter.sent and not llm.calls and not bot.merger.pending
    assert not store.recent_messages("1125257581")
    assert [row["reason"] for row in store.list_decision_logs()] == [
        "blacklisted_user", "blacklisted_user",
    ]
    # 解除后同一条消息正常进裁定
    config.access.blacklist.users = []
    asyncio.run(bot.handle_event(_msg("111", mentions_bot=True)))
    assert len(adapter.sent) == 1


def test_blacklisted_group_blocks_everyone_in_it(config, store):
    bot, adapter, llm = _bot_setup(config, store)
    bot.plugins = Mock()
    bot.prepare_voice = AsyncMock()
    bot.observe_emotion = Mock()
    config.access.blacklist.groups = ["799147355"]
    asyncio.run(bot.handle_event(_msg("222", room="799147355", mentions_bot=True)))
    asyncio.run(bot.handle_event(_msg("222", room="1125257581", mentions_bot=True)))
    assert len(adapter.sent) == 1
    assert [row["reason"] for row in reversed(store.list_decision_logs())] == [
        "blacklisted_group", "mentioned",
    ]


def test_whitelist_only_mode(config, store):
    bot, adapter, llm = _bot_setup(config, store)
    bot.plugins = Mock()
    bot.prepare_voice = AsyncMock()
    bot.observe_emotion = Mock()
    config.access.whitelist.groups = ["1125257581"]
    asyncio.run(bot.handle_event(_msg("222", room="799147355", mentions_bot=True)))
    asyncio.run(bot.handle_event(_msg("222", room="1125257581", mentions_bot=True)))
    asyncio.run(bot.handle_event(_msg("222", chat_type="private", room="222")))
    assert len(adapter.sent) == 1
    assert [row["reason"] for row in reversed(store.list_decision_logs())] == [
        "not_whitelisted", "mentioned", "not_whitelisted",
    ]


def test_blacklist_beats_whitelist_in_live_flow(config, store):
    bot, adapter, llm = _bot_setup(config, store)
    bot.plugins = Mock()
    bot.prepare_voice = AsyncMock()
    bot.observe_emotion = Mock()
    config.access.whitelist.users = ["111"]
    config.access.blacklist.users = ["111"]
    asyncio.run(bot.handle_event(_msg("111", mentions_bot=True)))
    assert not adapter.sent and not llm.calls
    assert store.list_decision_logs()[0]["reason"] == "blacklisted_user"


def test_access_block_uses_guard_factor_in_decision_log(config, store):
    bot, adapter, llm = _bot_setup(config, store)
    bot.plugins = Mock()
    bot.prepare_voice = AsyncMock()
    bot.observe_emotion = Mock()
    config.access.blacklist.groups = ["799147355"]
    asyncio.run(bot.handle_event(_msg("222", room="799147355", mentions_bot=True)))
    row = store.list_decision_logs()[0]
    assert row["reason"] == "blacklisted_group"
    assert row["factors"].get("guard") == "blacklisted_group"
