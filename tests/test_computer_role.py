"""电脑操控角色：多轮工具循环单独成池，不吃核心回复按次额度。"""
from pathlib import Path

from rubenbot.config import LLMConfig, MODEL_ROLES, ROLE_FALLBACKS

ROOT = Path(__file__).resolve().parents[1]


def test_computer_role_falls_back_to_chat():
    assert "computer" in MODEL_ROLES
    assert ROLE_FALLBACKS["computer"] == ("chat",)


def test_computer_unconfigured_uses_chat_pool():
    cfg = LLMConfig(models={"chat": ["cheap-a", "cheap-b"], "reply": ["pricey"]})
    assert [t.model for t in cfg.targets_for("computer")] == ["cheap-a", "cheap-b"]


def test_computer_configured_uses_own_pool():
    cfg = LLMConfig(models={
        "chat": ["cheap-a"], "reply": ["pricey"], "computer": ["tool-steady"],
    })
    assert [t.model for t in cfg.targets_for("computer")] == ["tool-steady"]
    # 普通回复不受影响，仍走自己的池
    assert [t.model for t in cfg.targets_for("reply")] == ["pricey"]


def test_generation_paths_split_roles():
    src = (ROOT / "rubenbot/core_generation.py").read_text(encoding="utf-8")
    # 电脑任务工具轮走 computer，普通聊天工具轮仍 reply
    assert 'role="computer" if operation else "reply"' in src
    # 交付说明句归 computer（没配跟随 chat，与旧行为一致）
    assert '"role": "computer", "task": "gen_outcome"' in src
    # 纯聊天生成仍走 reply
    assert src.count('role="reply"') == 4


def test_webui_has_computer_label_and_tip():
    app = (ROOT / "rubenbot/web/static/app.js").read_text(encoding="utf-8")
    assert 'computer: "电脑操控"' in app
    assert "不吃「核心回复」的按次额度" in app
