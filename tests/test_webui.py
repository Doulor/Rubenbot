"""WebUI 后端 API 测试。

用 FastAPI 的 TestClient 直接打 app，不真正监听端口；只在启动安全校验
相关的用例里碰 uvicorn 配置。
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from rubenbot.config import Config
from rubenbot.memory.store import MemoryStore
from rubenbot.web.auth import (
    BindSecurityError,
    SessionSigner,
    check_bind_security,
    mask_secret,
)
from rubenbot.web.logbuffer import clear as clear_logs
from rubenbot.web.state import WebState, save_config_text

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from rubenbot.web.app import create_app  # noqa: E402

from conftest import write_manifest  # noqa: E402


# ----------------------------------------------------------------------
# 夹具
# ----------------------------------------------------------------------


@pytest.fixture()
def store():
    s = MemoryStore(":memory:")
    yield s
    s.close()


@pytest.fixture()
def config(tmp_path: Path) -> Config:
    cfg = Config()
    cfg.chat.bot_name = "Ruben"
    cfg.webui.host = "127.0.0.1"
    cfg.webui.port = 8765
    cfg.webui.password = ""
    # 人格文件落到临时目录，别碰仓库里的 data/SOUL.md
    cfg.persona_path = str(tmp_path / "SOUL.md")
    return cfg


@pytest.fixture()
def config_path(tmp_path: Path) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(
        "chat:\n  bot_name: Ruben\nwebui:\n  host: 127.0.0.1\n  port: 8765\n",
        encoding="utf-8",
    )
    return path


@pytest.fixture()
def state(config: Config, store: MemoryStore, config_path: Path) -> WebState:
    return WebState(config=config, store=store, config_path=config_path)


@pytest.fixture()
def client(state: WebState) -> TestClient:
    clear_logs()
    return TestClient(create_app(state))


@pytest.fixture()
def locked_client(config: Config, store: MemoryStore, config_path: Path) -> TestClient:
    config.webui.password = "s3cret-pass"
    state = WebState(
        config=config,
        store=store,
        config_path=config_path,
        signer=SessionSigner(config.webui.password),
    )
    return TestClient(create_app(state))


def seed(store: MemoryStore) -> None:
    now = time.time()
    store.upsert_person("snowluma", "1001", "阿花", now=now - 100)
    store.upsert_person("snowluma", "1002", "老周", now=now - 50)
    store.add_memory("snowluma:1001", "TA 在杭州做后端", category="identity", now=now - 40)
    store.add_memory("snowluma:1001", "TA 喜欢爬山", category="preference", now=now - 30)
    store.add_memory("snowluma:1002", "TA 养了一只橘猫", category="fact", now=now - 20)
    store.add_raw_message(
        platform="snowluma", chat_id="g1", sender_id="1001", sender_name="阿花", text="今天好累", ts=now - 10
    )
    store.add_raw_message(
        platform="snowluma",
        chat_id="g1",
        sender_id="__bot__",
        sender_name="Ruben",
        text="那就早点睡",
        ts=now - 9,
        processed=True,
    )
    store.add_decision_log(
        platform="snowluma",
        chat_id="g1",
        sender_name="阿花",
        sender_id="1001",
        text="今天好累",
        should_reply=False,
        reason="below_threshold",
        score=0.4,
        threshold=0.85,
        factors={"base": 0.1, "momentum": 0.3, "relevance": 0.0, "ratio_penalty": 0.0, "cooldown_penalty": 0.0},
        now=now - 5,
    )


# ----------------------------------------------------------------------
# 健康检查与登录
# ----------------------------------------------------------------------


def test_log_identity_fields_are_searchable_without_guessing_message_ids(client, store):
    import logging

    from rubenbot.web.logbuffer import RingBufferHandler

    store.upsert_person("telegram", "68", "早茶")
    handler = RingBufferHandler()
    logger = logging.getLogger("test.identity")
    for fields, message in [({}, "订单号 999"), ({"platform": "telegram", "chat_type": "private",
                                 "chat_id": "68", "sender_id": "68", "sender_name": "早茶"}, "收到消息")]:
        handler.emit(logger.makeRecord(logger.name, logging.INFO, __file__, 1, message, (), None, extra=fields))
    for query in ["早茶", "68", "telegram:68"]:
        rows = client.get("/api/logs", params={"q": query}).json()["items"]
        assert len(rows) == 1
        assert rows[0]["person_identity"]["name"] == "早茶"
        assert rows[0]["chat_identity"]["kind"] == "private"
    plain = client.get("/api/logs", params={"q": "999"}).json()["items"][0]
    assert "person_identity" not in plain and "chat_identity" not in plain


def test_people_memory_and_decision_identities(client, store):
    from rubenbot.memory.store import ProfileLine

    seed(store)
    store.upsert_identity("snowluma", "g1", kind="group", name="夜读会")
    store.upsert_identity("snowluma", "1001", name="花老师", group_id="g1")
    store.upsert_identity("snowluma", "1001", name="全局昵称")
    store.add_memory("snowluma:1001", "在群里领读", scope_type="group", scope_id="g1")
    store.save_profile("snowluma:1001", stable_lines=[ProfileLine(text="喜欢阅读")], status_lines=[])
    store.add_event("snowluma:1001", "讨论新书", source_chat="snowluma:g1", audience="group:g1")
    person = client.get("/api/people", params={"q": "全局昵称"}).json()["items"][0]
    assert person["identity"]["avatar_url"] == "https://q1.qlogo.cn/g?b=qq&nk=1001&s=640"
    detail = client.get("/api/people/snowluma:1001").json()
    assert detail["profile"]["stable_text"] == "喜欢阅读"
    assert detail["timeline"][0]["chat_identity"]["name"] == "夜读会"
    assert next(m for m in detail["memories"] if m["scope_type"] == "group")["chat_identity"]["name"] == "夜读会"
    for decision in (client.get("/api/overview").json()["recent_decisions"][0],
                     client.get("/api/decisions").json()["items"][0]):
        assert decision["sender_identity"]["name"] == "花老师"
        assert decision["chat_identity"]["name"] == "夜读会"


def test_gateway_audit_preserves_chat_kind_and_unknown_legacy_rows(client, store):
    store.upsert_person("snowluma", "42", "甲")
    store.upsert_identity("snowluma", "42", kind="group", name="棋社")
    for kind in ("group", "private", ""):
        store.add_gateway_audit(action="test", platform="snowluma", chat_id="42", chat_type=kind)
    legacy, private, group = [row["chat_identity"] for row in client.get("/api/gateway/audit").json()["items"]]
    assert (legacy["id"], legacy["name"], legacy["avatar_url"]) == ("42", "未知会话", "")
    assert private["name"] == "甲" and private["kind"] == "private"
    assert group["name"] == "棋社" and group["kind"] == "group"


def test_group_directory_fetches_once_and_manual_member_refresh_uses_source_group(client, state, store):
    from types import SimpleNamespace

    calls = []

    class Adapter:
        async def refresh_identities(self, *, chat_id, person_id):
            calls.append((chat_id, person_id))
            if person_id:
                return [{"id": person_id, "kind": "user", "group_id": chat_id, "name": "花老师"}]
            return [{"id": "88", "kind": "group", "name": "新书群"}]

    state.bot = SimpleNamespace(adapters={"snowluma": Adapter()})
    for _ in range(2):
        groups = {row["chat_id"]: row for row in client.get("/api/chats").json()["items"]}
        assert groups["88"]["chat_identity"]["name"] == "新书群"
        assert groups["88"]["message_count"] == 0
    assert calls == [(None, None)]
    body = {"platform": "snowluma", "chat_id": "88", "person_id": "72"}
    assert client.post("/api/identities/refresh", json=body).json()["refreshed"] == 1
    assert store.get_identity("snowluma", "72", group_id="88")["name"] == "花老师"
    assert store.get_identity("snowluma", "72") is None


def test_identity_refresh_requires_session(locked_client):
    assert locked_client.post("/api/identities/refresh", json={"platform": "snowluma"}).status_code == 401


def test_health_open_without_auth(client, state):
    from types import SimpleNamespace

    counts = dict(success=5, failed=3, timeout=1)
    state.bot = SimpleNamespace(sticker_behavior=SimpleNamespace(visual_counts=counts))
    response = client.get("/api/health")
    assert response.status_code == 200
    data = response.json()
    assert data["ok"] is True
    assert data["auth_required"] is False
    assert data["loopback_only"] is True
    assert data["vision"] == counts


def test_api_requires_session_when_password_set(locked_client):
    response = locked_client.get("/api/memories")
    assert response.status_code == 401
    assert response.json()["auth_required"] is True


def test_login_wrong_password_then_success(locked_client):
    wrong = locked_client.post("/api/login", json={"password": "nope"})
    assert wrong.status_code == 401
    assert locked_client.get("/api/memories").status_code == 401

    ok = locked_client.post("/api/login", json={"password": "s3cret-pass"})
    assert ok.status_code == 200
    assert "rubenbot_session" in locked_client.cookies
    assert locked_client.get("/api/memories").status_code == 200

    # 退出后再访问需要重新登录
    locked_client.post("/api/logout")
    assert locked_client.get("/api/memories").status_code == 401


def test_me_reports_state(locked_client, client):
    assert locked_client.get("/api/me").json()["authenticated"] is False
    assert client.get("/api/me").json()["authenticated"] is True


def test_non_loopback_bind_requires_password():
    cfg = Config()
    cfg.webui.host = "0.0.0.0"
    cfg.webui.password = ""
    with pytest.raises(BindSecurityError):
        check_bind_security(cfg.webui)

    cfg.webui.password = "x"
    check_bind_security(cfg.webui)  # 不抛异常

    cfg.webui.host = "localhost"
    cfg.webui.password = ""
    check_bind_security(cfg.webui)  # 本地名不需要口令

    cfg.webui.host = "::1"
    check_bind_security(cfg.webui)  # IPv6 回环


def test_create_app_refuses_non_loopback_without_password(store, config, tmp_path):
    config.webui.host = "192.168.1.10"
    config.webui.password = ""
    state = WebState(config=config, store=store, config_path=tmp_path / "config.yaml")
    with pytest.raises(BindSecurityError):
        create_app(state)


def test_session_signer_roundtrip_and_tamper():
    signer = SessionSigner("pw", ttl_hours=1)
    token = signer.issue(now=1000.0)
    session = signer.parse(token, now=1001.0)
    assert session is not None and session.user == "admin"
    assert signer.parse(token, now=1000.0 + 3600 * 2) is None  # 过期

    tampered = token[:-2] + ("AA" if not token.endswith("AA") else "BB")
    assert signer.parse(tampered, now=1001.0) is None

    other = SessionSigner("pw", ttl_hours=1)  # 独立密钥
    assert other.parse(token, now=1001.0) is None

    assert signer.verify_password("pw") is True
    assert signer.verify_password("PW") is False


# ----------------------------------------------------------------------
# 概览
# ----------------------------------------------------------------------


def test_overview_counts(client, store):
    seed(store)
    data = client.get("/api/overview").json()
    assert data["ok"] is True
    counts = data["counts"]
    assert counts["memories"] == 3
    assert counts["messages"] == 2
    assert counts["replies"] == 1
    assert counts["chats"] == 1
    assert counts["people"] == 2
    assert counts["decisions"] == 1
    assert len(data["recent_decisions"]) == 1
    assert data["recent_decisions"][0]["reason"] == "below_threshold"
    assert data["webui"]["host"] == "127.0.0.1"
    assert data["bot"]["running"] is False  # 没有 bot 实例


def test_overview_with_bot_instance(client, store, config):
    class FakeBot:
        def __init__(self):
            self.started_at = time.time() - 120
            self.last_message_at = time.time() - 5
            self.adapters = {}
            self.config = config

    state = client.app.state.web
    state.bot = FakeBot()
    data = client.get("/api/overview").json()
    assert data["bot"]["running"] is True
    assert data["bot"]["uptime_seconds"] >= 100


# ----------------------------------------------------------------------
# 记忆
# ----------------------------------------------------------------------


def test_usage_api_returns_7_day_aggregate(client, store):
    now = time.time()
    store.add_llm_usage(task="chat", model="m-big", prompt_tokens=100, completion_tokens=20, latency_ms=120, ts=now - 3600)
    store.add_llm_usage(task="extract", model="m-small", prompt_tokens=5, completion_tokens=1, latency_ms=60, ts=now - 1800)
    store.add_llm_usage(task="extract", model="m-small", ok=False, latency_ms=50, ts=now - 1700)
    # 8 天前的数据不在默认 7 天窗口里
    store.add_llm_usage(task="chat", model="m-big", prompt_tokens=9999, ts=now - 8 * 86400)

    data = client.get("/api/usage").json()
    assert data["ok"] is True
    assert data["days"] == 7
    total = data["total"]
    assert total["calls"] == 3
    assert total["ok_calls"] == 2
    assert total["failed_calls"] == 1
    assert total["total_tokens"] == 126
    by_task = {item["task"]: item for item in data["by_task"]}
    assert set(by_task) == {"chat", "extract"}
    assert by_task["chat"]["total_tokens"] == 120
    assert by_task["extract"]["calls"] == 2
    assert by_task["extract"]["failed_calls"] == 1
    assert data["by_model"]

    # days 参数可控
    wide = client.get("/api/usage", params={"days": 30}).json()
    assert wide["total"]["total_tokens"] == 9999 + 126


def test_usage_api_empty_and_validation(client):
    data = client.get("/api/usage").json()
    assert data["total"]["calls"] == 0
    assert data["by_task"] == []
    # 非法天数额被夹到合理范围而不是 500
    assert client.get("/api/usage", params={"days": 0}).json()["days"] == 1
    assert client.get("/api/usage", params={"days": 999}).json()["days"] == 90
    assert client.get("/api/usage", params={"days": "abc"}).status_code == 422


def test_usage_api_requires_session(locked_client):
    assert locked_client.get("/api/usage").status_code == 401


# ----------------------------------------------------------------------
# 记忆
# ----------------------------------------------------------------------


def test_memory_list_search_and_filter(client, store):
    seed(store)
    data = client.get("/api/memories").json()
    assert data["total"] == 3
    assert len(data["items"]) == 3

    search = client.get("/api/memories", params={"q": "杭州"}).json()
    assert search["total"] == 1
    assert "杭州" in search["items"][0]["content"]

    by_person = client.get("/api/memories", params={"person_id": "snowluma:1001"}).json()
    assert by_person["total"] == 2

    paged = client.get("/api/memories", params={"limit": 1, "offset": 1}).json()
    assert len(paged["items"]) == 1
    assert paged["total"] == 3


def test_memory_search_escapes_like_wildcards(client, store):
    store.add_memory("p:1", "100% 确定的事")
    store.add_memory("p:1", "普通记忆")
    data = client.get("/api/memories", params={"q": "%"}).json()
    assert data["total"] == 1


def test_memory_create_update_delete_with_log(client, store):
    seed(store)
    created = client.post(
        "/api/memories",
        json={"person_id": "snowluma:1002", "content": "TA 最近在学摄影", "category": "preference"},
    )
    assert created.status_code == 200
    memory = created.json()["item"]
    assert memory["source"] == "user"
    assert memory["scope_type"] == "global"

    updated = client.put(f"/api/memories/{memory['id']}", json={"content": "TA 在学胶片摄影"}).json()
    assert updated["item"]["content"] == "TA 在学胶片摄影"

    deleted = client.delete(f"/api/memories/{memory['id']}")
    assert deleted.status_code == 200
    log_id = deleted.json()["log_id"]
    assert store.get_memory(memory["id"]) is None

    log = client.get("/api/memory-log").json()["items"]
    assert log[0]["id"] == log_id
    assert log[0]["action"] == "drop"
    assert log[0]["before"][0]["content"] == "TA 在学胶片摄影"

    restored = client.post(f"/api/memory-log/{log_id}/restore")
    assert restored.status_code == 200
    assert store.get_memory(memory["id"]) is not None
    # 重复撤销应报冲突
    assert client.post(f"/api/memory-log/{log_id}/restore").status_code == 409


def test_memory_validation(client, store):
    seed(store)
    assert client.post("/api/memories", json={"person_id": "p", "content": ""}).status_code == 422
    assert client.post("/api/memories", json={"person_id": "", "content": "x"}).status_code == 422
    assert (
        client.post("/api/memories", json={"person_id": "p", "content": "x", "category": "bogus"}).status_code
        == 422
    )
    assert (
        client.post(
            "/api/memories", json={"person_id": "p", "content": "x", "scope_type": "group"}
        ).status_code
        == 422
    )
    assert client.put("/api/memories/99999", json={"content": "x"}).status_code == 404
    assert client.delete("/api/memories/99999").status_code == 404
    assert client.post("/api/memory-log/99999/restore").status_code == 404


def test_memory_group_scope(client, store):
    seed(store)
    created = client.post(
        "/api/memories",
        json={"person_id": "snowluma:1001", "content": "这个群里 TA 负责组织活动", "scope_type": "group", "scope_id": "g1"},
    ).json()["item"]
    assert created["scope_id"] == "g1"
    filtered = client.get("/api/memories", params={"scope_type": "group"}).json()
    assert filtered["total"] == 1


# ----------------------------------------------------------------------
# 人物
# ----------------------------------------------------------------------


def test_people_list_and_detail(client, store):
    seed(store)
    people = client.get("/api/people").json()["items"]
    assert len(people) == 2
    by_id = {p["person_id"]: p for p in people}
    assert by_id["snowluma:1001"]["memory_count"] == 2
    assert by_id["snowluma:1002"]["display_name"] == "老周"

    detail = client.get("/api/people/snowluma:1001").json()
    assert detail["person"]["display_name"] == "阿花"
    assert len(detail["memories"]) == 2

    assert client.get("/api/people/snowluma:404").status_code == 404


def test_people_search(client, store):
    seed(store)
    data = client.get("/api/people", params={"q": "老周"}).json()
    assert len(data["items"]) == 1


# ----------------------------------------------------------------------
# 群组与意愿
# ----------------------------------------------------------------------


def test_chats_include_decision_summary(client, store):
    seed(store)
    data = client.get("/api/chats").json()
    assert len(data["items"]) == 1
    chat = data["items"][0]
    assert chat["chat_id"] == "g1"
    assert chat["message_count"] == 2
    assert {"configured", "activity_multiplier", "quiet_hours"}.isdisjoint(chat)
    assert len(chat["recent_decisions"]) == 1


def test_retired_group_decision_routes_cannot_read_or_write(client, config_path):
    original = config_path.read_bytes()
    assert client.get("/api/chats/g1/decision").status_code == 404
    assert client.put("/api/chats/g1/decision", json={"activity_multiplier": 1.5}).status_code == 404
    assert config_path.read_bytes() == original


def test_legacy_group_settings_do_not_create_chat_cards(client, state):
    # 老配置仍能启动，但没有群目录或消息的旧群号不是一个会话。
    state.config = Config.from_raw({"decision": {"groups": {"ghost": {"base": 0.8}}}})
    assert client.get("/api/chats").json()["items"] == []
    assert "group_identities" not in client.get("/api/config").json()


def test_recent_decisions_scope_by_platform_and_chat_type(client, store):
    # 同一群号、私聊号可能重合，列表摘要与详情日志只显示本会话裁定。
    for platform, kind in [("snowluma", "group"), ("snowluma", "private"), ("telegram", "group")]:
        store.add_raw_message(platform=platform, chat_id="42", chat_type=kind, sender_id="12", text="消息")
        store.add_decision_log(platform=platform, chat_id="42", chat_type=kind, reason="attention_skip",
                               factors={"effective_talk_value": 0.5})
    chats = client.get("/api/chats").json()["items"]
    assert len(chats) == 3
    for chat in chats:
        scope = {key: chat[key] for key in ("platform", "chat_id", "chat_type")}
        logs = client.get("/api/decisions", params=scope).json()["items"]
        assert chat["recent_decisions"] == logs
        assert len(logs) == 1
        assert {key: logs[0][key] for key in scope} == scope
        assert logs[0]["reason"] == "attention_skip"
        assert logs[0]["factors"]["effective_talk_value"] == 0.5


def test_decisions_list_and_filter(client, store):
    seed(store)
    store.add_decision_log(platform="snowluma", chat_id="g2", text="另一个群", should_reply=True, score=0.9, threshold=0.85)
    all_items = client.get("/api/decisions").json()["items"]
    assert len(all_items) == 2
    only_g1 = client.get("/api/decisions", params={"chat_id": "g1"}).json()["items"]
    assert len(only_g1) == 1
    assert only_g1[0]["factors"]["base"] == 0.1


# ----------------------------------------------------------------------
# 提醒（只读列表）
# ----------------------------------------------------------------------


def test_reminders_list_is_read_only(client, store):
    job = store.add_scheduled_job(
        kind="reminder",
        fire_at=time.time() + 600,
        platform="snowluma",
        chat_id="1001",
        chat_type="private",
        payload={"text": "吃药", "requester_name": "阿花"},
        created_by="snowluma:1001",
    )
    # 其它 kind 不该混进提醒列表
    store.add_scheduled_job(kind="other", fire_at=time.time() + 60, platform="snowluma", chat_id="g1")
    items = client.get("/api/reminders").json()["items"]
    assert len(items) == 1
    assert items[0]["id"] == job.id
    assert items[0]["text"] == "吃药" and items[0]["requester_name"] == "阿花"
    # 一期没有取消入口
    for method in (client.post, client.delete, client.put):
        assert method(f"/api/reminders/{job.id}").status_code in (404, 405)

    # 已执行的不再出现在待执行列表
    store.finish_scheduled_job(job.id, status="done")
    assert client.get("/api/reminders").json()["items"] == []


# ----------------------------------------------------------------------
# 情绪与好感度
# ----------------------------------------------------------------------


def test_emotion_status_card(client, store):
    seed(store)
    now = time.time()
    store.set_affinity("snowluma:1001", 82.0, now=now)
    store.set_affinity("snowluma:1002", 31.0, now=now)
    store.add_affinity_log("snowluma:1001", 1.0, reason="被夸", place="snowluma:g1", now=now)
    store.set_mood("开心", 0.6, now=now)

    payload = client.get("/api/emotion").json()
    assert payload["ok"] is True
    assert payload["enabled"] is True
    assert payload["mood"]["mood"] == "开心"
    assert "threshold_adjust" not in payload
    top = payload["affinity"]["top"]
    assert [(item["display_name"], item["band"]) for item in top] == [("阿花", "亲近"), ("老周", "冷淡")]
    assert payload["affinity"]["tracked"] == 2
    assert payload["recent_changes"][0]["reason"] == "被夸"
    assert payload["recent_changes"][0]["display_name"] == "阿花"


def test_emotion_status_empty(client):
    payload = client.get("/api/emotion").json()
    assert payload["ok"] is True
    assert payload["mood"]["mood"] == "平静"
    assert payload["affinity"] == {"top": [], "bottom": [], "tracked": 0}
    assert payload["recent_changes"] == []


def test_emotion_status_uses_running_bot_engine(client, store, config):
    from rubenbot.emotion import EmotionEngine

    state = client.app.state.web
    engine = EmotionEngine(store, config.emotion, now_fn=lambda: 1_000_000.0)
    engine.react("委屈", 0.6, now=1_000_000.0)

    class FakeBot:
        emotion = engine

    state.bot = FakeBot()
    payload = client.get("/api/emotion").json()
    assert payload["mood"]["mood"] == "委屈"


# ----------------------------------------------------------------------
# 插件
# ----------------------------------------------------------------------


def test_plugins_toggle_runtime(client, store, config, tmp_path):
    from rubenbot.plugins.loader import PluginManager

    plugins = PluginManager(config, store)
    state = client.app.state.web
    state.plugins = plugins
    # 手工塞一个已加载的插件，manifest 用临时目录里的一份（不合规的不能启用）
    from rubenbot.plugins.loader import Plugin

    demo_dir = tmp_path / "demo"
    write_manifest(demo_dir, "demo")
    from rubenbot.plugins.manifest import load_manifest

    plugins.plugins["demo"] = Plugin(
        name="demo",
        path=demo_dir,
        enabled=True,
        manifest=load_manifest(demo_dir),
    )

    listing = client.get("/api/plugins").json()["items"]
    assert listing[0]["name"] == "demo"
    assert listing[0]["enabled"] is True

    plugins.plugins["demo"].loaded = True

    disabled = client.post("/api/plugins/demo", json={"enabled": False}).json()
    assert disabled["items"][0]["enabled"] is False

    enabled = client.post("/api/plugins/demo", json={"enabled": True}).json()
    assert enabled["items"][0]["enabled"] is True

    assert client.post("/api/plugins/nope", json={"enabled": True}).status_code == 404


def test_plugins_without_manager(client, tmp_path):
    """独立 WebUI 模式：没有插件管理器时仍能按目录列出插件，但不能热切换。"""
    state = client.app.state.web
    state.plugins = None
    state.config.plugins.dir = str(tmp_path / "empty-plugins")
    assert client.get("/api/plugins").json()["items"] == []
    assert client.post("/api/plugins/demo", json={"enabled": True}).status_code == 404


def test_structured_save_without_manager_marks_plugins_restart(client, tmp_path):
    """独立 WebUI 模式保存插件开关：如实标注需要重启，不假装热生效。"""
    import yaml

    root = tmp_path / "plugins"
    (root / "alpha").mkdir(parents=True)
    (root / "alpha" / "plugin.py").write_text("def register(ctx):\n    pass\n", encoding="utf-8")
    write_manifest(root / "alpha", "alpha", permissions=["read_messages"])
    state = client.app.state.web
    state.plugins = None
    state.config.plugins.dir = str(root)
    state.config.plugins.enabled = []

    state.config_path.write_text(yaml.safe_dump({"plugins": {"dir": str(root)}}))
    result = client.put("/api/config", json={"config": {"plugins": {"enabled": ["alpha"]}}}).json()
    assert result["restart_required"] is True
    assert "plugins.enabled" in result["requires_restart"]
    assert result["resolution"]["plugins.enabled"] == "restart"
    assert "插件" in result["message"]
    data = yaml.safe_load(state.config_path.read_text(encoding="utf-8"))
    assert data["plugins"]["enabled"] == ["alpha"]

    assert state.plugin_list()[0]["permissions"]["granted"] == ["read_messages"]

    # 换成运行中的 bot（有插件管理器）则同一改动是热生效
    from rubenbot.plugins.loader import PluginManager

    state.plugins = PluginManager(state.config, state.store)
    result = client.put("/api/config", json={"config": {"plugins": {"enabled": []}}}).json()
    assert result["restart_required"] is False
    assert result["resolution"]["plugins.enabled"] == "hot"


def test_plugins_toggle_without_manager_persists_and_says_restart(client, tmp_path):
    """独立 WebUI 模式下的开关：写进配置，并如实标注需要重启（不假装热生效）。"""
    import yaml

    root = tmp_path / "plugins"
    (root / "alpha").mkdir(parents=True)
    (root / "alpha" / "plugin.py").write_text("def register(ctx):\n    pass\n", encoding="utf-8")
    write_manifest(root / "alpha", "alpha", permissions=["read_messages"])
    state = client.app.state.web
    state.plugins = None
    state.config.plugins.dir = str(root)
    state.config.plugins.enabled = []

    result = client.post("/api/plugins/alpha", json={"enabled": True}).json()
    assert result["ok"] is True
    assert result["persisted"] is True
    assert result["restart_required"] is True
    assert "重启" in result["message"]
    assert result["items"][0]["enabled"] is True
    data = yaml.safe_load(state.config_path.read_text(encoding="utf-8"))
    assert data["plugins"]["enabled"] == ["alpha"]
    assert state.config.plugins.enabled == ["alpha"]

    result = client.post("/api/plugins/alpha", json={"enabled": False}).json()
    assert result["items"][0]["enabled"] is False
    data = yaml.safe_load(state.config_path.read_text(encoding="utf-8"))
    assert data["plugins"]["enabled"] == []


def test_plugins_list_scans_dir_without_manager(client, tmp_path):
    root = tmp_path / "plugins"
    (root / "alpha").mkdir(parents=True)
    (root / "alpha" / "plugin.py").write_text("def register(ctx):\n    pass\n", encoding="utf-8")
    state = client.app.state.web
    state.plugins = None
    state.config.plugins.dir = str(root)
    state.config.plugins.enabled = []

    items = client.get("/api/plugins").json()["items"]
    assert [item["name"] for item in items] == ["alpha"]
    assert items[0]["enabled"] is False

    state.config.plugins.enabled = ["alpha"]
    items = client.get("/api/plugins").json()["items"]
    assert items[0]["enabled"] is True


def test_plugin_toggle_writes_config(client, store, config, config_path, tmp_path):
    """插件开关：热生效并写回 config.yaml 的 plugins.enabled。"""
    import yaml

    from rubenbot.plugins.loader import PluginManager

    root = tmp_path / "plugins"
    (root / "alpha").mkdir(parents=True)
    (root / "alpha" / "plugin.py").write_text(
        "def register(ctx):\n"
        "    @ctx.command('alpha')\n"
        "    async def alpha(runtime, event, args):\n"
        "        return 'ok'\n",
        encoding="utf-8",
    )
    write_manifest(root / "alpha", "alpha", hooks=["command"])
    (root / "beta").mkdir()
    (root / "beta" / "plugin.py").write_text("def register(ctx):\n    pass\n", encoding="utf-8")
    write_manifest(root / "beta", "beta")

    config.plugins.dir = str(root)
    config.plugins.enabled = []
    plugins = PluginManager(config, store)
    plugins.load_all()
    state = client.app.state.web
    state.plugins = plugins
    state.config = config

    # 默认全关：发现的插件都在列表里，但一个都没加载
    listing = client.get("/api/plugins").json()
    assert listing["hot_reload"] is True
    assert listing["restart_required"] is False
    assert {item["name"] for item in listing["items"]} == {"alpha", "beta"}
    assert all(item["enabled"] is False for item in listing["items"])
    assert plugins.enabled_plugins == []

    enabled = client.post("/api/plugins/alpha", json={"enabled": True}).json()
    assert enabled["ok"] is True
    assert enabled["restart_required"] is False
    assert enabled["persisted"] is True
    by_name = {item["name"]: item for item in enabled["items"]}
    assert by_name["alpha"]["enabled"] is True
    assert by_name["alpha"]["loaded"] is True
    assert by_name["beta"]["enabled"] is False
    # 热生效：钩子已注册、配置内存同步
    assert plugins.plugins["alpha"].loaded is True
    assert config.plugins.enabled == ["alpha"]

    data = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert data["plugins"]["enabled"] == ["alpha"]
    assert data["chat"]["bot_name"] == "Ruben"  # 其它段保留

    disabled = client.post("/api/plugins/alpha", json={"enabled": False}).json()
    assert disabled["items"][0]["enabled"] is False
    assert plugins.plugins["alpha"].enabled is False
    data = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert data["plugins"]["enabled"] == []

    assert client.post("/api/plugins/nope", json={"enabled": True}).status_code == 404


# ----------------------------------------------------------------------
# 日志
# ----------------------------------------------------------------------


def test_logs_endpoint(client):
    import logging

    from rubenbot.web.logbuffer import install

    install()
    logging.getLogger("rubenbot.test").warning("一条测试日志")
    data = client.get("/api/logs", params={"q": "测试日志"}).json()
    assert any("一条测试日志" in item["message"] for item in data["items"])

    warnings_only = client.get("/api/logs", params={"level": "WARNING", "q": "测试日志"}).json()
    assert warnings_only["items"]
    infos = client.get("/api/logs", params={"level": "ERROR", "q": "测试日志"}).json()
    assert infos["items"] == []


# ----------------------------------------------------------------------
# 设置
# ----------------------------------------------------------------------


def test_get_and_put_config(client, config_path, state):
    data = client.get("/api/config").json()
    assert data["path"] == str(config_path)
    assert "bot_name" in data["text"]
    assert data["effective"]["chat"]["bot_name"] == "Ruben"

    new_text = "chat:\n  bot_name: 小R\n"
    saved = client.put("/api/config", json={"text": new_text})
    assert saved.status_code == 200
    assert saved.json()["restart_required"] is True
    assert config_path.read_text(encoding="utf-8") == new_text
    # 留了备份
    backup = config_path.with_name(config_path.name + ".bak")
    assert backup.exists()
    assert "bot_name: Ruben" in backup.read_text(encoding="utf-8")


def test_put_config_rejects_invalid_yaml(client, config_path):
    original = config_path.read_text(encoding="utf-8")
    bad = client.put("/api/config", json={"text": "a: [unclosed"})
    assert bad.status_code == 422
    assert config_path.read_text(encoding="utf-8") == original

    not_mapping = client.put("/api/config", json={"text": "- a\n- b\n"})
    assert not_mapping.status_code == 422


def test_save_config_text_creates_missing_file(tmp_path):
    target = tmp_path / "nested" / "config.yaml"
    backup = save_config_text(target, "chat: {}\n")
    assert backup is None
    assert target.read_text(encoding="utf-8") == "chat: {}\n"


def test_config_masks_secrets(client, config_path, store, state):
    state.config.llm.api_key = "sk-abcdefghijklmn"
    state.config.webui.password = "hunter2"
    data = client.get("/api/config").json()
    assert data["effective"]["llm"]["api_key"] != "sk-abcdefghijklmn"
    assert data["effective"]["llm"]["api_key"].startswith("sk")
    assert data["effective"]["webui"]["password"] == ""
    assert "hunter2" not in str(data["effective"])


def test_mask_secret():
    assert mask_secret("") == ""
    assert mask_secret("ab") == "**"
    assert mask_secret("abcdefgh") == "ab****gh"


# ----------------------------------------------------------------------
# 人设
# ----------------------------------------------------------------------


def test_persona_get_defaults_without_creating_file(client, config):
    data = client.get("/api/persona").json()
    assert data["path"] == config.persona_path
    assert data["exists"] is False
    assert data["in_sync"] is True
    assert data["hot_reload"] is False
    # GET 只读，不应顺手把默认人格写到磁盘
    assert not Path(config.persona_path).exists()
    assert "Ruben" in data["effective"]


def test_put_persona_roundtrip_and_backup(client, config):
    new_text = "# SOUL\n\n你是一只猫，说话带喵。\n"
    saved = client.put("/api/persona", json={"text": new_text})
    assert saved.status_code == 200
    body = saved.json()
    assert body["applied"] is False
    assert body["restart_required"] is True
    assert "下次启动生效" in body["message"]
    assert Path(config.persona_path).read_text(encoding="utf-8") == new_text

    # 再次保存会留下上一版的 .bak 备份
    second = client.put("/api/persona", json={"text": "# SOUL\n\n第二版\n"})
    assert second.status_code == 200
    backup = Path(config.persona_path).with_name("SOUL.md.bak")
    assert backup.read_text(encoding="utf-8") == new_text

    data = client.get("/api/persona").json()
    assert data["text"] == "# SOUL\n\n第二版\n"
    assert data["effective"] == "# SOUL\n\n第二版\n"
    assert data["in_sync"] is True
    assert data["chars"] == len(data["text"])


def test_put_empty_persona_rejected(client, config):
    path = Path(config.persona_path)
    path.write_text("# SOUL\n\n原人格\n", encoding="utf-8")

    for payload in ({"text": ""}, {"text": "   \n\t "}, {}):
        response = client.put("/api/persona", json=payload)
        assert response.status_code == 422, payload
    assert path.read_text(encoding="utf-8") == "# SOUL\n\n原人格\n"


def test_reset_persona_restores_default(client, config):
    from rubenbot.persona import DEFAULT_PERSONA

    client.put("/api/persona", json={"text": "# SOUL\n\n临时人格\n"})
    reset = client.post("/api/persona/reset")
    assert reset.status_code == 200
    assert Path(config.persona_path).read_text(encoding="utf-8") == DEFAULT_PERSONA
    assert client.get("/api/persona").json()["effective"] == DEFAULT_PERSONA


def test_persona_preview_includes_scene(config, store):
    state = WebState(config=config, store=store, config_path=Path("config.yaml"))
    with TestClient(create_app(state)) as c:
        preview = c.get("/api/persona/preview").json()
    assert "当前是群聊" in preview["prompt"]
    assert "这里会放检索到的记忆" in preview["prompt"]
    assert preview["source"] == "file"


def test_persona_example_preview_without_bot(client, config, tmp_path):
    examples = tmp_path / "examples.json"
    examples.write_text('["只读预览"]', encoding="utf-8")
    config.persona_examples_path = str(examples)
    config.persona_examples_position = "before"
    prompt = client.get("/api/persona/preview").json()["prompt"]
    assert prompt.index("只读预览") < prompt.index("# SOUL")
    assert not Path(config.persona_path).exists()
    config.persona_examples_enabled = False
    assert "我说话的样子" not in client.get("/api/persona/preview").json()["prompt"]


def test_persona_examples_startup_and_hot_reload(tmp_path):
    import asyncio

    from rubenbot.__main__ import build_bot

    config_path = tmp_path / "config.yaml"
    soul = tmp_path / "SOUL.md"
    soul.write_text("# 旧人格", encoding="utf-8")
    config_path.write_text(f"persona: {soul}\ndatabase_path: ':memory:'\n", encoding="utf-8")
    bot, llm, store = build_bot(Config.load(config_path))
    try:
        assert bot.persona.system_prompt().startswith("# 旧人格\n\n## 我说话的样子")
        examples = tmp_path / "examples.json"
        examples.write_text('["新示例", "第二条"]', encoding="utf-8")
        options = {"examples_path": str(examples), "examples_count": 1, "examples_position": "before"}
        with TestClient(create_app(WebState.from_bot(bot, config_path))) as c:
            result = c.put("/api/config", json={"config": {"persona": options}}).json()
            assert result["requires_restart"] == []
            assert result["applied"] == ["persona"]
            assert result["resolution"] == {f"persona.{key}": "hot" for key in options}
            assert result["structured"]["persona"] == {"path": str(soul), "examples_enabled": True, **options}
            assert bot.context.persona.system_prompt().startswith("## 我说话的样子\n新示例\n\n# 旧人格\n")
            assert c.put("/api/persona", json={"text": "# 新人格"}).json()["applied"]
            prompt = bot.persona.system_prompt()
            assert prompt.startswith("## 我说话的样子\n新示例\n\n# 新人格\n")
            assert c.get("/api/persona/preview").json()["prompt"].startswith(prompt)
            invalid = c.put("/api/config", json={"config": {"persona": {"examples_position": "middle"}}})
            assert invalid.status_code == 422
            c.put("/api/config", json={"config": {"persona": {"examples_enabled": False}}}).raise_for_status()
            assert bot.persona.system_prompt().startswith("# 新人格\n")
    finally:
        asyncio.run(llm.close())
        store.close()


def test_persona_examples_crud(client, config, tmp_path):
    examples_path = tmp_path / "reply_examples.json"
    config.persona_examples_path = str(examples_path)

    # 文件还不存在时返回空列表，不报错也不建文件
    data = client.get("/api/persona/examples").json()
    assert data["total"] == 0
    assert data["active"] == 0
    assert data["examples"] == []
    assert data["enabled"] is True
    assert data["count"] == 5
    assert not examples_path.exists()

    # 新增一段对话：说话人按出现顺序归一，加载器按 limit 5 和 10 都能读
    convo = [
        {"speaker": "A", "text": "还有现在真的还需要古法编程吗"},
        {"speaker": "B", "text": "学了总比没学好"},
        {"speaker": "C", "text": "需要学一些底层吧"},
        {"speaker": "C", "text": "不然就成许愿编程了"},
    ]
    added = client.post("/api/persona/examples", json={"turns": convo}).json()
    assert added["total"] == 1
    assert added["active"] == 1
    assert added["examples"] == [convo]
    assert json.loads(examples_path.read_text(encoding="utf-8")) == [convo]
    from rubenbot.persona import load_reply_examples

    assert load_reply_examples(examples_path, limit=5) == [convo]
    assert load_reply_examples(examples_path, limit=10) == [convo]

    # 旧的单条 text 仍兼容：落成一轮对话
    added = client.post("/api/persona/examples", json={"text": "  情境：A Ruben：你好  "}).json()
    assert added["examples"][1] == [{"speaker": "", "text": "情境：A Ruben：你好"}]

    # 重复与空内容被拒，文件不动
    assert client.post("/api/persona/examples", json={"turns": convo}).status_code == 422
    for bad in ({"text": ""}, {"text": "   "}, {}, {"turns": []}, {"turns": [{"speaker": "A", "text": ""}]}):
        assert client.post("/api/persona/examples", json=bad).status_code == 422
    assert json.loads(examples_path.read_text(encoding="utf-8")) == [
        convo, [{"speaker": "", "text": "情境：A Ruben：你好"}]
    ]

    # 话语子资源：往第一段对话里直接加一轮、改一轮、删一轮
    added = client.post("/api/persona/examples/0/turns", json={"speaker": "A", "text": "那我先去学学"}).json()
    assert added["examples"][0] == convo + [{"speaker": "A", "text": "那我先去学学"}]
    assert client.post("/api/persona/examples/0/turns", json={"text": ""}).status_code == 422
    assert client.post("/api/persona/examples/9/turns", json={"speaker": "A", "text": "x"}).status_code == 404
    updated = client.put("/api/persona/examples/0/turns/1", json={"speaker": "B", "text": "学了总比没学好·改"}).json()
    assert updated["examples"][0][1] == {"speaker": "B", "text": "学了总比没学好·改"}
    assert client.put("/api/persona/examples/0/turns/9", json={"speaker": "A", "text": "x"}).status_code == 404
    # 删掉第一轮后说话人重新按出现顺序归一：B→A，C→B，A→C
    deleted = client.delete("/api/persona/examples/0/turns/0").json()
    assert deleted["examples"][0] == [
        {"speaker": "A", "text": "学了总比没学好·改"},
        {"speaker": "B", "text": "需要学一些底层吧"},
        {"speaker": "B", "text": "不然就成许愿编程了"},
        {"speaker": "C", "text": "那我先去学学"},
    ]
    assert client.delete("/api/persona/examples/0/turns/9").status_code == 404

    # 删掉一段对话的最后一轮，整段对话一起移除
    single = client.post("/api/persona/examples", json={"text": "只有一轮"}).json()
    assert single["total"] == 3
    removed = client.delete("/api/persona/examples/2/turns/0").json()
    assert removed["total"] == 2
    assert removed["examples"] == [
        [
            {"speaker": "A", "text": "学了总比没学好·改"},
            {"speaker": "B", "text": "需要学一些底层吧"},
            {"speaker": "B", "text": "不然就成许愿编程了"},
            {"speaker": "C", "text": "那我先去学学"},
        ],
        [{"speaker": "", "text": "情境：A Ruben：你好"}],
    ]

    # 整段改、整段删
    updated = client.put("/api/persona/examples/1", json={"turns": [{"speaker": "A", "text": "第二段·改"}]}).json()
    assert updated["examples"][1] == [{"speaker": "A", "text": "第二段·改"}]
    assert client.put("/api/persona/examples/1", json={"turns": removed["examples"][0]}).status_code == 422
    assert client.put("/api/persona/examples/3", json={"turns": [{"speaker": "A", "text": "x"}]}).status_code == 404
    assert client.put("/api/persona/examples/-1", json={"turns": [{"speaker": "A", "text": "x"}]}).status_code == 404
    deleted = client.delete("/api/persona/examples/0").json()
    assert deleted["examples"] == [[{"speaker": "A", "text": "第二段·改"}]]
    assert client.delete("/api/persona/examples/2").status_code == 404
    assert load_reply_examples(examples_path, limit=10) == [[{"speaker": "A", "text": "第二段·改"}]]


def test_persona_examples_settings(client, config, tmp_path, config_path):
    examples_path = tmp_path / "reply_examples.json"
    examples_path.write_text('["一条", "两条", "三条"]', encoding="utf-8")
    config.persona_examples_path = str(examples_path)
    # 配置原文里也要有同样的路径，否则结构化保存合并后会回到默认路径
    config_path.write_text(
        f"persona:\n  path: {config.persona_path}\n  examples_path: {examples_path}\n",
        encoding="utf-8",
    )

    data = client.get("/api/persona/examples").json()
    assert data["total"] == 3
    assert data["active"] == 3  # count 默认 5，大于总数

    # 生效数改成 1：热生效，不用重启
    result = client.put("/api/persona/examples/settings", json={"count": 1}).json()
    assert result["requires_restart"] == []
    assert result["examples"]["count"] == 1
    assert result["examples"]["active"] == 1
    assert result["examples"]["total"] == 3
    assert Config.load(config_path).persona_examples_count == 1

    # 停用：active 归零，列表本身不动
    result = client.put("/api/persona/examples/settings", json={"enabled": False}).json()
    assert result["examples"]["enabled"] is False
    assert result["examples"]["active"] == 0
    assert result["examples"]["total"] == 3

    # 非法输入
    for bad in ({"count": -1}, {"count": "3"}, {"count": 1.5}, {"enabled": "yes"}, {"foo": 1}, {}):
        assert client.put("/api/persona/examples/settings", json=bad).status_code == 422, bad


def test_persona_examples_require_login(locked_client):
    assert locked_client.get("/api/persona/examples").status_code == 401
    assert locked_client.post("/api/persona/examples", json={"text": "x"}).status_code == 401
    assert locked_client.put("/api/persona/examples/0", json={"text": "x"}).status_code == 401
    assert locked_client.delete("/api/persona/examples/0").status_code == 401
    assert locked_client.post("/api/persona/examples/0/turns", json={"speaker": "A", "text": "x"}).status_code == 401
    assert locked_client.put("/api/persona/examples/0/turns/0", json={"speaker": "A", "text": "x"}).status_code == 401
    assert locked_client.delete("/api/persona/examples/0/turns/0").status_code == 401
    assert locked_client.put("/api/persona/examples/settings", json={"count": 1}).status_code == 401


def test_persona_hot_reload_into_running_bot(config, store):
    """运行中的 bot PUT 新人设后，build_context 拼出的系统提示词立即包含新文本。"""
    import asyncio

    from conftest import ScriptedLLM

    from rubenbot.adapters.base import MessageEvent
    from rubenbot.core import RubenBot
    from rubenbot.persona import Persona

    old_text = "# SOUL\n\n你是旧人格。\n"
    Path(config.persona_path).write_text(old_text, encoding="utf-8")
    bot = RubenBot(config, store, ScriptedLLM(), Persona(name="Ruben", text=old_text))

    state = WebState.from_bot(bot, Path("config.yaml"))
    app = create_app(state)
    from fastapi.testclient import TestClient

    with TestClient(app) as c:
        new_text = "# SOUL\n\n你是新人格，说话很冲。\n"
        saved = c.put("/api/persona", json={"text": new_text}).json()
        assert saved["applied"] is True
        assert saved["restart_required"] is False
        assert "已生效" in saved["message"]
        assert saved["persona"]["effective"] == new_text
        assert saved["persona"]["effective_source"] == "bot"

        event = MessageEvent(
            platform="recording",
            chat_type="group",
            chat_id="g1",
            sender_id="u1",
            sender_name="阿花",
            text="在吗",
        )
        messages = asyncio.run(bot.build_context(event))
        assert new_text.strip() in messages[0]["content"]
        assert "旧人格" not in messages[0]["content"]
        # 插件上下文拿到的也是同一份新人格
        assert bot.context.persona.text == new_text

        preview = c.get("/api/persona/preview").json()
        assert new_text.strip() in preview["prompt"]

        # 恢复默认同样热加载
        reset = c.post("/api/persona/reset").json()
        assert reset["applied"] is True
        assert bot.persona.text == reset["persona"]["effective"]
        assert "旧人格" not in bot.persona.text


def test_persona_requires_login(locked_client):
    assert locked_client.get("/api/persona").status_code == 401
    assert locked_client.put("/api/persona", json={"text": "x"}).status_code == 401
    assert locked_client.post("/api/persona/reset").status_code == 401
    assert locked_client.get("/api/persona/preview").status_code == 401


# ----------------------------------------------------------------------
# 静态页
# ----------------------------------------------------------------------


def test_index_serves_spa(client):
    response = client.get("/")
    assert response.status_code == 200
    assert "RubenBot" in response.text
    assert "/static/app.js" in response.text
    assert response.headers["cache-control"] == "no-cache"


def test_index_nav_has_bot_tab_instead_of_persona():
    """人设已并入「机器人」选项卡：顶层导航不再单列人设页。"""
    from pathlib import Path

    html = (Path(__file__).parent.parent / "rubenbot" / "web" / "static" / "index.html").read_text(encoding="utf-8")
    assert 'href="#/bot/persona"' in html
    assert 'data-page="bot"' in html
    assert 'data-page="persona"' not in html
    assert 'href="#/persona"' not in html
    # 记忆数据浏览页（画像 / 时间线）与机器人里的「记忆设置」是两回事，导航保留
    assert 'data-page="memory"' in html
    assert 'data-page="settings"' in html


def test_static_assets_served(client):
    for asset in ("/static/app.js", "/static/styles.css", "/static/fonts.css", "/static/favicon.svg"):
        response = client.get(asset)
        assert response.status_code == 200, asset
        assert response.headers["cache-control"] == "no-cache", asset


def test_unauthorized_api_call_does_not_leak_html(locked_client):
    response = locked_client.get("/api/overview")
    assert response.status_code == 401
    assert response.headers["content-type"].startswith("application/json")


def test_stylesheet_honors_hidden_attribute():
    """回归：.app/.login 的 display 不能盖过 hidden 属性，否则登录页和内容页会同页叠着。"""
    from pathlib import Path

    css = (Path(__file__).parent.parent / "rubenbot" / "web" / "static" / "styles.css").read_text(encoding="utf-8")
    assert "[hidden]" in css and "display: none !important" in css
