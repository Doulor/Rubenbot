"""WebUI 后端：FastAPI 应用（REST + JSON，前缀 ``/api``）。

可选依赖：模块顶层不导入 FastAPI，只有 :func:`create_app` 真正被调用时
才导入，这样没装 ``rubenbot[webui]`` 时核心功能完全不受影响。

路由一览（全部 JSON）：

- ``GET  /api/health``          健康检查（无需登录）
- ``POST /api/login``           口令登录，下发 HttpOnly 会话 Cookie
- ``POST /api/logout``          退出
- ``GET  /api/me``              当前会话
- ``GET  /api/overview``        概览：运行状态、计数、最近决策
- ``GET/POST /api/adapters/snowluma/*``  SnowLuma 本体托管（Docker 安装/启停/日志）
- ``GET  /api/memories``        记忆搜索/浏览（person_id、q、limit、offset）
- ``POST /api/memories``        手动新增
- ``PUT  /api/memories/{id}``   编辑
- ``DELETE /api/memories/{id}`` 删除（写 memory_log）
- ``GET  /api/memory-log``      变更日志
- ``POST /api/memory-log/{id}/restore`` 撤销
- ``GET  /api/people``          人物列表（带记忆条数）
- ``GET  /api/people/{id}``     人物档案 + 记忆
- ``GET  /api/chats``           会话列表
- ``GET  /api/chats/{id}/profile`` 群定位：手写备注 + 自归纳总结并排（附生效来源）
- ``PUT  /api/chats/{id}/profile`` 保存手写群备注（立即生效）；``DELETE`` 清掉两份定位
- ``GET  /api/decisions``       决策日志（可按 chat_id 过滤）
- ``GET  /api/emotion``         当前心情 + 好感 Top5/Bottom3 + 最近变化流水（只读）
- ``GET  /api/stickers``        表情库列表；``GET /api/stickers/{id}/image`` 取图片；``DELETE`` 删除
- ``GET  /api/plugins``         插件列表（含目录里发现但未启用的）
- ``GET  /api/plugins/{id}/detail`` 插件详情：介绍 / README、版本、作者、权限、触发方式、配置说明与启用状态
- ``GET  /api/plugins/{id}/config`` 读取已安装插件配置
- ``PUT  /api/plugins/{id}/config`` 保存插件配置；插件声明 ``on_config_change`` 时热生效，否则提示需重启
- ``POST /api/plugins/{name}``  启用/禁用：热生效并写回 plugins.enabled
- ``POST /api/plugins/{name}/reload`` 热重载单个插件（保留授权与配置，失败回滚）
- ``GET  /api/market``          插件市场：数据来源 + 本地/索引合并后的卡片列表
- ``POST /api/market/plugins/{id}/install``   从索引安装（默认不启用）
- ``POST /api/market/plugins/{id}/update``    更新代码与 manifest（保留配置与启用状态）
- ``POST /api/market/plugins/{id}/uninstall`` 卸载（启用中先停用再删目录）
- ``GET  /api/logs``            运行日志尾部
- ``GET  /api/config``          查看 config.yaml
- ``PUT  /api/config``          编辑并校验后保存，返回需重启提示
- ``GET  /api/models/pool``     模型池视图：每角色模型列表、实际策略与来源
- ``PUT  /api/models/pool``     保存模型池（整表替换，热生效，严格校验）
- ``POST /api/models/discover`` 按已保存的提供商获取上游模型目录
- ``POST /api/models/probe``    通过预算闸实际探测一个已保存的模型
- ``GET  /api/persona``         查看人格文件内容与当前实际生效的人格
- ``PUT  /api/persona``         保存人格并热加载到运行中的 bot
- ``POST /api/persona/reset``   恢复默认人格（同样热加载）
- ``GET  /api/persona/preview`` 拼装后的系统提示词示例
"""

from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
import json
import logging
import os
import sqlite3
import time
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from fastapi import FastAPI, Request, WebSocket
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from ..adapters.base import MessageEvent
from ..config import Config, MODEL_ROLES, ModelTarget, is_loopback_host
from ..llm import LLMClient, LLMError, make_usage_recorder, request_result_code
from ..core import format_scene
from ..identity import IdentityService, avatar_url
from ..emotion import EmotionEngine
from ..group_profile import MANUAL_NOTE_MAX_CHARS, resolve_profile_text
from ..persona import (
    DEFAULT_PERSONA,
    PERSONA_FILES,
    Persona,
    load_persona,
    load_persona_parts,
    load_reply_examples,
    normalize_examples,
    personafile_path,
)
from ..plugins.loader import PluginReloadError
from ..plugins.manifest import PERMISSION_INFO, ManifestError
from ..stickers import KIND_PHOTO, KIND_STICKER
from .about import check_update, project_info, runtime_info
from .auth import COOKIE_NAME, BindSecurityError, check_bind_security, mask_secret
from .config_schema import (
    ConfigValidationError,
    LEGACY_LLM_ROUTE_KEYS,
    config_layout,
    merge_config,
    mcp_form,
    model_catalog_form,
    structured_config,
    validate_structured,
)
from .logbuffer import records as log_records
from .market import MarketError, MarketService
from .plugin_detail import PluginDetailError, plugin_detail
from .state import (
    WebState,
    describe_restart_fields,
    restart_fields,
    save_config_text,
    save_persona_text,
    write_plugin_enabled,
)

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"

# 模型池管理接口里的角色显示名（与设置页的模型池编辑器保持一致）
MODEL_ROLE_LABELS = {
    "chat": "对话",
    "fast": "快速档（小任务）",
    "reply_gate": "回复门（生成前分类）",
    "summary": "滚动摘要",
    "vision": "看图",
    "gate": "分寸审查",
    "distill": "画像提炼",
    "extract": "记忆抽取",
    "consolidate": "记忆归纳",
}

MEMORY_SOURCES = {"extracted", "user", "system"}
MEMORY_CATEGORIES = {
    "identity",
    "preference",
    "habit",
    "relationship",
    "experience",
    "promise",
    "fact",
}


MODEL_LIST_TTL = 600


@dataclass
class _ModelObservations:
    """同一提供商身份下的最近观测；超期只影响缓存命中，不抹去观测时间。"""

    discovery: dict | None = None
    probes: dict[str, dict] = field(default_factory=dict)
    expires: float = 0.0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


def _checked_at() -> str:
    return datetime.now(UTC).isoformat()


class ApiError(Exception):
    """业务校验失败；由异常处理器统一转成 JSON 错误。"""

    def __init__(self, status: int, message: str, *, fields: list | None = None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.fields = fields or []


def _require_text(value: Any, field: str, *, max_len: int = 500) -> str:
    text = str(value or "").strip()
    if not text:
        raise ApiError(422, f"{field} 不能为空")
    if len(text) > max_len:
        raise ApiError(422, f"{field} 太长（最多 {max_len} 字）")
    return text


def _memory_payload(mem) -> dict[str, Any]:
    return {
        "id": mem.id,
        "person_id": mem.person_id,
        "scope_type": mem.scope_type,
        "scope_id": mem.scope_id,
        "content": mem.content,
        "category": mem.category,
        "source": mem.source,
        "source_ref": mem.source_ref,
        "created_at": mem.created_at,
        "updated_at": mem.updated_at,
    }


def _person_payload(person, count: int = 0, *, identities: IdentityService | None = None) -> dict[str, Any]:
    item = {
        "person_id": person.person_id,
        "platform": person.platform,
        "platform_uid": person.platform_uid,
        "display_name": person.display_name,
        "first_seen": person.first_seen,
        "last_seen": person.last_seen,
        "memory_count": count,
    }
    if identities is not None:
        item["identity"] = identities.person(person)
    return item


def _log_payload(entry) -> dict[str, Any]:
    return {
        "id": entry.id,
        "action": entry.action,
        "person_id": entry.person_id,
        "before": entry.before,
        "after": entry.after,
        "reason": entry.reason,
        "created_at": entry.created_at,
        "reverted": entry.reverted,
    }


def _profile_platform(state, chat_id: str, platform: str = "", *, required: bool = False) -> str:
    """群定位按 (platform, chat_id) 区分；没给平台时按本群唯一平台推断。

    推断不出唯一平台时用空串，不跨平台猜测（宁可新建一份空记录）；
    写操作要求能确定平台，否则拒绝，避免把备注存到一个取不回来的键上。
    """
    platform = str(platform or "").strip()
    if platform:
        return platform
    platforms = state.store.group_platforms(chat_id)
    if len(platforms) == 1:
        return platforms[0]
    if required:
        raise ApiError(422, "无法确定这个群的平台，请在查询参数里指定 platform")
    return ""


def _group_profile_payload(state, platform: str, chat_id: str) -> dict[str, Any]:
    """群定位的两份正文 + 生效来源，供 WebUI 并排展示。"""
    config = state.config.memory.group_profile
    profile = state.store.get_group_profile(platform, chat_id)
    manual = (profile.manual_note if profile else "") or ""
    auto = (profile.auto_summary if profile else "") or ""
    # 注入时按 max_chars 截断；这里回显原文，另给生效正文的截断结果
    source, effective = resolve_profile_text(profile, max_chars=config.max_chars)
    return {
        "platform": platform,
        "chat_id": str(chat_id),
        "manual_note": manual,
        "manual_updated_at": profile.manual_updated_at if profile else 0.0,
        "auto_summary": auto,
        "auto_updated_at": profile.updated_at if profile else 0.0,
        "manual_max_chars": MANUAL_NOTE_MAX_CHARS,
        "auto_max_chars": config.max_chars,
        "source": source,
        "effective_text": effective,
        "auto_enabled": config.enabled,
        "update_interval_hours": config.update_interval_hours,
        "min_messages": config.min_messages,
    }


def _write_plugin_enabled(state) -> None:
    """把当前启用的插件列表写回 config.yaml 的 ``plugins.enabled``。

    只动这一个键，保留其余内容与顺序；写盘沿用设置页的原子替换 + 备份。
    真正的写入逻辑在 :func:`rubenbot.web.state.write_plugin_enabled`，市场页
    的启停/卸载复用同一条路径。
    """
    write_plugin_enabled(state)


def _save_plugin_without_manager(state: WebState, name: str, enabled: bool) -> dict[str, Any]:
    """独立 WebUI 模式：保存授权和开关，但不运行插件。"""
    manager = state.offline_plugin_manager()
    plugin = manager.find_plugin(name)
    if plugin is None:
        raise ApiError(404, f"插件不存在：{name}")
    name = plugin.name
    if enabled and not plugin.enabled:
        try:
            manager.trust_for_enable(plugin)
        except ManifestError as exc:
            raise ApiError(409, f"插件 {name} 的 manifest 不合规：{exc}") from exc
        except OSError as exc:
            raise ApiError(500, str(exc)) from exc
    names = [item for item in state.config.plugins.enabled if item != name]
    if enabled:
        names.append(name)
    state.config.plugins.enabled = names
    try:
        _write_plugin_enabled(state)
    except Exception as exc:  # noqa: BLE001
        logger.warning("插件开关写回 config.yaml 失败：%s", exc)
        raise ApiError(500, f"写回配置失败：{exc}") from exc
    return {
        "ok": True,
        "items": state.plugin_list(),
        "restart_required": True,
        "persisted": True,
        "message": (
            f"插件 {name} 的开关已写入配置；当前 WebUI 没有运行中的 bot，"
            "重启 RubenBot 后生效。"
        ),
    }


def _mask_config(data: Any) -> Any:
    """递归打码 api_key / access_token / password 之类的字段。"""
    if isinstance(data, dict):
        masked = {}
        for key, value in data.items():
            lowered = str(key).lower()
            if isinstance(value, (dict, list)):
                masked[key] = _mask_config(value)
            elif any(hint in lowered for hint in ("api_key", "token", "password", "secret")):
                masked[key] = mask_secret(value)
            else:
                masked[key] = value
        return masked
    if isinstance(data, list):
        return [_mask_config(item) for item in data]
    return data


def _persona_file_info(state: WebState) -> tuple[Path, bool, str, float | None]:
    """返回（路径、是否存在、文件内容、修改时间）。"""
    path = Path(state.config.persona_path)
    exists = path.exists()
    text = path.read_text(encoding="utf-8") if exists else ""
    mtime = path.stat().st_mtime if exists else None
    return path, exists, text, mtime


def _persona_dir(state: WebState) -> Path:
    """五文件人设目录（配置优先，默认与 SOUL 同级）。"""
    return Path(state.config.persona_directory)


def _persona_files_payload(state: WebState) -> dict[str, Any]:
    """五文件人设的逐文件视图：内容、是否存在、修改时间、字数。"""
    directory = _persona_dir(state)
    files: dict[str, Any] = {}
    for name in PERSONA_FILES:
        path = personafile_path(directory, name)
        entry: dict[str, Any] = {
            "name": name,
            "path": str(path),
            "exists": path.is_file(),
            "text": "",
            "chars": 0,
            "mtime": None,
        }
        if path.is_file():
            try:
                text = path.read_text(encoding="utf-8")
            except OSError:
                text = ""
            entry.update(
                text=text,
                chars=len(text),
                mtime=path.stat().st_mtime,
            )
        files[name] = entry
    return {
        "dir": str(directory),
        "exists": (directory / "persona.md").is_file(),
        "files": files,
    }


def _effective_persona(state: WebState, file_text: str, exists: bool):
    """当前实际生效的人格：运行中的 bot 持有对象优先，否则按文件内容构造。

    GET 是只读操作：文件不存在时直接按默认人格展示，不顺手创建文件。
    五文件目录存在时按多文件形态构造（``persona.md`` 当人格正文），
    与启动时 :func:`load_persona` 的判定保持一致。
    """
    persona = state.bot_persona()
    if persona is not None:
        return persona, "bot"
    parts = load_persona_parts(_persona_dir(state))
    if parts:
        text = parts.get("persona", "") or DEFAULT_PERSONA
        persona = Persona(
            name=_extract_name_safe(text),
            text=text,
            parts=parts,
            directory=str(_persona_dir(state)),
            **state.config.persona_example_options(),
        )
        return persona, "file"
    text = file_text if exists else DEFAULT_PERSONA
    persona = Persona(name=_extract_name_safe(text), text=text, **state.config.persona_example_options())
    return persona, "file" if exists else "default"


def _persona_payload(state: WebState) -> dict[str, Any]:
    path, exists, file_text, mtime = _persona_file_info(state)
    persona, source = _effective_persona(state, file_text, exists)
    effective_text = persona.text
    files_view = _persona_files_payload(state)
    if persona.multi_file:
        # 五文件形态：编辑区默认展示 persona.md，exists / mtime 也指这一份
        persona_path = personafile_path(_persona_dir(state), "persona")
        exists = persona_path.is_file()
        file_text = persona.parts.get("persona", "")
        mtime = persona_path.stat().st_mtime if exists else None
    # 文件还不存在时，编辑区预填默认人格（与启动时 load_persona 会写入的一致），
    # 免得用户面对一片空白不知道从哪改；exists 字段告诉前端这一点。
    editor_text = file_text if exists else effective_text
    return {
        "ok": True,
        "path": str(persona_path if persona.multi_file else path),
        "exists": exists,
        "text": editor_text,
        "chars": len(editor_text),
        "mtime": mtime,
        "name": persona.name,
        "effective": effective_text,
        "effective_chars": len(effective_text),
        "effective_name": persona.name,
        "effective_source": source,
        "hot_reload": state.bot_persona() is not None,
        "in_sync": editor_text == effective_text,
        # 五文件人设：目录里的 persona.md 存在时按多文件形态生效
        "multi_file": persona.multi_file,
        "dir": files_view["dir"],
        "files": files_view["files"],
    }


def _extract_name_safe(text: str) -> str:
    """预览用：不落地文件，直接猜名字。"""
    from ..persona import _extract_name

    return _extract_name(text) if text.strip() else "Ruben"


def _preview_with_prompt(prompt: str) -> str:
    """把一段人格提示拼进示例上下文（与 core.build_context 同构：场景行 + 空记忆占位）。"""
    event = MessageEvent(
        platform="webui",
        chat_type="group",
        chat_id="preview",
        sender_id="preview",
        sender_name="阿花",
        text="",
    )
    sections = [prompt, "（这里会放检索到的记忆；示例里为空）", format_scene(event, "阿花")]
    return "\n\n".join(sections)


def _apply_persona(state: WebState, text: str, *, name: str = "persona") -> dict[str, Any]:
    """写人格文件并热加载；返回给前端的落盘/生效信息。

    ``name`` 是五文件人设里的文件名：目录已有 persona.md（多文件形态）时
    按 ``name.md`` 保存；否则保持旧行为写 ``persona_path``（SOUL.md），
    这样旧部署不带 ``file`` 参数的调用完全不变。
    """
    directory = _persona_dir(state)
    multi = (directory / "persona.md").is_file()
    target = personafile_path(directory, name) if multi else Path(state.config.persona_path)
    backup = save_persona_text(target, text)
    persona = load_persona(
        state.config.persona_path,
        persona_dir=state.config.persona_directory,
        **state.config.persona_example_options(),
    )
    applied = state.apply_persona(persona)
    return {
        "backup": str(backup) if backup else None,
        "applied": applied,
        "restart_required": not applied,
        "file": name,
        "saved_path": str(target),
        "message": (
            "已生效，无需重启。后续消息会直接使用新人设。"
            if applied
            else "人格文件已保存。当前没有运行中的 bot，下次启动生效。"
        ),
    }


# ----------------------------------------------------------------------
# 说话例子（reply_examples.json）：分段对话管理
# ----------------------------------------------------------------------
# 一例是一段多轮对话，每轮 {"speaker": "A", "text": "..."}；说话人按
# 首次出现顺序归一成 A/B/C。bot 每次拼系统提示词时都现读文件，所以改完
# 下一条回复就生效，无需重启、不用热加载人格。
_EXAMPLE_MAX_LEN = 2000
_EXAMPLE_MAX_TURNS = 100
_EXAMPLES_READ_LIMIT = 10000


def _examples_path(state: WebState) -> Path:
    return Path(state.config.persona_examples_path)


def _normalize_turn_text(value: Any) -> str:
    """与 load_reply_examples 的归一化一致：压空白。"""
    return " ".join(str(value or "").split())


def _read_examples(state: WebState) -> list[list[dict[str, str]]]:
    """读出全部例子（对话列表）；文件缺失/损坏返回空列表。"""
    return load_reply_examples(_examples_path(state), limit=_EXAMPLES_READ_LIMIT)


def _save_examples(state: WebState, examples: list[list[dict[str, str]]]) -> None:
    """原子写回例子文件：先写临时文件再 rename，避免半截 JSON。"""
    path = _examples_path(state)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}")
    tmp.write_text(
        json.dumps(normalize_examples(examples), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp, path)


def _require_example_turn(value: Any) -> dict[str, str]:
    """校验一轮话语：说话人可空（旧单条兼容），内容必填。"""
    if isinstance(value, str):
        text = _normalize_turn_text(value)
        speaker = ""
    elif isinstance(value, dict):
        text = _normalize_turn_text(value.get("text"))
        speaker = _normalize_turn_text(value.get("speaker"))
    else:
        raise ApiError(422, "话语格式不对")
    if not text:
        raise ApiError(422, "话语内容不能为空")
    if len(text) > _EXAMPLE_MAX_LEN:
        raise ApiError(422, f"话语太长（最多 {_EXAMPLE_MAX_LEN} 字）")
    return {"speaker": speaker, "text": text}


def _require_example_turns(value: Any) -> list[dict[str, str]]:
    """校验一段对话：turns 列表，或旧的单条 text。"""
    if isinstance(value, str):
        return [_require_example_turn(value)]
    if isinstance(value, dict) and "text" in value and "turns" not in value:
        return [_require_example_turn(value)]
    if not isinstance(value, list) or not value:
        raise ApiError(422, "对话至少要有一轮话语")
    if len(value) > _EXAMPLE_MAX_TURNS:
        raise ApiError(422, f"一段对话最多 {_EXAMPLE_MAX_TURNS} 轮")
    return [_require_example_turn(t) for t in value]


def _conversation_key(turns: list[dict[str, str]]) -> tuple[tuple[str, str], ...]:
    return tuple((t["speaker"], t["text"]) for t in turns)


def _require_example_body(body: dict[str, Any]) -> list[dict[str, str]]:
    """POST/PUT 一例的请求体：{"turns": [...]} 或旧的 {"text": ...}。"""
    if "turns" in body:
        return _require_example_turns(body.get("turns"))
    if "text" in body:
        return _require_example_turns(body.get("text"))
    raise ApiError(422, "请提供 turns 或 text")


def _check_example_index(examples: list[list[dict[str, str]]], index: int) -> None:
    if index < 0 or index >= len(examples):
        raise ApiError(404, f"没有第 {index + 1} 条例子")


def _check_turn_index(turns: list[dict[str, str]], index: int) -> None:
    if index < 0 or index >= len(turns):
        raise ApiError(404, f"没有第 {index + 1} 轮话语")


def _examples_payload(state: WebState) -> dict[str, Any]:
    """例子列表 + 生效配置；每次改动后返回，供前端直接刷新。"""
    examples = _read_examples(state)
    count = state.config.persona_examples_count
    enabled = state.config.persona_examples_enabled
    return {
        "ok": True,
        "path": str(_examples_path(state)),
        "enabled": enabled,
        "count": count,
        "position": state.config.persona_examples_position,
        "total": len(examples),
        "active": min(count, len(examples)) if enabled else 0,
        "examples": examples,
    }


def create_app(state: WebState):
    """构造 FastAPI 应用。

    测试里用 :class:`WebState` 直接注入 bot/存储；生产里由
    :func:`rubenbot.__main__` 同进程拉起。
    """
    # 必须先校验再起服务：非本地绑定缺口令时直接拒绝
    check_bind_security(state.config.webui)

    if state.plugins is None:
        # 首次以独立 WebUI 升级也要在市场换包之前按旧声明完成迁移。
        manager = state.offline_plugin_manager()
        manager.migrate_enabled_permissions(manager.plugins.values())

    app = FastAPI(
        title="RubenBot WebUI",
        version="0.2.0",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.web = state
    identities = IdentityService(state)

    def decision_payload(row):
        platform, chat_id = row["platform"], row["chat_id"]
        return {**row,
                "chat_identity": identities.chat(platform, chat_id, chat_type=row["chat_type"]),
                "sender_identity": identities.person_id(
                    f"{platform}:{row['sender_id']}", hint=row.get("sender_name", ""),
                    group_id=chat_id if row["chat_type"] == "group" else "",
                ) if row.get("sender_id") else None}

    def memory_payload(mem):
        person = identities.person_id(mem.person_id)
        return {**_memory_payload(mem), "person_identity": person,
                "chat_identity": identities.chat(person["platform"] if person else "", mem.scope_id)
                if mem.scope_type == "group" else None}

    # ------------------------------------------------------------------
    # 鉴权
    # ------------------------------------------------------------------

    def signer():
        return state.signer

    def current_session(request: Request):
        """返回 True（无需登录）、Session（已登录）或 None（未登录）。"""
        sign = signer()
        if sign is None or not sign.auth_required:
            return True
        token = request.cookies.get(COOKIE_NAME)
        return sign.parse(token)

    def require_session(request: Request) -> None:
        if not current_session(request):
            raise ApiError(401, "未登录或会话已过期")

    @app.exception_handler(ApiError)
    async def _api_error_handler(request: Request, exc: ApiError):
        payload = {"ok": False, "error": exc.message}
        if exc.fields:
            payload["fields"] = exc.fields
        return JSONResponse(payload, status_code=exc.status)

    @app.exception_handler(sqlite3.Error)
    async def _db_error_handler(request: Request, exc: sqlite3.Error):
        logger.warning("WebUI 数据库错误：%s", exc)
        return JSONResponse({"ok": False, "error": "数据库读写失败"}, status_code=500)

    @app.middleware("http")
    async def _guard(request: Request, call_next):
        """统一鉴权：``/api`` 下除登录/健康检查外都要会话；静态页放行。"""
        path = request.url.path
        if path.startswith("/api/") and path not in ("/api/health", "/api/login", "/api/me"):
            if not current_session(request):
                return JSONResponse(
                    {"ok": False, "error": "未登录或会话已过期", "auth_required": True},
                    status_code=401,
                )
        response = await call_next(request)
        # index 与无构建链静态资源必须重新校验，避免部署后旧 JS 与新页面混搭。
        if path == "/" or path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-cache"
        return response

    @app.get("/api/health")
    async def health():
        return {
            "ok": True,
            "name": "RubenBot WebUI",
            "running": state.is_running(),
            "vision": getattr(getattr(state.bot, "sticker_behavior", None), "visual_counts", None),
            "auth_required": state.auth_required,
            "loopback_only": is_loopback_host(state.config.webui.host),
        }

    @app.get("/api/me")
    async def me(request: Request):
        session = current_session(request)
        if session is not None and session is not True:
            return {"ok": True, "authenticated": True, "user": session.user, "auth_required": True}
        if session is True:
            return {"ok": True, "authenticated": True, "user": "local", "auth_required": False}
        return {"ok": True, "authenticated": False, "user": None, "auth_required": True}

    @app.post("/api/login")
    async def login(request: Request):
        sign = signer()
        if sign is None or not sign.auth_required:
            return {"ok": True, "auth_required": False}
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001 - 空 body/非法 JSON 都按未提交处理
            body = {}
        password = str((body or {}).get("password") or "")
        if not sign.verify_password(password):
            # 简单节流：错误口令也睡一小会儿，降低暴力尝试速度
            await asyncio.sleep(0.25)
            raise ApiError(401, "口令不正确")
        token = sign.issue()
        response = JSONResponse({"ok": True, "auth_required": True})
        response.set_cookie(
            COOKIE_NAME,
            token,
            max_age=int(sign.ttl_seconds),
            httponly=True,
            samesite="strict",
            path="/",
        )
        return response

    @app.post("/api/logout")
    async def logout():
        response = JSONResponse({"ok": True})
        response.delete_cookie(COOKIE_NAME, path="/")
        return response

    # ------------------------------------------------------------------
    # 关于（本地信息与按需检查更新）
    # ------------------------------------------------------------------

    @app.get("/api/about")
    async def about(request: Request):
        require_session(request)
        project = await asyncio.to_thread(project_info)
        return {**project, "runtime": runtime_info(state)}

    @app.get("/api/about/update")
    async def about_update(request: Request):
        require_session(request)
        return await check_update()

    @app.post("/api/about/update/apply")
    async def about_update_apply(request: Request):
        require_session(request)
        from .updater import UpdateError, apply_update

        try:
            result = await asyncio.to_thread(apply_update)
        except UpdateError as exc:
            raise ApiError(409, str(exc)) from exc
        if result["status"] == "updated":
            logger.info("WebUI 一键更新完成，重启进程生效：%s", result["message"])
            state.request_restart(delay=1.0)
            result["restarting"] = True
        return result

    # ------------------------------------------------------------------
    # 概览
    # ------------------------------------------------------------------

    @app.get("/api/overview")
    async def overview(request: Request):
        require_session(request)
        counts = state.store.chat_counts()
        stats = state.store.decision_stats()
        since = time.time() - 86400
        return {
            "ok": True,
            "bot": {
                "name": state.bot_name,
                "running": state.is_running(),
                "uptime_seconds": state.uptime_seconds(),
                "started_at": state.started_at,
                "last_message_at": getattr(state.bot, "last_message_at", None),
                "persona_path": state.config.persona_path,
            },
            "counts": {
                "messages": counts["messages"],
                "replies": counts["replies"],
                "chats": counts["chats"],
                "memories": state.store.count_memories(),
                "memories_24h": state.store.count_memories(since=since),
                "people": state.store.count_people(),
                "decisions": stats["decisions"],
                "decision_replies": stats["decision_replies"],
                "hard_triggers": stats["hard_triggers"],
            },
            "adapters": state.adapters_status(),
            "recent_decisions": [decision_payload(row) for row in state.recent_decisions(limit=10)],
            "plugins": {
                "total": len(state.plugin_list()),
                "enabled": sum(1 for p in state.plugin_list() if p.get("enabled")),
            },
            "webui": {
                "host": state.config.webui.host,
                "port": state.config.webui.port,
                "auth_required": state.auth_required,
            },
        }

    # ------------------------------------------------------------------
    # SnowLuma 本体托管（Docker 一键安装 / 启停 / 日志）
    # ------------------------------------------------------------------

    def snowluma_manager():
        from ..snowluma_manager import SnowLumaManager

        manager = state.extras.get("snowluma_manager")
        if manager is None:
            manager = SnowLumaManager()
            state.extras["snowluma_manager"] = manager
        return manager

    @app.get("/api/adapters/snowluma/status")
    async def snowluma_status(request: Request):
        require_session(request)
        return {"ok": True, **await asyncio.to_thread(snowluma_manager().status)}

    @app.post("/api/adapters/snowluma/{action}")
    async def snowluma_action(request: Request, action: str):
        require_session(request)
        manager = snowluma_manager()
        try:
            if action == "install":
                body = await request.json() if await request.body() else {}
                result = await asyncio.to_thread(
                    manager.install, accept_eula=bool((body or {}).get("accept_eula"))
                )
            elif action == "start":
                result = await asyncio.to_thread(manager.start)
            elif action == "stop":
                result = await asyncio.to_thread(manager.stop)
            elif action == "logs":
                result = await asyncio.to_thread(manager.logs)
            else:
                return JSONResponse({"ok": False, "error": "未知动作"}, status_code=404)
        except (ValueError, RuntimeError) as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        return {"ok": True, **result}

    # ------------------------------------------------------------------
    # 记忆
    # ------------------------------------------------------------------

    @app.get("/api/usage")
    async def usage(request: Request, days: int = 7):
        """近 N 天 LLM 用量聚合（默认 7 天）；前端页面本轮不做，只留接口。"""
        require_session(request)
        return {"ok": True, **state.usage_summary(days=max(1, min(days, 90)))}

    # ------------------------------------------------------------------
    # 事件通道与网关审计（只读）
    # ------------------------------------------------------------------

    @app.get("/api/events")
    async def platform_events(
        request: Request,
        kind: str | None = None,
        pending: bool | None = None,
        platform: str | None = None,
        limit: int = 50,
    ):
        """平台事件（notice / request）最近记录；``pending`` 只看未处理申请。"""
        require_session(request)
        limit = max(1, min(int(limit), 200))
        items = state.store.list_platform_events(
            kind=kind or None,
            pending=pending,
            platform=platform or None,
            limit=limit,
        )
        return {
            "ok": True,
            "items": items,
            "pending_requests": state.store.count_pending_platform_events(),
        }

    @app.get("/api/gateway/audit")
    async def gateway_audit(
        request: Request,
        action: str | None = None,
        sensitive: bool | None = None,
        limit: int = 50,
    ):
        """网关调用审计（只读）：成功与拒绝都列，sensitive 动作带标记。"""
        require_session(request)
        limit = max(1, min(int(limit), 200))
        items = state.store.list_gateway_audit(
            action=action or None,
            sensitive=sensitive,
            limit=limit,
        )
        for item in items:
            if not item["chat_id"]:
                item["chat_identity"] = None
            elif item["chat_type"] in ("private", "group"):
                item["chat_identity"] = identities.chat(item["platform"], item["chat_id"], chat_type=item["chat_type"])
            else:
                # 旧记录没有会话类型，同号可能是群也可能是人。保留原 ID，不猜头像。
                item["chat_identity"] = {"kind": "chat", "name": "未知会话", "avatar_url": "",
                                         "id": item["chat_id"], "platform": item["platform"]}
        return {"ok": True, "items": items}

    @app.post("/api/identities/refresh")
    async def refresh_identities(request: Request):
        require_session(request)
        body = await _json_body(request)
        result = await identities.refresh(
            platform=str(body.get("platform") or ""),
            chat_id=str(body.get("chat_id") or ""),
            person_id=str(body.get("person_id") or ""), force=True,
        )
        return result

    @app.get("/api/identities")
    async def list_identities(request: Request, platform: str | None = None, kind: str | None = None):
        require_session(request)
        return {"ok": True, "items": state.store.list_identities(platform=platform or None, kind=kind or None)}

    @app.get("/api/memories")
    async def list_memories(
        request: Request,
        person_id: str | None = None,
        q: str | None = None,
        scope_type: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ):
        require_session(request)
        limit = max(1, min(int(limit), 200))
        offset = max(0, int(offset))
        memories, total = state.store.search_memories(
            q or "",
            person_id=person_id or None,
            scope_type=scope_type or None,
            limit=limit,
            offset=offset,
        )
        return {
            "ok": True,
            "total": total,
            "items": [memory_payload(mem) for mem in memories],
        }

    @app.post("/api/memories")
    async def create_memory(request: Request):
        require_session(request)
        body = await _json_body(request)
        person_id = _require_text(body.get("person_id"), "person_id", max_len=120)
        content = _require_text(body.get("content"), "内容", max_len=500)
        category = str(body.get("category") or "fact").strip().lower()
        if category not in MEMORY_CATEGORIES:
            raise ApiError(422, f"未知类别：{category}")
        scope_type = str(body.get("scope_type") or "global").strip().lower()
        if scope_type not in ("global", "group"):
            raise ApiError(422, "scope_type 只能是 global 或 group")
        scope_id = str(body.get("scope_id") or "").strip()
        if scope_type == "group" and not scope_id:
            raise ApiError(422, "群记忆必须填写 scope_id（群号）")
        memory = state.store.add_memory(
            person_id,
            content,
            scope_type=scope_type,
            scope_id=scope_id if scope_type == "group" else "",
            category=category,
            source="user",
            source_ref="webui",
        )
        logger.info("WebUI 新增记忆 #%s：%s", memory.id, content[:40])
        return {"ok": True, "item": memory_payload(memory)}

    @app.put("/api/memories/{memory_id}")
    async def update_memory(memory_id: int, request: Request):
        require_session(request)
        mem = state.store.get_memory(memory_id)
        if mem is None:
            raise ApiError(404, "记忆不存在")
        body = await _json_body(request)
        content = _require_text(body.get("content", mem.content), "内容", max_len=500)
        category = str(body.get("category") or mem.category).strip().lower()
        if category not in MEMORY_CATEGORIES:
            raise ApiError(422, f"未知类别：{category}")
        updated = state.store.update_memory(memory_id, content=content, category=category)
        logger.info("WebUI 编辑记忆 #%s", memory_id)
        return {"ok": True, "item": memory_payload(updated)}

    @app.delete("/api/memories/{memory_id}")
    async def delete_memory(memory_id: int, request: Request):
        require_session(request)
        mem = state.store.get_memory(memory_id)
        if mem is None:
            raise ApiError(404, "记忆不存在")
        entry = state.store.apply_changes(
            action="drop",
            delete_ids=[memory_id],
            reason="WebUI 手动删除",
            person_id=mem.person_id,
        )
        logger.info("WebUI 删除记忆 #%s（日志 #%s）", memory_id, entry.id)
        return {"ok": True, "log_id": entry.id}

    @app.get("/api/memory-log")
    async def memory_log(request: Request, limit: int = 50, person_id: str | None = None):
        require_session(request)
        limit = max(1, min(int(limit), 200))
        logs = state.store.list_logs(limit=limit, person_id=person_id or None)
        items = []
        for entry in logs:
            item = _log_payload(entry)
            item["person_identity"] = identities.person_id(entry.person_id or "")
            items.append(item)
        return {"ok": True, "items": items}

    @app.post("/api/memory-log/{log_id}/restore")
    async def restore_log(log_id: int, request: Request):
        require_session(request)
        entry = state.store.get_log(log_id)
        if entry is None:
            raise ApiError(404, "日志不存在")
        if entry.reverted:
            raise ApiError(409, "这条日志已经撤销过了")
        if not state.store.restore(log_id):
            raise ApiError(409, "撤销失败（可能已撤销或记录有冲突）")
        logger.info("WebUI 撤销记忆变更 #%s", log_id)
        return {"ok": True}

    # ------------------------------------------------------------------
    # 提醒（只读列表：一期不做取消工具，这里只给用户看一眼）
    # ------------------------------------------------------------------

    @app.get("/api/reminders")
    async def list_reminders(request: Request, limit: int = 100):
        require_session(request)
        limit = max(1, min(int(limit), 500))
        jobs = state.store.list_scheduled_jobs(status="pending", kind="reminder", limit=limit)
        return {
            "ok": True,
            "items": [
                {
                    "id": job.id,
                    "kind": job.kind,
                    "platform": job.platform,
                    "chat_id": job.chat_id,
                    "chat_type": job.chat_type,
                    "chat_identity": identities.chat(job.platform, job.chat_id, chat_type=job.chat_type),
                    "fire_at": job.fire_at,
                    "text": str(job.payload.get("text") or ""),
                    "requester_name": str(job.payload.get("requester_name") or ""),
                    "created_by": job.created_by,
                    "requester_identity": identities.person_id(job.created_by, hint=str(job.payload.get("requester_name") or "")),
                    "created_at": job.created_at,
                }
                for job in jobs
            ],
        }

    # ------------------------------------------------------------------
    # 人物
    # ------------------------------------------------------------------

    @app.get("/api/people")
    async def list_people(request: Request, limit: int = 200, q: str | None = None):
        require_session(request)
        limit = max(1, min(int(limit), 500))
        keyword = (q or "").strip().lower()
        rows = state.store.list_people_with_counts(limit=limit)
        items = [_person_payload(person, count, identities=identities) for person, count in rows]
        if keyword:
            items = [
                item
                for item in items
                if keyword in item["identity"]["name"].lower()
                or keyword in item["display_name"].lower()
                or keyword in item["person_id"].lower()
                or keyword in item["platform_uid"].lower()
            ]
        return {"ok": True, "total": len(items), "items": items}

    @app.get("/api/people/{person_id:path}")
    async def get_person(person_id: str, request: Request):
        require_session(request)
        person = state.store.get_person(person_id)
        if person is None:
            raise ApiError(404, "人物不存在")
        memories = state.store.list_memories(person_id=person_id, limit=200)
        profile = state.store.get_profile(person_id)
        timeline = state.store.list_events(person_id=person_id, limit=200)
        profile_payload = asdict(profile) if profile is not None else None
        timeline_payload = []
        for event in timeline:
            row = event.to_dict()
            row["chat_identity"] = identities.chat_source(event.source_chat, audience=event.audience)
            timeline_payload.append(row)
        return {
            "ok": True,
            "person": _person_payload(person, len(memories), identities=identities),
            "profile": profile_payload,
            "timeline": timeline_payload,
            "memories": [memory_payload(mem) for mem in memories],
        }

    # ------------------------------------------------------------------
    # 群组与决策
    # ------------------------------------------------------------------

    @app.get("/api/chats")
    async def list_chats(request: Request, limit: int = 200):
        require_session(request)
        limit = max(1, min(int(limit), 500))
        chats = state.store.list_chats(limit=limit)
        # 列表一次读群名，不为名单里的每个群/人发一个 HTTP 请求。
        for platform in getattr(state.bot, "adapters", {}):
            await identities.refresh(platform=platform)
        seen = {(row["platform"], row["chat_id"]) for row in chats if row["chat_type"] == "group"}
        for row in state.store.list_identities(kind="group"):
            key = row["platform"], row["object_id"]
            if len(chats) >= limit:
                break
            if key not in seen:
                chats.append({"platform": key[0], "chat_id": key[1], "chat_type": "group",
                              "last_ts": None, "message_count": 0})
                seen.add(key)
        for chat in chats:
            platform, chat_id = chat["platform"], chat["chat_id"]
            chat["chat_identity"] = identities.chat(platform, chat_id, chat_type=chat["chat_type"])
            chat["recent_decisions"] = [decision_payload(row) for row in state.store.list_decision_logs(
                chat_id=chat_id, platform=platform, chat_type=chat["chat_type"], limit=3
            )]
        return {"ok": True, "items": chats}

    @app.get("/api/chats/{chat_id}/profile")
    async def get_chat_profile(chat_id: str, request: Request, platform: str = ""):
        """群定位：手写备注与自归纳总结并排返回，附最后更新时间。

        WebUI 群详情页用它做左右对照；两份都空时明确给出 ``source = ""``。
        """
        require_session(request)
        platform = _profile_platform(state, chat_id, platform)
        return {"ok": True, **_group_profile_payload(state, platform, chat_id)}

    @app.put("/api/chats/{chat_id}/profile")
    async def put_chat_profile(chat_id: str, request: Request, platform: str = ""):
        """保存手写群备注（空串或 ``clear`` 即清空）；保存后立即生效。"""
        require_session(request)
        body = await _json_body(request)
        platform = _profile_platform(
            state, chat_id, platform or str(body.get("platform") or ""), required=True
        )
        note = body.get("manual_note")
        if note is None:
            note = "" if body.get("clear") else None
        if note is None:
            raise ApiError(422, "缺少 manual_note 字段")
        if not isinstance(note, str):
            raise ApiError(422, "manual_note 必须是字符串")
        note = note.strip()
        if len(note) > MANUAL_NOTE_MAX_CHARS:
            raise ApiError(422, f"群备注最多 {MANUAL_NOTE_MAX_CHARS} 字")
        state.store.set_group_manual_note(platform, chat_id, note)
        logger.info(
            "WebUI 保存群 %s/%s 的群备注（%s 字）", platform, chat_id, len(note),
            extra={"platform": platform, "chat_type": "group", "chat_id": chat_id},
        )
        return {"ok": True, **_group_profile_payload(state, platform, chat_id), "restart_required": False}

    @app.delete("/api/chats/{chat_id}/profile")
    async def delete_chat_profile(chat_id: str, request: Request, platform: str = ""):
        """删群/退群时清掉两份定位（轻量做法，不保留孤儿数据）。"""
        require_session(request)
        platform = _profile_platform(state, chat_id, platform, required=True)
        deleted = state.store.delete_group_profile(platform, chat_id)
        return {"ok": True, "deleted": deleted}

    @app.get("/api/decisions")
    async def list_decisions(
        request: Request,
        chat_id: str | None = None,
        platform: str | None = None,
        chat_type: str | None = None,
        limit: int = 50,
    ):
        require_session(request)
        limit = max(1, min(int(limit), 200))
        rows = state.store.list_decision_logs(chat_id=chat_id or None, platform=platform, chat_type=chat_type, limit=limit)
        return {"ok": True, "items": [decision_payload(row) for row in rows]}

    @app.get("/api/stickers")
    async def list_stickers(request: Request, include_photos: str = "0"):
        """表情库列表：默认只返回真表情；``?include_photos=1`` 连普通图片一起返回。

        ``photo_count`` 是被隔离的普通图片条数，前端据此提示「另有 N 条
        普通图片已隔离」；每条带 ``kind``（sticker / photo）。
        """
        require_session(request)
        store = state.sticker_store()
        with_photos = str(include_photos).lower() in ("1", "true", "yes")
        items = []
        for sticker in store.find_by_tags(None, include_disabled=True):
            if not with_photos and sticker.kind != KIND_STICKER:
                continue
            items.append({
                "id": sticker.id,
                "kind": sticker.kind,
                "tags": list(sticker.tags),
                "description": sticker.description,
                "emotions": list(sticker.emotions),
                "uses": sticker.uses,
                "disabled": sticker.disabled,
                "image_url": f"/api/stickers/{sticker.id}/image" if store.path_of(sticker) else None,
                "created_at": sticker.created_at,
            })
        photo_count = len(store.find_by_tags(None, kind=KIND_PHOTO, include_disabled=True))
        return {"ok": True, "items": items, "photo_count": photo_count}

    @app.get("/api/stickers/{sticker_id}/image")
    async def sticker_image(sticker_id: str, request: Request):
        require_session(request)
        store = state.sticker_store()
        sticker = store.get(sticker_id)
        path = store.path_of(sticker)
        if sticker is None or path is None:
            raise ApiError(404, "表情图片不存在")
        return FileResponse(path)

    @app.patch("/api/stickers/{sticker_id}")
    async def patch_sticker(sticker_id: str, request: Request):
        """停用/启用一条表情：``{"disabled": true|false}``。

        停用后不再参与选图发送，条目保留，重新收藏同图也不会复活。
        """
        require_session(request)
        body = await _json_body(request)
        if not isinstance(body.get("disabled"), bool):
            raise ApiError(400, "disabled 必须是布尔值")
        if not state.sticker_store().set_disabled(sticker_id, body["disabled"]):
            raise ApiError(404, "表情不存在")
        return {"ok": True, "id": sticker_id, "disabled": body["disabled"]}

    @app.delete("/api/stickers/{sticker_id}")
    async def delete_sticker(sticker_id: str, request: Request):
        require_session(request)
        try:
            deleted = state.sticker_store().delete(sticker_id)
        except Exception as exc:  # noqa: BLE001
            raise ApiError(500, f"删除表情失败：{exc}") from exc
        if not deleted:
            raise ApiError(404, "表情不存在")
        return {"ok": True, "id": sticker_id}

    @app.get("/api/computer/audit")
    async def computer_audit(request: Request, limit: int = 30):
        """只读审计：即使工具已关闭，仍可查历史操作；不返回原始参数或输出。"""
        require_session(request)
        rows = state.store.recent_computer_actions(limit=max(1, min(limit, 200)))
        fields = ("who", "context", "tool", "success", "duration_ms", "created_at")
        items = [
            {**{key: row[key] for key in fields}, "args_summary": {
                key: row["args_summary"][key] for key in ("arg_count", "input_bytes")
            }} for row in rows
        ]
        if request.query_params.get("identities", "").lower() in ("1", "true", "yes"):
            for item in items:
                who = str(item.get("who", ""))
                item["person_identity"] = identities.person_id(who)
        return {"ok": True, "items": items}

    @app.get("/api/mcp/status")
    async def mcp_status(request: Request):
        """读取当前连接快照；独立 WebUI 不建立连接，也不假装知道运行状态。"""
        require_session(request)
        manager = getattr(state.bot, "mcp", None)
        if manager is None:
            servers = [
                {"name": item.name, "transport": item.transport,
                 "state": "unavailable" if item.enabled else "disabled", "tool_count": 0, "last_error": ""}
                for item in state.config.mcp.servers
            ]
        else:
            fields = ("name", "transport", "state", "tool_count", "last_error")
            servers = [{key: row[key] for key in fields} for row in manager.status()]
        return {"ok": True, "servers": servers}

    @app.get("/api/emotion")
    async def get_emotion(request: Request, limit: int = 12):
        """情绪与好感度状态卡（只读）：心情 + 好感 Top5/Bottom3 + 最近变化。

        运行中的 bot 用同一个引擎（时间口径与注入一致）；没有 bot 的独立
        WebUI 模式现场建一个，只读不改库。
        """
        require_session(request)
        limit = max(1, min(int(limit), 100))
        # 有运行中的 bot 就用它的引擎（窗口与注入同一份状态）；独立 WebUI
        # 模式没有 bot，现场建一个只读引擎。
        engine = getattr(state.bot, "emotion", None) or EmotionEngine(
            state.store, state.config.emotion
        )
        try:
            payload = engine.status(recent_limit=limit)
        except sqlite3.Error as exc:
            raise ApiError(500, f"读取情绪状态失败：{exc}") from exc
        for item in payload.get("affinity", {}).get("top", []) + payload.get("affinity", {}).get("bottom", []):
            item["person_identity"] = identities.person_id(item.get("person_id", ""), hint=item.get("display_name", ""))
        for item in payload.get("recent_changes", []):
            item["person_identity"] = identities.person_id(item.get("person_id", ""), hint=item.get("display_name", ""))
        return {"ok": True, **payload}

    # ------------------------------------------------------------------
    # 插件
    # ------------------------------------------------------------------

    @app.get("/api/plugins")
    async def list_plugins(request: Request):
        require_session(request)
        hot = state.plugins is not None
        return {
            "ok": True,
            "items": state.plugin_list(),
            "permissions": [
                {"id": name, **meta} for name, meta in PERMISSION_INFO.items()
            ],
            "hot_reload": hot,
            "restart_required": not hot,
            "message": (
                "插件默认关闭。启用即授予当前声明的权限，立即生效。"
                if hot
                else "插件默认全部关闭；当前 WebUI 没有运行中的 bot，授权记录与启用列表分别保存，重启后生效。"
            ),
        }

    @app.post("/api/plugins/{name}")
    async def toggle_plugin(name: str, request: Request):
        """启用/停用插件：热生效，并写回 config.yaml 的 plugins.enabled。

        独立 WebUI 模式（没有插件管理器）没有运行中的 bot，只保存授权和开关，
        响应里会如实标注需要重启。
        """
        require_session(request)
        body = await _json_body(request)
        enabled = body.get("enabled")
        if not isinstance(enabled, bool):
            raise ApiError(422, "enabled 必须是布尔值")
        if state.plugins is None:
            return _save_plugin_without_manager(state, name, enabled)
        target = state.plugins.find_plugin(name)
        canonical = target.name if target is not None else name
        try:
            applied = state.set_plugin_enabled(canonical, enabled)
        except OSError as exc:
            raise ApiError(500, str(exc)) from exc
        if not applied:
            # manifest 不合规（含核心版本过低）时把原因带回去，别只说「不存在」
            plugin = state.plugins.plugins.get(canonical)
            if plugin is not None and not plugin.valid:
                raise ApiError(
                    409, f"插件 {canonical} 的 manifest 不合规，不能启用：{plugin.invalid_reason}"
                )
            raise ApiError(404, f"插件不存在或启用失败：{name}")
        try:
            _write_plugin_enabled(state)
        except Exception as exc:  # noqa: BLE001 - 已热生效，写盘失败只说清楚
            logger.warning("插件开关写回 config.yaml 失败：%s", exc)
            return {
                "ok": True,
                "items": state.plugin_list(),
                "restart_required": False,
                "persisted": False,
                "message": f"插件已{'启用' if enabled else '停用'}，但写回配置失败：{exc}",
            }
        logger.info("WebUI %s 插件 %s（已写回 config.yaml）", "启用" if enabled else "禁用", canonical)
        return {
            "ok": True,
            "items": state.plugin_list(),
            "restart_required": False,
            "persisted": True,
            "message": f"插件已{'启用' if enabled else '停用'}，立即生效并已写回配置。",
        }

    # ------------------------------------------------------------------
    # 插件市场
    # ------------------------------------------------------------------

    # 一个进程一个市场服务；索引拉取按请求进行（页面刷新即重新拉），
    # 安装类操作在服务内部串行。
    # 这些路由用同步函数（不是 async def）：索引拉取最多会阻塞 5 秒、
    # 下载与解压更久，交给 FastAPI 的线程池跑，别把整个 WebUI 的事件循环卡住。
    market = MarketService(state)

    @app.get("/api/plugins/{plugin_id}/detail")
    def plugin_detail_view(plugin_id: str, request: Request):
        """插件详情：介绍、版本、作者、权限清单、触发方式、配置说明与启用状态。

        只读；已装插件额外附上当前配置值（密钥字段不回显）与授权状态。
        市场索引故障不影响本地已装插件的详情。
        """
        require_session(request)
        try:
            payload = plugin_detail(state, market, plugin_id)
        except PluginDetailError as exc:
            raise ApiError(exc.status, exc.message) from exc
        return {"ok": True, "plugin": payload}

    @app.get("/api/plugins/{plugin_id}/config")
    def plugin_config(plugin_id: str, request: Request):
        require_session(request)
        try:
            payload = market.get_plugin_config(plugin_id)
        except MarketError as exc:
            raise ApiError(exc.status, exc.message) from exc
        return {"ok": True, **payload}

    @app.put("/api/plugins/{plugin_id}/config")
    async def put_plugin_config(plugin_id: str, request: Request):
        """保存插件配置：写盘后交给插件 ``on_config_change`` 决定能否热生效。

        能热生效的插件立即用新配置工作；没声明钩子的插件如实返回
        ``restart_required: true``，前端不得显示「已生效」。
        """
        require_session(request)
        body = await _json_body(request)
        try:
            payload = market.save_plugin_config(plugin_id, body.get("values"))
        except MarketError as exc:
            raise ApiError(exc.status, exc.message, fields=exc.fields or None) from exc
        hot = bool(payload.pop("hot", False))
        message = payload.pop("message", "") or (
            "插件配置已保存并热生效，无需重启。" if hot else "插件配置已保存，重启 bot 后生效。"
        )
        logger.info("WebUI 保存插件配置 %s（%s）", plugin_id, "已热生效" if hot else "需重启")
        return {"ok": True, **payload, "restart_required": not hot, "hot": hot, "message": message}

    @app.post("/api/plugins/{name}/reload")
    async def reload_plugin(name: str, request: Request):
        """热重载单个插件：on_unload → 校验 manifest → register → on_load。

        授权记录与插件配置都保留；失败时回滚到重载前的实例并在响应里说明
        原因，插件不会从列表里消失。
        """
        require_session(request)
        manager = state.plugins
        if manager is None:
            raise ApiError(409, "当前 WebUI 没有运行中的 bot，无法热重载插件")
        try:
            manager.reload_plugin(name)
        except KeyError:
            raise ApiError(404, f"插件不存在：{name}") from None
        except PluginReloadError as exc:
            raise ApiError(409, str(exc)) from exc
        except Exception as exc:  # noqa: BLE001 - 插件代码失败也要给前端一个明确结果
            raise ApiError(500, f"插件 {name} 重载失败：{exc}") from exc
        # 允许按 manifest id 重载：响应里的条目也要按 id 匹配，别把结果丢了
        plugin = manager.find_plugin(name)
        target = plugin.name if plugin is not None else name
        item = next((row for row in manager.list_plugins() if row["name"] == target), None)
        logger.info("WebUI 热重载插件 %s（授权与配置保留）", target)
        return {
            "ok": True,
            "item": item,
            "items": state.plugin_list(),
            "restart_required": False,
            "message": f"插件 {target} 已热重载，授权与配置保持不变。",
        }

    def _rss_service():
        """取 RSS 插件的 service（插件未加载时 None）。"""
        manager = state.plugins
        if manager is None:
            return None
        return manager.extras.get("rss")

    @app.get("/api/plugins/rss/subscriptions")
    def rss_subscriptions_list(request: Request):
        """RSS 插件订阅列表：读插件自己的订阅表。"""
        require_session(request)
        service = _rss_service()
        if service is None:
            raise ApiError(409, "RSS 插件未启用，订阅列表不可用")
        return {"ok": True, "items": service.store.list()}

    @app.delete("/api/plugins/rss/subscriptions")
    def rss_subscriptions_delete(request: Request):
        """RSS 插件删除一条订阅：按 feed_url + 目标定位（query 参数）。"""
        require_session(request)
        service = _rss_service()
        if service is None:
            raise ApiError(409, "RSS 插件未启用，无法删除订阅")
        feed_url = request.query_params.get("feed_url", "").strip()
        target_type = request.query_params.get("target_type", "").strip()
        target_id = request.query_params.get("target_id", "").strip()
        if not feed_url or target_type not in ("group", "private") or not target_id:
            raise ApiError(400, "缺少 feed_url / target_type / target_id")
        if not service.store.remove(feed_url, target_type, target_id):
            raise ApiError(404, "订阅不存在")
        return {"ok": True, "message": "订阅已删除"}

    @app.post("/api/plugins/rss/subscriptions")
    async def rss_subscriptions_create(request: Request):
        """RSS 插件新增订阅：先验证源有效，再入库（水位设到最新，不推旧内容）。"""
        require_session(request)
        service = _rss_service()
        if service is None:
            raise ApiError(409, "RSS 插件未启用，无法添加订阅")
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001 - 空 body/非法 JSON 都按未提交处理
            body = {}
        body = body or {}
        feed_url = str(body.get("feed_url") or "").strip()
        target_type = str(body.get("target_type") or "").strip()
        target_id = str(body.get("target_id") or "").strip()
        prefix = body.get("prefix")
        prefix = "" if prefix is None else str(prefix)
        if not feed_url.startswith(("http://", "https://")):
            raise ApiError(400, "订阅链接必须是 http(s) 地址")
        if target_type not in ("group", "private"):
            raise ApiError(400, "target_type 只能是 group 或 private")
        if not target_id:
            raise ApiError(400, "缺少 target_id")
        try:
            item = await service.add_subscription(
                feed_url, target_type, target_id, prefix=prefix, created_by="webui"
            )
        except ValueError as exc:
            raise ApiError(400, str(exc)) from exc
        return {"ok": True, "item": item}

    @app.patch("/api/plugins/rss/subscriptions")
    async def rss_subscriptions_update_prefix(request: Request):
        """RSS 插件改一条订阅的提醒前缀：prefix 为空字符串表示清除。"""
        require_session(request)
        service = _rss_service()
        if service is None:
            raise ApiError(409, "RSS 插件未启用，无法修改订阅")
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001 - 空 body/非法 JSON 都按未提交处理
            body = {}
        body = body or {}
        feed_url = str(body.get("feed_url") or "").strip()
        target_type = str(body.get("target_type") or "").strip()
        target_id = str(body.get("target_id") or "").strip()
        if not feed_url or target_type not in ("group", "private") or not target_id:
            raise ApiError(400, "缺少 feed_url / target_type / target_id")
        if "prefix" not in body:
            raise ApiError(400, "缺少 prefix")
        prefix = body.get("prefix")
        prefix = "" if prefix is None else str(prefix)
        if not service.store.set_prefix(feed_url, target_type, target_id, prefix):
            raise ApiError(404, "订阅不存在")
        return {"ok": True, "item": service.store.get(feed_url, target_type, target_id)}

    @app.get("/api/market")
    def market_snapshot(request: Request):
        """市场页数据：来源标注 + 本地/索引合并后的卡片列表。"""
        require_session(request)
        return {"ok": True, **market.snapshot()}

    def _market_action(func, plugin_id: str):
        try:
            result = func(plugin_id)
        except MarketError as exc:
            raise ApiError(exc.status, exc.message) from exc
        return {"ok": True, **result, "market": market.snapshot()}

    def _market_log(plugin_id: str, action: str):
        """操作完成后记一行日志，方便事后对账。"""
        logger.info("WebUI 从市场%s插件 %s", action, plugin_id)

    @app.post("/api/market/plugins/{plugin_id}/install")
    def market_install(plugin_id: str, request: Request):
        """安装：下载 zip → 校验 manifest → 落盘；默认不启用。"""
        require_session(request)
        result = _market_action(market.install, plugin_id)
        _market_log(plugin_id, "安装")
        return result

    @app.post("/api/market/plugins/{plugin_id}/update")
    def market_update(plugin_id: str, request: Request):
        """更新：换代码与 manifest，保留插件配置与启用状态。"""
        require_session(request)
        result = _market_action(market.update, plugin_id)
        _market_log(plugin_id, "更新")
        return result

    @app.post("/api/market/plugins/{plugin_id}/uninstall")
    def market_uninstall(plugin_id: str, request: Request):
        """卸载：启用中先停用，再删目录。"""
        require_session(request)
        result = _market_action(market.uninstall, plugin_id)
        _market_log(plugin_id, "卸载")
        return result

    # ------------------------------------------------------------------
    # 日志
    # ------------------------------------------------------------------

    @app.get("/api/logs")
    async def get_logs(request: Request, limit: int = 200, level: str | None = None, q: str | None = None):
        require_session(request)
        limit = max(1, min(int(limit), 1000))
        # 按昵称或 ID 也能查；同一页重复的发送者/会话只解析一次。
        person_for = lru_cache(maxsize=1000)(identities.person_id)
        chat_for = lru_cache(maxsize=1000)(identities.chat)
        query = (q or "").strip().casefold()
        items = []
        for row in log_records(limit=1000 if query else limit, level=level):
            item = dict(row)
            platform = row.get("platform", "")
            person_id = row.get("person_id")
            if not person_id and platform and row.get("sender_id"):
                person_id = f"{platform}:{row['sender_id']}"
            if person_id:
                item["person_identity"] = person_for(person_id, hint=row.get("sender_name", ""),
                                                  group_id=row.get("chat_id", "") if row.get("chat_type") == "group" else "")
            if row.get("chat_id") and row.get("chat_type"):
                item["chat_identity"] = chat_for(platform, row["chat_id"], chat_type=row["chat_type"])
            fields = [row["message"], row["logger"], person_id or ""]
            for key in ("person_identity", "chat_identity"):
                if value := item.get(key):
                    fields.extend([value["name"], value["id"]])
            if not query or any(query in value.casefold() for value in fields):
                items.append(item)
                if len(items) == limit:
                    break
        return {"ok": True, "items": items}

    # ------------------------------------------------------------------
    # 设置
    # ------------------------------------------------------------------

    @app.get("/api/config")
    async def get_config(request: Request):
        require_session(request)
        path = state.config_path
        text = path.read_text(encoding="utf-8") if path.exists() else ""
        # 整个原文编辑器无法可靠遮盖命令行、URL、任意 env/header 里的密钥。
        # 配了 MCP 时不下发原文，仍可用结构化表单编辑，或在本机编辑文件。
        try:
            raw = yaml.safe_load(text)
            section = raw.get("mcp") if isinstance(raw, dict) else None
            raw_hidden = bool(section.get("servers")) if isinstance(section, dict) else bool(section)
            llm = raw.get("llm") if isinstance(raw, dict) else None
            if isinstance(llm, dict) and ("providers" in llm or llm.get("api_key")):
                raw_hidden = True
        except yaml.YAMLError:
            raw_hidden = True
        return {
            "ok": True,
            "path": str(path),
            "text": "" if raw_hidden else text,
            "raw_hidden": raw_hidden,
            "exists": path.exists(),
            "effective": _mask_config(_config_to_dict(state.config)),
            "structured": structured_config(state.config),
            "layout": config_layout(),
            "plugins_available": state.plugin_list(),
            "restart_fields": _pending_restart_fields(state),
        }

    @app.put("/api/config")
    async def put_config(request: Request):
        require_session(request)
        body = await _json_body(request)
        if "config" in body:
            return await _save_structured_config(state, body.get("config"))
        # 兼容旧的原始 YAML 文本模式
        text = str(body.get("text") or "")
        try:
            backup = save_config_text(state.config_path, text)
        except ValueError as exc:
            raise ApiError(422, f"配置校验失败：{exc}") from exc
        logger.info("WebUI 保存配置到 %s", state.config_path)
        return {
            "ok": True,
            "mode": "text",
            "restart_required": True,
            "requires_restart": ["全部字段（原始 YAML 模式）"],
            "applied": [],
            "message": "配置已保存。原始 YAML 文本模式下需要重启 bot 才能生效。",
            "backup": str(backup) if backup else None,
        }

    # ------------------------------------------------------------------
    # 模型池（结构化设置页之外的轻量管理接口）
    # ------------------------------------------------------------------

    observations: dict[ModelTarget, _ModelObservations] = {}
    standalone_client: LLMClient | None = None

    def diagnostic_client() -> LLMClient:
        # 在线 bot 必须共用其预算台账；独立 WebUI 才建自己的带持久化预算的客户端。
        nonlocal standalone_client
        live = getattr(state.bot, "llm", None)
        if isinstance(live, LLMClient):
            return live
        if standalone_client is None or standalone_client.config is not state.config.llm:
            standalone_client = LLMClient(state.config.llm, usage_recorder=make_usage_recorder(state.store))
        return standalone_client

    def observed_catalog():
        # 密钥/地址随配置热更新。旧请求可以结束，但其锁和结果不能进入新端点的视图。
        catalog, _ = state.config.llm.catalog_view()
        rows = {}
        current = set()
        for row in catalog:
            target = ModelTarget(row["name"], "", row["base_url"], row["api_key"])
            current.add(target)
            obs = observations.setdefault(target, _ModelObservations())
            models = set(row["models"])
            for removed in obs.probes.keys() - models:
                del obs.probes[removed]
            rows[target.provider] = (target, models, obs)
        for obsolete in observations.keys() - current:
            del observations[obsolete]
        return rows

    def diagnostic_target(body, *, probe=False):
        if body.keys() - ({"provider", "model"} if probe else {"provider", "refresh"}):
            raise ApiError(422, "只接受已保存的提供商与诊断参数")
        provider = body.get("provider")
        if not isinstance(provider, str) or provider not in (rows := observed_catalog()):
            raise ApiError(422, "请先保存提供商")
        target, models, obs = rows[provider]
        if probe:
            model = body.get("model")
            if not isinstance(model, str) or model not in models:
                raise ApiError(422, "只能探测已保存在该提供商目录中的单个模型")
            target = ModelTarget(provider, model, target.base_url, target.api_key)
        elif not isinstance(body.get("refresh", False), bool):
            raise ApiError(422, "refresh 必须是布尔值")
        return target, obs

    @app.post("/api/models/discover")
    async def discover_models(request: Request):
        require_session(request)
        body = await _json_body(request)
        target, obs = diagnostic_target(body)
        async with obs.lock:
            if obs.discovery and not body.get("refresh") and time.monotonic() < obs.expires:
                return {**obs.discovery, "cached_at": obs.discovery["checked_at"]}
            try:
                ids = await diagnostic_client().discover_models(target)
                result = {"status": "available", "models": ids}
            except LLMError as exc:
                result = {"status": "error", "models": [], "error": request_result_code(exc)}
            obs.discovery = {**result, "checked_at": _checked_at(), "cached_at": None}
            obs.expires = time.monotonic() + MODEL_LIST_TTL
            return obs.discovery

    @app.post("/api/models/probe")
    async def probe_model(request: Request):
        require_session(request)
        target, obs = diagnostic_target(await _json_body(request), probe=True)
        try:
            await diagnostic_client().probe_model(target)
            result = {"status": "available"}
        except LLMError as exc:
            result = {"status": "error", "error": request_result_code(exc)}
        obs.probes[target.model] = {**result, "checked_at": _checked_at()}
        return obs.probes[target.model]

    def _pool_snapshot(config) -> dict[str, Any]:
        """当前模型池视图：角色顺序、模型列表与实际策略。"""
        llm = config.llm
        catalog = model_catalog_form(llm)
        configured = catalog["role_pools"] if llm.providers is not None else llm.models
        roles = dict.fromkeys((*MODEL_ROLES, *configured, *llm.model_strategies))
        return {
            **catalog,
            "observations": {
                name: {"discovery": obs.discovery, "probes": dict(obs.probes)}
                for name, (_, _, obs) in observed_catalog().items()
            },
            "strategy": config.llm.model_strategy,
            "strategies": dict(config.llm.model_strategies),
            "roles": [
                {
                    "role": role,
                    "label": MODEL_ROLE_LABELS.get(role, role),
                    "models": config.llm.models_for(role),
                    "configured": role in configured,
                    "strategy": config.llm.strategy_for(role),
                    "has_override": role in config.llm.model_strategies,
                }
                for role in roles
            ],
        }

    @app.get("/api/models/pool")
    async def get_model_pool(request: Request):
        require_session(request)
        return {"ok": True, **_pool_snapshot(state.config)}

    @app.put("/api/models/pool")
    async def put_model_pool(request: Request):
        require_session(request)
        body = await _json_body(request)
        aliases = {"strategy": "model_strategy", "strategies": "model_strategies"}
        fields = {"providers", "role_pools", "models", "model_strategy", "model_strategies",
                  "temperature", "chat_temperature", "chat_frequency_penalty", "timeout", "max_retries",
                  "cooldown_seconds"}
        llm = {aliases.get(key, key): value for key, value in body.items() if aliases.get(key, key) in fields}
        if not llm:
            raise ApiError(400, "至少要提交一个模型目录、池或策略字段")
        before = _config_snapshot(state.config)
        saved = await _save_structured_config(state, {"llm": llm})
        after = _config_snapshot(state.config)
        # 只有 llm 段会变：策略/列表都随 LLM 客户端重建热生效
        changed = [
            key
            for key in sorted(set(before) | set(after))
            if key.startswith("llm.") and before.get(key) != after.get(key)
        ]
        return {
            **{key: saved[key] for key in ("ok", "requires_restart", "backup")},
            "applied": ["llm"] if changed else [],
            "changed": changed,
            "message": _save_message(["llm"] if changed else [], saved["requires_restart"]),
            **_pool_snapshot(state.config),
        }

    @app.post("/api/restart")
    async def restart(request: Request):
        require_session(request)
        try:
            command = state.request_restart()
        except Exception as exc:  # noqa: BLE001 - 启动命令构造失败要说清楚
            raise ApiError(500, f"重启失败：{exc}") from exc
        logger.info("WebUI 请求立即重启：%s", " ".join(command))
        return {
            "ok": True,
            "message": "进程正在重启，稍后会自动刷新页面。",
            "command": command,
            "webui_only": state.webui_only,
        }

    # ------------------------------------------------------------------
    # 人设
    # ------------------------------------------------------------------

    @app.get("/api/persona")
    async def get_persona(request: Request):
        require_session(request)
        return _persona_payload(state)

    @app.put("/api/persona")
    async def put_persona(request: Request):
        require_session(request)
        body = await _json_body(request)
        text = str(body.get("text") or "")
        file = str(body.get("file") or "persona")
        if file not in PERSONA_FILES:
            raise ApiError(422, f"未知的人格文件：{file}")
        if not text.strip():
            raise ApiError(422, "人格内容不能为空")
        result = _apply_persona(state, text, name=file)
        logger.info("WebUI 保存人格 %s 到 %s（%s）", file, result["saved_path"], result["message"])
        return {"ok": True, **result, "persona": _persona_payload(state)}

    @app.post("/api/persona/reset")
    async def reset_persona(request: Request):
        require_session(request)
        # 旧前端不带请求体；请求体可选，带 file 时只接受已存在的五文件名字
        try:
            body = await _json_body(request)
        except ApiError:
            body = {}
        file = str(body.get("file") or "persona")
        if file not in PERSONA_FILES:
            raise ApiError(422, f"未知的人格文件：{file}")
        directory = _persona_dir(state)
        if (directory / "persona.md").is_file() and file != "persona":
            raise ApiError(422, "五文件人设只支持重置 persona.md；其余文件请直接编辑")
        result = _apply_persona(state, DEFAULT_PERSONA, name="persona")
        logger.info("WebUI 恢复默认人格（%s）", result["message"])
        return {"ok": True, **result, "persona": _persona_payload(state)}

    @app.get("/api/persona/preview")
    async def preview_persona(request: Request):
        require_session(request)
        stage = request.query_params.get("stage") or "single"
        if stage not in ("single", "planner", "generator", "legacy"):
            raise ApiError(422, f"未知的组装阶段：{stage}")
        persona = state.bot_persona()
        if persona is None:
            path, exists, file_text, _ = _persona_file_info(state)
            persona, _source = _effective_persona(state, file_text, exists)
        if persona.multi_file:
            prompt = persona.system_prompt(stage=stage)
        else:
            prompt = persona.system_prompt()
        return {
            "ok": True,
            "prompt": _preview_with_prompt(prompt),
            "stage": stage,
            "source": "bot" if state.bot_persona() is not None else "file",
        }

    # ------------------------------------------------------------------
    # 说话例子：分条增删改 + 生效数开关
    # ------------------------------------------------------------------
    # 例子文件每次拼提示词时现读，改完下一条 bot 回复就生效，无需重启。
    # 生效数 / 启用开关走结构化配置保存，同样热生效（见 restart_fields）。

    @app.get("/api/persona/examples")
    async def get_persona_examples(request: Request):
        require_session(request)
        return _examples_payload(state)

    @app.post("/api/persona/examples")
    async def add_persona_example(request: Request):
        require_session(request)
        body = await _json_body(request)
        turns = _require_example_body(body)
        examples = _read_examples(state)
        if _conversation_key(turns) in (_conversation_key(e) for e in examples):
            raise ApiError(422, "这段对话已经存在")
        examples.append(turns)
        _save_examples(state, examples)
        logger.info("WebUI 新增说话例子（共 %d 条）", len(examples))
        return _examples_payload(state)

    @app.put("/api/persona/examples/settings")
    async def update_persona_examples_settings(request: Request):
        require_session(request)
        body = await _json_body(request)
        update: dict[str, Any] = {}
        for key in body:
            if key not in ("count", "enabled"):
                raise ApiError(422, f"未知的设置字段：{key}")
        if "count" in body:
            count = body.get("count")
            if isinstance(count, bool) or not isinstance(count, int) or count < 0:
                raise ApiError(422, "生效条数应为不小于 0 的整数")
            update["examples_count"] = count
        if "enabled" in body:
            enabled = body.get("enabled")
            if not isinstance(enabled, bool):
                raise ApiError(422, "启用开关应为 true 或 false")
            update["examples_enabled"] = enabled
        if not update:
            raise ApiError(422, "请提供 count 或 enabled")
        result = await _save_structured_config(state, {"persona": update})
        logger.info("WebUI 修改说话例子设置：%s", update)
        return {**result, "examples": _examples_payload(state)}

    @app.put("/api/persona/examples/{index}")
    async def update_persona_example(index: int, request: Request):
        require_session(request)
        body = await _json_body(request)
        turns = _require_example_body(body)
        examples = _read_examples(state)
        _check_example_index(examples, index)
        if _conversation_key(turns) in (
            _conversation_key(e) for i, e in enumerate(examples) if i != index
        ):
            raise ApiError(422, "这段对话已经存在")
        examples[index] = turns
        _save_examples(state, examples)
        logger.info("WebUI 修改第 %d 条说话例子", index + 1)
        return _examples_payload(state)

    @app.delete("/api/persona/examples/{index}")
    async def delete_persona_example(index: int, request: Request):
        require_session(request)
        examples = _read_examples(state)
        _check_example_index(examples, index)
        del examples[index]
        _save_examples(state, examples)
        logger.info("WebUI 删除第 %d 条说话例子（剩余 %d 条）", index + 1, len(examples))
        return _examples_payload(state)

    # 一段对话里的话语：直接增删改一轮，改完下一条 bot 回复就生效。
    @app.post("/api/persona/examples/{index}/turns")
    async def add_persona_example_turn(index: int, request: Request):
        require_session(request)
        body = await _json_body(request)
        turn = _require_example_turn(body)
        examples = _read_examples(state)
        _check_example_index(examples, index)
        if len(examples[index]) >= _EXAMPLE_MAX_TURNS:
            raise ApiError(422, f"一段对话最多 {_EXAMPLE_MAX_TURNS} 轮")
        examples[index].append(turn)
        _save_examples(state, examples)
        logger.info("WebUI 第 %d 条例子新增一轮话语", index + 1)
        return _examples_payload(state)

    @app.put("/api/persona/examples/{index}/turns/{turn_index}")
    async def update_persona_example_turn(index: int, turn_index: int, request: Request):
        require_session(request)
        body = await _json_body(request)
        turn = _require_example_turn(body)
        examples = _read_examples(state)
        _check_example_index(examples, index)
        _check_turn_index(examples[index], turn_index)
        examples[index][turn_index] = turn
        _save_examples(state, examples)
        logger.info("WebUI 修改第 %d 条例子第 %d 轮话语", index + 1, turn_index + 1)
        return _examples_payload(state)

    @app.delete("/api/persona/examples/{index}/turns/{turn_index}")
    async def delete_persona_example_turn(index: int, turn_index: int, request: Request):
        require_session(request)
        examples = _read_examples(state)
        _check_example_index(examples, index)
        _check_turn_index(examples[index], turn_index)
        del examples[index][turn_index]
        if not examples[index]:
            # 最后一轮删掉，这段对话也没了
            del examples[index]
            logger.info("WebUI 删除第 %d 条例子最后一轮，整段对话已移除", index + 1)
        else:
            logger.info("WebUI 删除第 %d 条例子第 %d 轮话语", index + 1, turn_index + 1)
        _save_examples(state, examples)
        return _examples_payload(state)

    # ------------------------------------------------------------------
    # 静态页
    # ------------------------------------------------------------------

    @app.get("/", include_in_schema=False)
    async def index():
        return FileResponse(STATIC_DIR / "index.html", media_type="text/html")

    # 浏览器图标：跳到 bot 当前登录 QQ 的头像（腾讯 qlogo 外部接口现取），
    # 解析不到账号时回退内置 favicon.svg。解析结果缓存 1 小时，避免每次
    # 取图标都打协议端。
    _bot_avatar_cache: dict[str, Any] = {"uid": "", "expires": 0.0}

    async def _bot_avatar_target() -> str:
        now = time.time()
        cached = _bot_avatar_cache["uid"]
        if cached and now < _bot_avatar_cache["expires"]:
            return avatar_url("snowluma", cached)
        uid = ""
        adapters_cfg = getattr(state.config, "adapters", {}) or {}
        snow_cfg = adapters_cfg.get("snowluma") if isinstance(adapters_cfg, dict) else None
        if isinstance(snow_cfg, dict):
            uid = str(snow_cfg.get("self_id") or "").strip()
        bot = state.bot
        adapter = (getattr(bot, "adapters", {}) or {}).get("snowluma") if bot is not None else None
        if not uid and adapter is not None:
            uid = str(getattr(adapter, "self_id", "") or "").strip()
        if not uid and adapter is not None and hasattr(adapter, "call_api"):
            try:
                payload = await adapter.call_api("get_login_info", {})
                uid = str((payload.get("data") or {}).get("user_id") or "").strip()
            except Exception:  # noqa: BLE001 - 取不到就回退默认图标，不影响页面
                logger.debug("获取 bot 登录信息失败，图标回退默认", exc_info=True)
        url = avatar_url("snowluma", uid) if uid else ""
        if url:
            _bot_avatar_cache.update(uid=uid, expires=now + 3600)
            return url
        return "/static/favicon.svg"

    @app.get("/bot-avatar", include_in_schema=False)
    async def bot_avatar():
        return RedirectResponse(
            await _bot_avatar_target(),
            status_code=302,
            headers={"Cache-Control": "public, max-age=3600"},
        )

    # ------------------------------------------------------------------
    # SnowLuma WebUI 同域反代（公网穿透时不跳用户本地 127.0.0.1）
    # ------------------------------------------------------------------

    from .snowluma_proxy import PREFIX as _SL_PREFIX
    from .snowluma_proxy import UPSTREAM as _SL_UPSTREAM
    from .snowluma_proxy import VNC_PREFIX as _SL_VNC_PREFIX
    from .snowluma_proxy import VNC_UPSTREAM as _SL_VNC_UPSTREAM
    from .snowluma_proxy import (
        rewrite_html,
        rewrite_js,
        rewrite_location,
        rewrite_set_cookie,
        strip_asset_segment,
    )


    @app.websocket(_SL_PREFIX + "/{path:path}")
    async def snowluma_webui_ws(websocket: WebSocket, path: str):
        from fastapi import WebSocketDisconnect

        sign = signer()
        authed = True
        if sign is not None and sign.auth_required:
            authed = bool(sign.parse(websocket.cookies.get(COOKIE_NAME, "")))
        if not authed:
            logger.warning("SnowLuma WebUI WS 反代拒绝：会话无效")
            await websocket.close(code=4401)
            return
        try:
            from websockets.asyncio.client import connect as ws_connect
        except ImportError:  # pragma: no cover - 旧版 websockets
            from websockets.client import connect as ws_connect  # type: ignore
        target = _SL_UPSTREAM.replace("http://", "ws://", 1).replace("https://", "wss://", 1) + "/" + path
        if websocket.url.query:
            target += "?" + websocket.url.query
        try:
            # 上游是本机 SnowLuma，绝不能走进程环境里的 HTTP_PROXY
            upstream = await ws_connect(target, max_size=None, proxy=None)
        except Exception:  # noqa: BLE001 - 本体未运行就关连接
            await websocket.close(code=4502)
            return
        await websocket.accept()

        async def _to_upstream():
            try:
                while True:
                    msg = await websocket.receive()
                    if msg.get("type") == "websocket.disconnect":
                        break
                    if msg.get("bytes") is not None:
                        await upstream.send(msg["bytes"])
                    elif msg.get("text") is not None:
                        await upstream.send(msg["text"])
            except WebSocketDisconnect:
                pass
            finally:
                await upstream.close()

        async def _to_client():
            try:
                async for msg in upstream:
                    if isinstance(msg, bytes):
                        await websocket.send_bytes(msg)
                    else:
                        await websocket.send_text(msg)
            except Exception:  # noqa: BLE001 - 上游断开即关客户端
                pass
            finally:
                try:
                    await websocket.close()
                except Exception:  # noqa: BLE001
                    pass

        await asyncio.gather(_to_upstream(), _to_client())


    # SnowLuma noVNC 同域反代（容器桌面，QQ 扫码登录界面）
    @app.websocket(_SL_VNC_PREFIX + "/{path:path}")
    async def snowluma_vnc_ws(websocket: WebSocket, path: str):
        from fastapi import WebSocketDisconnect

        sign = signer()
        authed = True
        if sign is not None and sign.auth_required:
            authed = bool(sign.parse(websocket.cookies.get(COOKIE_NAME, "")))
        if not authed:
            logger.warning("SnowLuma VNC WS 反代拒绝：会话无效")
            await websocket.close(code=4401)
            return
        try:
            from websockets.asyncio.client import connect as ws_connect
        except ImportError:  # pragma: no cover - 旧版 websockets
            from websockets.client import connect as ws_connect  # type: ignore
        target = _SL_VNC_UPSTREAM.replace("http://", "ws://", 1).replace("https://", "wss://", 1) + "/" + path
        if websocket.url.query:
            target += "?" + websocket.url.query
        # noVNC 的 websockify 要协商 binary/base64 子协议，两边原样透传
        offered = [p.strip() for p in websocket.headers.get("sec-websocket-protocol", "").split(",") if p.strip()]
        try:
            upstream = await ws_connect(target, max_size=None, proxy=None, subprotocols=offered or None)
        except Exception as exc:  # noqa: BLE001 - 本体未运行就关连接
            logger.warning("SnowLuma VNC WS 反代上游连接失败 %s：%s", target, exc)
            await websocket.close(code=4502)
            return
        await websocket.accept(subprotocol=getattr(upstream, "subprotocol", None))

        async def _to_upstream():
            try:
                while True:
                    msg = await websocket.receive()
                    if msg.get("type") == "websocket.disconnect":
                        break
                    if msg.get("bytes") is not None:
                        await upstream.send(msg["bytes"])
                    elif msg.get("text") is not None:
                        await upstream.send(msg["text"])
            except WebSocketDisconnect:
                pass
            finally:
                await upstream.close()

        async def _to_client():
            try:
                async for msg in upstream:
                    if isinstance(msg, bytes):
                        await websocket.send_bytes(msg)
                    else:
                        await websocket.send_text(msg)
            except Exception:  # noqa: BLE001 - 上游断开即关客户端
                pass
            finally:
                try:
                    await websocket.close()
                except Exception:  # noqa: BLE001
                    pass

        await asyncio.gather(_to_upstream(), _to_client())

    @app.api_route(
        _SL_PREFIX + "/{path:path}",
        methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
        include_in_schema=False,
    )
    async def snowluma_webui_proxy(request: Request, path: str):
        if not current_session(request):
            return RedirectResponse("/", status_code=302)
        import httpx
        from fastapi.responses import Response

        headers = {
            k: v
            for k, v in request.headers.items()
            if k.lower() not in ("host", "content-length", "connection")
        }
        # 不把 bot 会话 cookie 透传给 SnowLuma；它自己的 cookie 照常带。
        cookie = headers.get("cookie", "")
        kept = [c.strip() for c in cookie.split(";") if c.strip() and not c.strip().startswith(COOKIE_NAME + "=")]
        if kept:
            headers["cookie"] = "; ".join(kept)
        else:
            headers.pop("cookie", None)
        url = f"{_SL_UPSTREAM}/{strip_asset_segment(path)}"
        if request.url.query:
            url += "?" + request.url.query
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, read=120.0), follow_redirects=False) as client:
                upstream = await client.request(
                    request.method, url, headers=headers, content=await request.body()
                )
        except httpx.HTTPError:
            return JSONResponse(
                {"ok": False, "error": "SnowLuma WebUI 未响应（本体未运行或端口 5099 不通）"},
                status_code=502,
            )
        out_headers: dict[str, str] = {}
        set_cookies = []
        for k, v in upstream.headers.multi_items():
            lk = k.lower()
            if lk in ("content-length", "content-encoding", "transfer-encoding", "connection"):
                continue
            if lk == "set-cookie":
                set_cookies.append(rewrite_set_cookie(v))
            elif lk == "location":
                out_headers[k] = rewrite_location(v)
            else:
                out_headers[k] = v
        content = upstream.content
        content_type = upstream.headers.get("content-type", "")
        if "text/html" in content_type:
            content = rewrite_html(content.decode("utf-8", "replace")).encode("utf-8")
            out_headers["Cache-Control"] = "no-store"
        elif "javascript" in content_type or "text/css" in content_type:
            # 改写过的 bundle 绝不能被浏览器/边缘缓存旧版：CF 穿透时
            # zone browser_cache_ttl 会给 .js 盖 4 小时缓存，旧 bundle
            # 不认 /snowluma 前缀必 404（2026-12-17 三轮真因）
            out_headers["Cache-Control"] = "no-store"
            if "javascript" in content_type:
                content = rewrite_js(content)
        response = Response(content=content, status_code=upstream.status_code, headers=out_headers)
        for cookie_value in set_cookies:
            response.headers.append("set-cookie", cookie_value)
        return response


    @app.api_route(
        _SL_VNC_PREFIX + "/{path:path}",
        methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
        include_in_schema=False,
    )
    async def snowluma_vnc_proxy(request: Request, path: str):
        if not current_session(request):
            return RedirectResponse("/", status_code=302)
        import httpx
        from fastapi.responses import Response

        headers = {
            k: v
            for k, v in request.headers.items()
            if k.lower() not in ("host", "content-length", "connection", "cookie")
        }
        url = f"{_SL_VNC_UPSTREAM}/{path}"
        if request.url.query:
            url += "?" + request.url.query
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, read=120.0), follow_redirects=False) as client:
                upstream = await client.request(
                    request.method, url, headers=headers, content=await request.body()
                )
        except httpx.HTTPError:
            return JSONResponse(
                {"ok": False, "error": "SnowLuma VNC 未响应（本体未运行或端口 6081 不通）"},
                status_code=502,
            )
        out_headers = {
            k: v
            for k, v in upstream.headers.multi_items()
            if k.lower() not in ("content-length", "content-encoding", "transfer-encoding", "connection")
        }
        out_headers["Cache-Control"] = "no-store"
        return Response(content=upstream.content, status_code=upstream.status_code, headers=out_headers)


    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    return app


async def _json_body(request: Request) -> dict[str, Any]:
    try:
        body = await request.json()
    except Exception as exc:  # noqa: BLE001
        raise ApiError(400, "请求体不是合法 JSON") from exc
    if not isinstance(body, dict):
        raise ApiError(400, "请求体必须是 JSON 对象")
    return body


def _read_raw_config(path: Path) -> dict[str, Any]:
    """读取 config.yaml 的原始字典；不存在或为空返回 ``{}``。"""
    import yaml

    if not path.exists():
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise ApiError(500, "config.yaml 顶层不是键值对，无法写入")
    return data


def _pending_restart_fields(state: WebState) -> list[str]:
    """还没重启生效的字段：本次保存记下的 + 磁盘与内存的差异。"""
    fields = list(state.extras.get("pending_restart") or [])
    if state.config_path.exists():
        try:
            disk = Config.load(state.config_path)
        except Exception:  # noqa: BLE001 - 文件坏了不阻塞查看页面
            disk = None
        if disk is not None:
            for field in restart_fields(state.config, disk):
                if field not in fields:
                    fields.append(field)
    return fields


async def _save_structured_config(state: WebState, payload: Any) -> dict[str, Any]:
    """结构化保存：校验 → 合并 → 写盘 → 热应用 → 返回生效方式。"""
    import yaml

    path = state.config_path
    try:
        update = validate_structured(payload)
        merged = merge_config(_read_raw_config(path), update)
        new_config = Config.from_raw(merged)
    except ConfigValidationError as exc:
        raise ApiError(422, f"配置校验失败：{exc}", fields=exc.fields) from exc
    except (TypeError, ValueError) as exc:
        raise ApiError(
            422, f"配置校验失败：{exc}", fields=[{"field": "config", "message": str(exc)}]
        ) from exc

    # 安全底线与启动时一致：绑非本地地址必须有口令，不允许通过表单绕过
    try:
        check_bind_security(new_config.webui)
    except BindSecurityError as exc:
        raise ApiError(
            422, str(exc), fields=[{"field": "webui.password", "message": str(exc)}]
        ) from exc

    explicit_enables = "enabled" in update.get("plugins", {})
    added = set(new_config.plugins.enabled) - set(state.config.plugins.enabled)
    if explicit_enables and added:
        if new_config.plugins.dir != state.config.plugins.dir or (
            state.plugins is not None and new_config.plugins.dir != state.plugins.config.plugins.dir
        ):
            raise ApiError(422, "请先保存插件目录并重启，再启用该目录中的插件")
        if state.plugins is None:
            manager = state.offline_plugin_manager()
            for name in sorted(added):
                plugin = manager.plugins.get(name)
                if plugin is None:
                    continue
                try:
                    manager.trust_for_enable(plugin)
                except ManifestError as exc:
                    raise ApiError(422, f"插件 {name} 的 manifest 不合规：{exc}") from exc
                except OSError as exc:
                    raise ApiError(500, str(exc)) from exc

    text = yaml.safe_dump(merged, allow_unicode=True, sort_keys=False)
    try:
        backup = save_config_text(path, text)
    except ValueError as exc:
        raise ApiError(422, f"配置校验失败：{exc}") from exc

    # 先把旧配置的快照留下（apply_config 会改 state.config）
    before = _config_snapshot(state.config)
    requires_restart = state.apply_config(new_config, trust_plugin_enables=explicit_enables)
    after = _config_snapshot(new_config)
    # 独立 WebUI 模式没有运行中的插件管理器，插件开关只能写配置、重启后生效
    if (
        state.plugins is None
        and before.get("plugins.enabled") != after.get("plugins.enabled")
        and "plugins.enabled" not in requires_restart
    ):
        requires_restart.append("plugins.enabled")

    # 逐个提交字段判定生效方式：只看真正改过的叶子，避免「全部已生效」的误导
    resolution: dict[str, str] = {}
    applied_groups: list[str] = []

    def _is_restart(field: str) -> bool:
        return any(
            field == item or field.startswith(item + ".") for item in requires_restart
        )

    for group, value in update.items():
        if group == "database_path":
            leaves = ["database_path"]
        else:
            leaves = _leaf_paths(group, value)
        hot_changed = False
        for leaf in leaves:
            if _is_restart(leaf):
                resolution[leaf] = "restart"
                continue
            resolution[leaf] = "hot"
            if _get_path(before, leaf) != _get_path(after, leaf):
                hot_changed = True
        if hot_changed:
            applied_groups.append(group)

    old_password = before.get("webui.password")
    logger.info(
        "WebUI 保存结构化配置到 %s（热生效：%s；需重启：%s）",
        path,
        ", ".join(applied_groups) or "无",
        ", ".join(requires_restart) or "无",
    )
    payload: dict[str, Any] = {
        "ok": True,
        "mode": "structured",
        "applied": applied_groups,
        "requires_restart": requires_restart,
        "restart_required": bool(requires_restart),
        "resolution": resolution,
        "message": _save_message(applied_groups, requires_restart),
        "backup": str(backup) if backup else None,
        "structured": structured_config(new_config),
        # 口令改了当前会话会失效，提示前端重新登录
        "relogin": bool(
            "webui.password" in resolution
            and old_password != new_config.webui.password
        ),
    }
    return payload


def _leaf_paths(prefix: str, value: Any) -> list[str]:
    """把嵌套字典展开成点分字段路径；列表/标量视为叶子。"""
    # 角色池、角色策略都是整表替换；只比较提交的键会漏掉最后删掉的条目。
    if prefix in ("llm.role_pools", "llm.model_strategies"):
        return [prefix]
    if isinstance(value, dict) and value:
        paths: list[str] = []
        for key, item in value.items():
            paths.extend(_leaf_paths(f"{prefix}.{key}", item))
        return paths
    return [prefix]


def _config_snapshot(config: Config) -> dict[str, Any]:
    """把 Config 摊平成点分路径 → 值的字典，替代字段可以直接比较。"""
    from dataclasses import asdict

    data = asdict(config)
    flat: dict[str, Any] = {"persona.path": config.persona_path}
    flat.update({f"persona.{key}": value for key, value in config.persona_example_options().items()})
    for section, value in data.items():
        if not isinstance(value, dict):
            flat[section] = value
            continue
        for key, item in value.items():
            path = f"{section}.{key}"
            if isinstance(item, dict) and item:
                for sub_key, sub_item in item.items():
                    flat[f"{path}.{sub_key}"] = sub_item
            else:
                flat[path] = item
    # 「留空」在这几个字段上有两种等价写法（None 与空串），比较时统一，
    # 否则「打开设置直接保存」会被误判为改过；``llm.models`` 与
    # ``llm.model_strategies`` 也是整段比较
    for path in (
        "llm.extract_model",
        "llm.consolidate_model",
        "llm.gate_model",
        "llm.models",
        "llm.model_strategies",
    ):
        if flat.get(path) is None:
            flat[path] = ""
    return flat


def _get_path(flat: dict[str, Any], path: str) -> Any:
    """按点分路径从摊平字典取值；没这个键时按前缀取。"""
    if path in flat:
        return flat[path]
    prefix = path + "."
    matches = {key: value for key, value in flat.items() if key.startswith(prefix)}
    return matches or flat.get(path)


def _save_message(applied: list[str], requires_restart: list[str]) -> str:
    groups = {
        "llm": "模型与接口",
        "memory": "记忆",
        "privacy": "跨场合隐私保护",
        "chat": "聊天与回复",
        "reply": "回复形态（拆条）",
        "decision": "开口护栏",
        "computer": "操作电脑",
        "emotion": "情绪与好感度",
        "plugins": "插件",
        "webui": "WebUI",
        "persona": "人格",
        "adapters": "适配器",
        "log_level": "日志级别",
        "background_check_minutes": "后台检查",
        "database_path": "数据库路径",
    }
    parts = []
    if applied:
        parts.append("已立即生效：" + "、".join(groups.get(g, g) for g in applied))
    if requires_restart:
        parts.append(
            "需重启后生效：" + describe_restart_fields(requires_restart)
        )
    return "。".join(parts) or "配置已保存（与当前一致，无需变更）"


def _config_to_dict(config) -> dict[str, Any]:
    """设置页展示用的「当前生效配置」，口令字段留空。"""
    from dataclasses import asdict

    data = asdict(config)
    data["mcp"] = mcp_form(config.mcp)
    if config.llm.providers is not None:
        for key in LEGACY_LLM_ROUTE_KEYS:
            data["llm"].pop(key, None)
        data["llm"].update(model_catalog_form(config.llm))
    data["webui"]["password"] = ""
    return data


# 供测试/外部调用：明确导出
__all__ = ["create_app", "ApiError", "BindSecurityError", "STATIC_DIR"]
