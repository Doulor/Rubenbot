"""核心回复角色：贵模型只给真正回复人的生成，后台调用不碰。"""
from pathlib import Path

from rubenbot.config import MODEL_ROLES, ROLE_FALLBACKS

ROOT = Path(__file__).resolve().parents[1]


def test_reply_role_falls_back_to_chat():
    assert "reply" in MODEL_ROLES
    assert ROLE_FALLBACKS["reply"] == ("chat",)


def test_core_generation_uses_reply_role():
    src = (ROOT / "rubenbot/core_generation.py").read_text(encoding="utf-8")
    # 核心生成（含工具轮次）走 reply；失败说明句 gen_outcome 保留便宜的 chat
    assert src.count('role="reply"') == 5
    assert 'role="chat", task=task' not in src


def test_webui_has_reply_label():
    app = (ROOT / "rubenbot/web/static/app.js").read_text(encoding="utf-8")
    assert 'reply: "核心回复"' in app
