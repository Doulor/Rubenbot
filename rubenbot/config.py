"""配置加载：读取单个 YAML，并给出合理默认值。

配置里支持 ``${ENV_VAR}`` 形式的环境变量展开，方便把 api_key 放在环境变量里。
"""

from __future__ import annotations

import ipaddress
import logging
import math
import os
import re
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

from .linkparse.settings import LinkConfig
from .llm_budget import LLMBudgetConfig
from .persona import DEFAULT_IDENTITY_TRIGGERS

logger = logging.getLogger(__name__)

_ENV_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _safe_nonnegative_int(value: Any, default: int) -> int:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return default
    try:
        return max(0, int(value))
    except ValueError:
        return default


def _expand_env(value: Any) -> Any:
    """递归展开字符串里的 ${VAR}；未定义时替换为空串。"""
    if isinstance(value, str):
        return _ENV_PATTERN.sub(lambda m: os.environ.get(m.group(1), ""), value)
    if isinstance(value, list):
        return [_expand_env(item) for item in value]
    if isinstance(value, dict):
        return {key: _expand_env(item) for key, item in value.items()}
    return value


DEFAULT_CHAT_MODEL = "gpt-4o-mini"

# 预置角色及其回退链：自身没配模型时沿链找，最终都落到 chat。
# 未知角色（插件/新代码自定义的 task）同样回退 chat，不报错。
ROLE_FALLBACKS: dict[str, tuple[str, ...]] = {
    "chat": (),
    # 核心回复：真正回复人的那一次生成（含工具轮次）单独成角色，
    # 按次计费的贵模型只配给它；没配就跟随 chat，后台调用不碰它。
    "reply": ("chat",),
    # 电脑操控：操作委托的多轮工具循环单独成角色，不吃核心回复的按次额度；
    # 没配就跟随 chat（便宜池打头），失败/交付说明句也走它。
    "computer": ("chat",),
    "extract": ("chat",),
    "consolidate": ("chat",),
    "fast": ("chat",),
    # 回复门：生成前那一次便宜分类；没单独配就跟随 fast，再沿链落到 chat
    "reply_gate": ("fast", "chat"),
    "summary": ("chat",),
    "vision": ("chat",),
    # 记忆 v2：分寸审查没配就跟随 chat；画像提炼沿用归纳模型
    "gate": ("chat",),
    "distill": ("consolidate", "chat"),
}

# 预置角色表；`models` 里写别的角色名也允许，只是回退链只有 chat
MODEL_ROLES: tuple[str, ...] = tuple(ROLE_FALLBACKS)

# 模型池策略：全局默认值 + 每角色可用同名字段覆盖。
# - failover：按列表顺序调，失败（超时/连接错误/429/5xx）自动切下一个；
# - round_robin：每次调用按顺序轮换起点，计数只在内存里；
# - random：每次调用在列表里均匀随机挑起点。
# 列表只有一个模型时三种策略完全等价（等于旧行为）。
MODEL_STRATEGIES: tuple[str, ...] = ("failover", "round_robin", "random")
DEFAULT_MODEL_STRATEGY = "failover"


@dataclass(frozen=True)
class ModelTarget:
    """一次尝试使用的完整目标；构造后不再从角色名反查提供商。"""

    provider: str
    model: str
    base_url: str
    api_key: str = field(repr=False)


def _catalog_text(value: Any, path: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{path} 必须是非空字符串")
    return value.strip()


def _parse_catalog(providers: Any, pools: Any) -> tuple[list[dict], dict[str, list[dict]]]:
    """校验整个引用图：只有目录里的（提供商、模型）组合才能进入角色池。"""
    if not isinstance(providers, list) or not providers:
        raise ValueError("llm.providers 必须是非空列表")
    catalog = []
    by_name: dict[str, set[str]] = {}
    for index, entry in enumerate(providers):
        path = f"llm.providers[{index}]"
        if not isinstance(entry, dict) or entry.keys() - {"name", "base_url", "api_key", "models"}:
            raise ValueError(f"{path} 应为包含提供商字段的对象")
        name = _catalog_text(entry.get("name"), f"{path}.name")
        if name in by_name:
            raise ValueError(f"{path}.name 提供商名称重复")
        url = _catalog_text(entry.get("base_url"), f"{path}.base_url")
        try:
            parsed = urlsplit(url)
            valid = (
                parsed.scheme in ("http", "https")
                and parsed.hostname
                and parsed.username is None
                and not re.search(r"[?#\\\s\x00-\x1f\x7f]", url)
            )
            _ = parsed.port  # 非法端口不能留到运行时才报错
        except ValueError:
            valid = False
        if not valid:
            raise ValueError(f"{path}.base_url 应为不含凭据、查询或片段的 HTTP(S) 地址")
        key = entry.get("api_key", "")
        if not isinstance(key, str):
            raise ValueError(f"{path}.api_key 应为字符串")
        models = entry.get("models")
        if not isinstance(models, list):
            raise ValueError(f"{path}.models 应为模型名列表")
        names = [_catalog_text(m, f"{path}.models") for m in models]
        if len(names) != len(set(names)):
            raise ValueError(f"{path}.models 有重复模型名")
        by_name[name] = set(names)
        catalog.append({"name": name, "base_url": url, "api_key": key, "models": names})

    if not isinstance(pools, dict):
        raise ValueError("llm.role_pools 应为角色到引用列表的映射")
    role_pools = {}
    for role, refs in pools.items():
        role = _catalog_text(role, "llm.role_pools 角色名")
        path = f"llm.role_pools.{role}"
        if role in role_pools or not isinstance(refs, list) or not refs:
            raise ValueError(f"{path} 应为唯一角色的非空模型引用列表；跟随回退链请省略该角色")
        seen = set()
        clean = []
        for ref in refs:
            if not isinstance(ref, dict) or ref.keys() != {"provider", "model"}:
                raise ValueError(f"{path} 每项必须含 provider 和 model")
            provider = _catalog_text(ref["provider"], f"{path}.provider")
            model = _catalog_text(ref["model"], f"{path}.model")
            if model not in by_name.get(provider, set()):
                raise ValueError(f"{path} 引用了未在提供商中定义的模型")
            if (provider, model) in seen:
                raise ValueError(f"{path} 含重复的提供商模型引用")
            seen.add((provider, model))
            clean.append({"provider": provider, "model": model})
        role_pools[role] = clean
    if "chat" not in role_pools:
        raise ValueError("llm.role_pools.chat 必须配置至少一个模型")
    return catalog, role_pools


@dataclass
class LLMConfig:
    """OpenAI 兼容接口配置。

    三层写法：``providers`` 定义独立端点及其模型，``role_pools`` 的每项
    ``{provider, model}`` 选择同一提供商里的上游模型。旧的角色表仍兼容：

    - ``models``：可扩展映射 ``{角色: 模型名}``，例如 ``fast: 小模型``；
      值也可以写成按优先级排的模型名列表（模型池），例如
      ``chat: [主模型, 备模型]``；
    - ``chat_model`` / ``extract_model`` / ``consolidate_model``：旧字段。

    解析顺序是「精确角色 → 回退链 → chat → 默认模型」；``models`` 优先于
    旧字段。旧配置不写 ``models`` 时行为与以前完全一致。

    模型池策略由 ``model_strategy``（全局默认）与 ``model_strategies``
    （每角色覆盖）决定，见 :data:`MODEL_STRATEGIES`。列表里只有一个模型时
    三种策略完全等价。
    """

    base_url: str = "https://api.openai.com/v1"
    api_key: str = field(default="", repr=False)
    chat_model: str = DEFAULT_CHAT_MODEL
    extract_model: str | None = None
    consolidate_model: str | None = None
    # 分寸审查（gate）用的模型；留空跟随 chat
    gate_model: str | None = None
    # 全局温度供 summary/fast 等非聊天角色使用；chat 温度留空时沿用它。
    temperature: float = 0.8
    chat_temperature: float | None = None
    # 聊天单独的轻度重复惩罚；其它角色不默认带此参数。
    chat_frequency_penalty: float = 0.3
    timeout: float = 60.0
    max_retries: int = 2
    # 模型失败冷却基础秒数（5xx/网络档）；429 为 5/3 倍、超时 10/3 倍、
    # 403 额度类 10 倍，连续失败翻倍、封顶 20 倍。0 关闭冷却。
    cooldown_seconds: float = 180.0
    # 角色 → 模型名（单个字符串）或按优先级排的模型名列表（模型池）。
    # 放在末尾是为了不改变旧字段的位置参数顺序。
    models: dict[str, str | list[str]] = field(default_factory=dict)
    # 全局默认策略；每角色可用 ``model_strategies`` 覆盖
    model_strategy: str = DEFAULT_MODEL_STRATEGY
    model_strategies: dict[str, str] = field(default_factory=dict)
    providers: list[dict[str, Any]] | None = field(default=None, repr=False)
    role_pools: dict[str, list[dict[str, str]]] | None = None
    # 按任务类型的每日预算闸；见 rubenbot/llm_budget.py
    budget: LLMBudgetConfig = field(default_factory=LLMBudgetConfig)

    def __post_init__(self) -> None:
        """归一化模型池与策略：模型名去空白、去重、空列表视为未配置。

        未知策略在加载配置时不报错（保持旧的宽松加载），回落到默认策略并
        记 warning；WebUI 提交走严格校验，不会写进文件。
        """
        self.budget = LLMBudgetConfig.parse(self.budget)

        raw = self.models if isinstance(self.models, dict) else {}
        cleaned: dict[str, str | list[str]] = {}
        for key, value in raw.items():
            name = str(key).strip()
            if not name or value is None:
                continue
            models = _normalize_models(value)
            if not models:
                # 空列表、全是空名字的列表在文件里写错了：忽略这个角色并说清楚，
                # 不让它悄悄变成「跟随回退链」还不留痕迹
                if value not in ("", [], ()):
                    logger.warning("角色 %s 的模型列表为空或模型名为空，已忽略：%r", name, value)
                continue
            cleaned[name] = models[0] if len(models) == 1 else models
        self.models = cleaned

        strategy = str(self.model_strategy or "").strip().lower()
        if strategy not in MODEL_STRATEGIES:
            if strategy:
                logger.warning("未知的模型池策略 %r，回落到 %s", self.model_strategy, DEFAULT_MODEL_STRATEGY)
            strategy = DEFAULT_MODEL_STRATEGY
        self.model_strategy = strategy

        raw_strategies = self.model_strategies if isinstance(self.model_strategies, dict) else {}
        strategies: dict[str, str] = {}
        for key, value in raw_strategies.items():
            role = str(key).strip()
            if not role or value is None:
                continue
            name = str(value).strip().lower()
            if not name:
                continue
            if name not in MODEL_STRATEGIES:
                logger.warning("角色 %s 的模型池策略 %r 未知，已忽略", role, value)
                continue
            strategies[role] = name
        self.model_strategies = strategies

        if self.providers is not None or self.role_pools is not None:
            self.providers, self.role_pools = _parse_catalog(self.providers, self.role_pools)
            # 旧模块只读模型名（如视觉开关）；连接实际永远按完整引用选择。
            self.models = {}
            for role, refs in self.role_pools.items():
                names = [ref["model"] for ref in refs]
                self.models[role] = names[0] if len(names) == 1 else names
            first = self.targets_for("chat")[0]
            self.chat_model, self.base_url, self.api_key = first.model, first.base_url, first.api_key

    def _explicit_models(self, role: str) -> list[str] | None:
        """只看这个角色自己配没配，不沿着回退链走。"""
        mapped = self.models.get(role)
        if mapped:
            return [mapped] if isinstance(mapped, str) else list(mapped)
        # 旧字段：保持完全兼容
        if role == "extract":
            value = self.extract_model
        elif role == "consolidate":
            value = self.consolidate_model
        elif role == "gate":
            value = self.gate_model
        elif role == "chat":
            value = self.chat_model
        else:
            value = None
        return [value] if value else None

    def catalog_view(self) -> tuple[list[dict], dict[str, list[dict]]]:
        """导出可独立编辑的三层结构（含凭据，不能直接发给前端）。旧配置只在内存迁移。"""
        if self.providers is not None:
            return deepcopy(self.providers), deepcopy(self.role_pools)
        pools = {}
        names = {}
        for role in dict.fromkeys((*MODEL_ROLES, *self.models)):
            models = self._explicit_models(role) or ([DEFAULT_CHAT_MODEL] if role == "chat" else [])
            if models:
                pools[role] = [{"provider": "default", "model": m} for m in models]
                names.update(dict.fromkeys(models))
        return [{"name": "default", "base_url": self.base_url, "api_key": self.api_key,
                 "models": list(names)}], pools

    def targets_for(self, role: str = "chat") -> list[ModelTarget]:
        """解析回退链上的第一个完整池；同名但属于不同端点的模型不合并。"""
        name = _role_name(role)
        roles = (name, *ROLE_FALLBACKS.get(name, ("chat",)))
        if self.role_pools is not None:
            providers = {p["name"]: p for p in self.providers}
            refs = next(self.role_pools[r] for r in roles if r in self.role_pools)
            return [ModelTarget(ref["provider"], ref["model"], providers[ref["provider"]]["base_url"],
                                providers[ref["provider"]]["api_key"]) for ref in refs]
        for r in roles:
            explicit = self._explicit_models(r)
            if explicit:
                return [ModelTarget("default", model, self.base_url, self.api_key) for model in explicit]
        return [ModelTarget("default", DEFAULT_CHAT_MODEL, self.base_url, self.api_key)]

    def model_for(self, role: str = "chat") -> str:
        """供旧调用方读取首选上游模型名。"""
        return self.targets_for(role)[0].model

    def models_for(self, role: str = "chat") -> list[str]:
        """供旧调用方读取模型名；实际请求使用 targets_for 保留提供商。"""
        return [target.model for target in self.targets_for(role)]

    def strategy_for(self, role: str = "chat") -> str:
        """这个角色该用哪种模型池策略：每角色覆盖优先，否则全局默认。"""
        return self.model_strategies.get(_role_name(role), self.model_strategy)


def _role_name(role: str | None) -> str:
    return str(role or "chat").strip() or "chat"


def _normalize_models(value: Any) -> list[str]:
    """把配置里的模型名/模型列表归一化成去重后的非空字符串列表。"""
    if value is None or isinstance(value, bool):
        return []
    items = value if isinstance(value, (list, tuple)) else [value]
    result: list[str] = []
    for item in items:
        if item is None or isinstance(item, bool):
            continue
        text = str(item).strip()
        if text and text not in result:
            result.append(text)
    return result


@dataclass
class RollingSummaryConfig:
    """会话滚动摘要参数（按会话压缩早期对话历史）。

    - ``enabled``：总开关；关闭时既不生成摘要，也不用摘要拼上下文。
    - ``trigger_after``：covered_until 之后未摘要的原文消息达到多少条触发一次压缩。
    - ``keep_recent``：始终保留在上下文里的最新原文条数，不参与压缩。
    - ``max_chars``：摘要总长上限；更新时要求模型在上限内取舍，代码兜底截断。
    """

    enabled: bool = True
    trigger_after: int = 60
    keep_recent: int = 30
    max_chars: int = 800


@dataclass
class GroupProfileConfig:
    """群定位：手写群备注 + 后台自归纳的群定位总结。

    只影响注入与后台维护，不参与收消息/裁定/生成三步的 LLM 调用。

    - ``enabled``：自归纳总开关；关闭后只在后台不再更新自归纳，手写备注照常注入。
    - ``update_interval_hours``：同一群距上次归纳超过这么久，后台任务才会重新归纳。
    - ``min_messages``：水位之后的新群消息达到多少条才值得再归纳一次。
    - ``max_chars``：自归纳定位的总长上限；超长由代码兜底截断，注入时也按它截。
    """

    enabled: bool = True
    update_interval_hours: float = 24.0
    min_messages: int = 50
    max_chars: int = 300
    # 后台任务单次最多喂给模型的原文条数（群积压多时分批，水位只推进到实际归纳的那条）
    max_batch_messages: int = 200


@dataclass
class MemoryConfig:
    """记忆层参数。"""

    extract_every_n: int = 30
    extract_silence_seconds: int = 300
    extract_min_pending: int = 4
    extract_window: int = 80
    inject_limit: int = 20
    dedupe_threshold: float = 0.8
    consolidate_new_threshold: int = 50
    consolidate_interval_hours: float = 24.0
    consolidate_max_memories: int = 150
    # 每轮归纳最多移除的比例，以及至少允许的条数
    consolidate_remove_ratio: float = 0.2
    consolidate_remove_min: int = 4
    raw_keep_per_chat: int = 500

    # ---- 记忆 v2（画像 / 时间线 / 自我）----
    # 画像提炼：新增事件+事实达到阈值、或距上次提炼超过间隔时触发
    distill_new_threshold: int = 20
    distill_interval_hours: float = 24.0
    distill_max_events: int = 120
    distill_max_facts: int = 80
    # 近况（status）过期时间由模型估计天数，代码夹到这个区间
    status_expiry_min_days: int = 1
    status_expiry_max_days: int = 90
    # 时间线压缩：7 天前按人按周压成 digest；90 天前只留高显著度
    timeline_compress_after_days: float = 7.0
    timeline_prune_after_days: float = 90.0
    timeline_prune_keep_salience: float = 0.7
    # bot 自己发的每条消息记进自我时间线的截断长度
    self_event_max_chars: int = 120

    # ---- 记忆 v2 读取侧（索引 / 预拉取 / 跨会话 / 分寸审查）----
    # 群成员索引：只收近 N 天在本群活跃过的人，最多多少人，缓存多久失效
    index_active_days: float = 30.0
    index_max_members: int = 40
    index_ttl_seconds: float = 600.0
    # 索引里「一句话身份」的截断长度
    index_identity_chars: int = 40
    # 一轮里最多拉几个被提及者的核心画像
    mentioned_max_people: int = 3
    # 说话人核心画像的最大字符数（画像核心不参与预算裁剪）
    profile_inject_max_chars: int = 600
    # 本轮记忆注入的总 token 预算；超了先砍事实、再砍时间线，画像核心不动
    inject_budget_tokens: int = 1200
    # 每个被提及者最多带几条相关时间线片段
    timeline_hit_limit: int = 6
    # 「最近发生的事」回看的小时数与整段字符预算；任一个为 0 即省略这层
    timeline_recent_hours: float = 24.0
    timeline_max_chars: int = 1800
    # 私聊跨会话摘要回看的小时数
    cross_session_hours: float = 24.0
    # 自我注入：回看本会话里 bot 自己最近说过/做过的事
    self_inject_hours: float = 24.0
    self_inject_limit: int = 3
    # 分寸审查：模型裁定的置信度阈值，低于它不放行
    gate_confidence_threshold: float = 0.6
    # 高敏感跨场合项是否顺带进待问队列
    gate_ask_high_sensitivity: bool = True
    # recall 工具循环（模型支持 OpenAI 工具调用时生效）
    recall_tool_enabled: bool = True
    recall_tool_max_rounds: int = 2
    # FTS 全文索引召回：fts_enabled 正式走 FTS 候选；只开 fts_shadow 时
    # 旧路径出结果、FTS 双跑记对比日志。两者都关则只维护索引不查。
    # 索引是派生数据，不改存储与保留策略（遗忘口径不变）。
    fts_enabled: bool = False
    fts_shadow: bool = True

    # ---- 会话滚动摘要（只压缩本会话的对话历史，与跨会话记忆无关）----
    rolling_summary: RollingSummaryConfig = field(default_factory=RollingSummaryConfig)

    # ---- 群定位（手写群备注 + 自归纳群定位，后台更新，默认开）----
    group_profile: GroupProfileConfig = field(default_factory=GroupProfileConfig)


@dataclass
class PrivacyConfig:
    """跨场合隐私审查；默认不启用，拒绝有歧义的开关值。"""

    enabled: bool = False

    @classmethod
    def parse(cls, raw: Any) -> "PrivacyConfig":
        if not isinstance(raw, dict):
            raise ValueError("privacy: 应为对象")
        enabled = raw.get("enabled", False)
        if not isinstance(enabled, bool):
            raise ValueError("privacy.enabled: 应为布尔值")
        return cls(enabled=enabled)


@dataclass
class ChatConfig:
    """对话与发送参数。"""

    history_size: int = 30
    # 发送前是否移除括号里的动作描写（如「（笑）」）；默认关闭
    strip_action_parens: bool = False
    bot_name: str = "Ruben"
    history_ttl_hours: float = 12.0
    # 入站去重：同一平台消息 id 在这个时间窗内重复到达则丢弃；0 表示不去重
    dedupe_ttl_seconds: float = 300.0


@dataclass
class AttentionConfig:
    """群聊消息送去评估的概率，不是最终回复概率。"""

    talk_value: float = 0.75
    engaged_window_seconds: float = 120.0

    def __post_init__(self) -> None:
        for key, maximum in (("talk_value", 1.0), ("engaged_window_seconds", math.inf)):
            raw = getattr(self, key)
            default = getattr(type(self), key)
            value = default if isinstance(raw, bool) else _as_float(raw, default)
            setattr(self, key, min(maximum, max(0.0, value)) if math.isfinite(value) else default)


@dataclass
class ReplyConfig:
    """回复形态：一次回复拆成几段、段与段之间停多久。

    生成端被要求用换行分隔 1~3 段短句，发送端按这里的规则断句并逐段发出。
    打字延迟只作用于第二段起，第一段立即发；按下一段的非空白字数估算，
    再截到上下限，量级克制。
    """

    # 一条回复最多发成几段（超出部分并回最后一段，避免刷屏）
    max_segments: int = 3
    # 段间打字延迟开关；关掉后所有段落连发，行为与拆分前一致
    segment_delay_enabled: bool = True
    # 每字毫秒数：下一段有多少个非空白字符就等多少毫秒
    segment_delay_per_char_ms: float = 130.0
    # 单次段间停顿的上下限（毫秒）：太短没有停顿感，太长拖慢整条回复
    segment_delay_min_ms: float = 1500.0
    segment_delay_max_ms: float = 4000.0

    def __post_init__(self) -> None:
        """把配置里的字符串/非法值收敛成安全数值。"""
        self.max_segments = max(1, _as_int(self.max_segments, 3, minimum=1))
        self.segment_delay_enabled = self.segment_delay_enabled is not False
        self.segment_delay_per_char_ms = max(
            0.0, _as_float(self.segment_delay_per_char_ms, 130.0)
        )
        self.segment_delay_min_ms = max(0.0, _as_float(self.segment_delay_min_ms, 1500.0))
        self.segment_delay_max_ms = max(0.0, _as_float(self.segment_delay_max_ms, 4000.0))


@dataclass
class ReminderConfig:
    """提醒工具（``set_reminder``）参数。

    提醒只回应用户明确请求：模型在对话里自己决定调工具，核心不开任何
    自动提醒。每会话待执行提醒有上限，防止模型被反复要求时无限堆积。
    """

    enabled: bool = True
    # 每个会话（platform:chat_id）最多同时挂多少个待执行提醒
    max_pending_per_chat: int = 5
    # 单条提醒最多延迟多久（分钟）；超过的请求直接拒绝，避免误设远期任务
    max_delay_minutes: int = 60 * 24 * 30
    # 提醒正文的截断长度
    max_text_chars: int = 200


@dataclass
class ProactiveConfig:
    """冷场开口（主动触达）参数。默认关闭，宁可漏、不可扰。

    ``base`` / ``threshold`` 是「主动开口」场景的意愿评分参数：基础分给得
    很低、阈值附近有随机扰动，所以大多数时候评估不通过就不开口。``relevance``
    加分来自群聊最近消息与记忆的检索命中（有话题积累才更容易开口）。
    """

    enabled: bool = False
    # 群里安静多久才考虑开口（小时）
    idle_hours: float = 6.0
    # 安静时段，默认深夜到早上不开口；格式为 HH:MM-HH:MM
    quiet_hours: list[str] = field(default_factory=lambda: ["23:00-08:00"])
    # 每群每日最多主动开口几次
    daily_limit: int = 1
    # 一次评估不开口后，隔多久再评估（分钟），避免每 10 秒都花一次生成
    cooldown_minutes: float = 60.0
    # 意愿评分（主动开口场景）
    base: float = 0.08
    threshold: float = 0.15
    threshold_noise: float = 0.10
    threshold_noise_band: float = 0.12
    relevance_bonus: float = 0.10
    relevance_scale: float = 8.0


@dataclass
class DecisionConfig:
    """合批与开口护栏参数（见 SPEC「回复决策」）。"""

    # 消息合并窗口：群聊静默 2.5 秒；硬触发走短窗口，0 表示立即处理
    merge_window_seconds: float = 2.5
    hard_merge_window_seconds: float = 1.0
    # 整批上限：从首条消息算起最多等这么久就放出；0 表示不设上限
    batch_max_seconds: float = 10.0
    # @/回复 bot 的批次截止时间不晚于「首条 + urgent_seconds」；0 表示不启用
    urgent_seconds: float = 2.0
    # 叫到这些名字/别名视为硬触发；为空时使用 chat.bot_name
    aliases: list[str] = field(default_factory=list)

    # 名单按发送者账号精确匹配；空列表关闭。疲劳参数任一为 0 时不启用刹车。
    muted_senders: list[str] = field(default_factory=lambda: ["4012701880"])
    fatigue_window_seconds: float = 3600.0
    fatigue_reply_limit: int = 2
    fatigue_cooldown_seconds: float = 1800.0

    # 两次开口之间的最小间隔（普通消息；硬触发不受影响）
    min_reply_interval_seconds: float = 20.0
    # 活人感节奏闸门：普通消息在不应期内直接不触发；窗口内主动发言封顶
    refractory_enabled: bool = True
    refractory_seconds: float = 45.0
    proactive_window_enabled: bool = True
    proactive_window_seconds: float = 300.0
    proactive_window_limit: int = 3
    # 模型输出该标记时静默丢弃
    veto_marker: str = "[不回复]"


@dataclass
class EmotionConfig:
    """情绪与好感度参数（确定性规则，全部幅度集中在这里）。

    设计原则见 SPEC「情绪与好感度」：状态变化只由代码按规则计算，模型
    不参与打分；变化写 ``affinity_log`` 可追溯；生成侧只注入一句状态描述。
    """

    # 总开关：关掉后不记录、不注入，行为回到没有这套系统之前
    enabled: bool = True

    # ---- 好感度 ----
    affinity_baseline: float = 50.0
    affinity_min: float = 0.0
    affinity_max: float = 100.0
    # 与 bot 对话一轮的加分，以及每人每日（本地时间）累计上限
    chat_delta: float = 0.2
    chat_daily_cap: float = 2.0
    # 被夸/感谢、被骂/恶语（都要先确认是在对 bot 说）
    praise_delta: float = 1.0
    insult_delta: float = -2.0
    # 每周向基线回归的比例（惰性计算，见 EmotionEngine.current_affinity）
    decay_weekly: float = 0.05

    # ---- 情绪：事件 → 状态 ----
    praise_mood: str = "开心"
    praise_intensity: float = 0.6
    insult_mood: str = "委屈"
    insult_intensity: float = 0.6
    # 群里热闹且 bot 参与多 → 兴奋
    excitement_mood: str = "兴奋"
    excitement_intensity: float = 0.4
    excitement_window_seconds: float = 600.0
    excitement_min_messages: int = 6
    excitement_min_bot_messages: int = 2
    # 长时间没人理 → 无聊
    boredom_mood: str = "无聊"
    boredom_intensity: float = 0.3
    boredom_after_seconds: float = 3 * 3600.0
    # 情绪强度向平静衰减的半衰期
    half_life_seconds: float = 3600.0
    # 强度低于这个值就视为平静（不再注入）
    min_intensity: float = 0.05


@dataclass
class PlannerConfig:
    """策划步使用的身份话题触发条件。"""

    # identity.md 的触发词：最近若干条消息任一命中就注入身份处理
    identity_triggers: list[str] = field(
        default_factory=lambda: list(DEFAULT_IDENTITY_TRIGGERS)
    )
    # 「最近若干条」里看多少条消息
    identity_window: int = 6


# 联网搜索支持的渠道；顺序只影响默认尝试顺序，不代表优先级
SEARCH_PROVIDERS: tuple[str, ...] = ("tavily", "deepseek", "bing")
# 免密钥的抓取型渠道：排在 order 里即可用，不需要 api_key
KEYLESS_SEARCH_PROVIDERS: frozenset[str] = frozenset({"bing"})
# 用户拍板：Tavily 当主力、DeepSeek 当备胎；bing 不排进默认链，按需自行加
DEFAULT_SEARCH_ORDER: tuple[str, ...] = ("tavily", "deepseek")


@dataclass
class SearchChannelConfig:
    """单个搜索渠道的配置；目前只有密钥（免 key 渠道不用填）。"""

    api_key: str = ""

    def __post_init__(self) -> None:
        self.api_key = str(self.api_key or "").strip()

    @property
    def configured(self) -> bool:
        return bool(self.api_key)


def _normalize_order(raw: object) -> list[str]:
    """把 ``order`` 归一化成已知渠道名的列表。

    接受列表或逗号分隔字符串；未知渠道名忽略并打一行日志，重复项去重。
    一个都不剩时回落到默认顺序（缺省语义），不让配置写错就搜不了。
    """
    if isinstance(raw, str):
        items: list[object] = raw.split(",")
    elif isinstance(raw, (list, tuple, set)):
        items = list(raw)
    else:
        items = []
    order: list[str] = []
    for item in items:
        name = str(item or "").strip().lower()
        if not name:
            continue
        if name not in SEARCH_PROVIDERS:
            logger.warning("未知的搜索渠道 %r，已忽略", name)
            continue
        if name not in order:
            order.append(name)
    return order or list(DEFAULT_SEARCH_ORDER)


@dataclass
class SearchConfig:
    """联网搜索（LLM 工具 ``web_search``）的配置。

    搜索渠道改成**有序回退链**：``order`` 里的渠道按顺序尝试，没配 key 的
    自动跳过，抛错/超时/空结果就顺延下一个，第一个有结果的胜出。渠道目前
    有 ``tavily`` 、``deepseek`` 与免 key 的抓取型 ``bing``，前两家各自在
    ``tavily.api_key`` / ``deepseek.api_key`` 配密钥；支持 ``${ENV_VAR}``
    （加载时已统一展开）。整条链一个可用渠道都没有时工具不注册，模型看不见它。
    """

    order: list[str] = field(default_factory=lambda: list(DEFAULT_SEARCH_ORDER))
    tavily: SearchChannelConfig = field(default_factory=SearchChannelConfig)
    deepseek: SearchChannelConfig = field(default_factory=SearchChannelConfig)
    # 免 key 渠道当前用不到密钥；保留字段只为让配置结构统一
    bing: SearchChannelConfig = field(default_factory=SearchChannelConfig)
    timeout_seconds: float = 10.0
    # 每个会话两次真实搜索之间的冷却；整条链共用，冷却内不发任何请求
    cooldown_seconds: float = 30.0

    def __post_init__(self) -> None:
        self.order = _normalize_order(self.order)
        for name in SEARCH_PROVIDERS:
            value = getattr(self, name)
            if isinstance(value, dict):
                value = SearchChannelConfig(**{k: v for k, v in value.items() if _has(SearchChannelConfig, k)})
            elif not isinstance(value, SearchChannelConfig):
                value = SearchChannelConfig()
            setattr(self, name, value)
        self.timeout_seconds = max(0.1, _as_float(self.timeout_seconds, 10.0))
        self.cooldown_seconds = max(0.0, _as_float(self.cooldown_seconds, 30.0))

    def channel(self, name: str) -> SearchChannelConfig:
        """按渠道名取配置；未知渠道返回空配置（调用方应先过滤）。"""
        value = getattr(self, name, None)
        return value if isinstance(value, SearchChannelConfig) else SearchChannelConfig()

    @property
    def configured(self) -> bool:
        """链上至少有一个可用渠道：配了 key，或本身免 key（bing）。"""
        return any(
            name in KEYLESS_SEARCH_PROVIDERS or self.channel(name).configured
            for name in self.order
        )


# 语音转写（STT）与语音合成（TTS）的可选后端
# qq_native 走 SnowLuma 的 fetch_ptt_text（QQ 官方转写），仅该适配器可用
STT_PROVIDERS: tuple[str, ...] = ("qq_native", "siliconflow", "openai_compatible")
TTS_PROVIDERS: tuple[str, ...] = ("custom", "siliconflow")
# tts_mode：off 从不发语音；reply_voice 对方发语音时用语音回；
# on_request 在 reply_voice 基础上，被明确要求用语音说时也发
TTS_MODES: tuple[str, ...] = ("off", "reply_voice", "on_request")


@dataclass
class VoiceConfig:
    """语音双向：入站语音条转写（STT）与出站语音回复（TTS）。

    STT 没配任何可用后端时语音消息只记 ``[语音]`` 占位，不发起任何请求。
    ``qq_native`` 走 SnowLuma 的 ``fetch_ptt_text``（QQ 官方转写），只对
    SnowLuma 来源生效；失败/空文本时按 :attr:`stt_providers` 的顺序顺延到
    下一个已配置的 HTTP 后端，全失败才留占位。

    TTS 默认 ``off``；``custom``（默认后端）是任意 OpenAI 兼容的
    ``/audio/speech`` 接口，缺 base_url 或 model 视为未配置，降级发文字。
    """

    # ---- STT ----
    stt_provider: str = "siliconflow"
    stt_api_key: str = ""
    # openai_compatible 用：任意 OpenAI 兼容接口的 base_url（如 https://host/v1）
    stt_base_url: str = ""
    stt_model: str = "FunAudioLLM/SenseVoiceSmall"
    stt_timeout_seconds: float = 30.0
    # 单条音频上限：超过任一上限就不转写，正文只留 [语音] 占位
    stt_max_seconds: float = 60.0
    stt_max_bytes: int = 5 * 1024 * 1024

    # ---- TTS ----
    tts_mode: str = "off"
    tts_provider: str = "custom"
    # custom：OpenAI 兼容 /audio/speech 的 base_url（如 https://host/v1）；
    # siliconflow：固定官方地址，用 tts_siliconflow_voice 选音色
    tts_base_url: str = ""
    tts_voice: str = ""
    tts_model: str = ""
    tts_siliconflow_voice: str = "FunAudioLLM/CosyVoice2-0.5B:alex"
    # 留空时 siliconflow TTS 复用 stt_api_key（同一账号）
    tts_api_key: str = ""
    # 正文超过这么多字就不合成语音（太长没人听），照常发文字
    tts_max_chars: int = 60
    tts_timeout_seconds: float = 30.0

    def __post_init__(self) -> None:
        provider = str(self.stt_provider or "").strip().lower()
        self.stt_provider = provider if provider in STT_PROVIDERS else "siliconflow"
        tts_provider = str(self.tts_provider or "").strip().lower()
        self.tts_provider = tts_provider if tts_provider in TTS_PROVIDERS else "custom"
        mode = str(self.tts_mode or "").strip().lower()
        self.tts_mode = mode if mode in TTS_MODES else "off"
        for key in (
            "stt_api_key",
            "stt_base_url",
            "stt_model",
            "tts_api_key",
            "tts_base_url",
            "tts_voice",
            "tts_model",
            "tts_siliconflow_voice",
        ):
            setattr(self, key, str(getattr(self, key) or "").strip())
        self.stt_timeout_seconds = max(0.1, _as_float(self.stt_timeout_seconds, 30.0))
        self.tts_timeout_seconds = max(0.1, _as_float(self.tts_timeout_seconds, 30.0))
        self.stt_max_seconds = max(0.0, _as_float(self.stt_max_seconds, 60.0))
        self.stt_max_bytes = max(0, _as_int(self.stt_max_bytes, 5 * 1024 * 1024))
        self.tts_max_chars = max(1, _as_int(self.tts_max_chars, 60))

    @property
    def stt_providers(self) -> tuple[str, ...]:
        """转写尝试顺序：首选后端在前，后面是其余已配置的 HTTP 后端。

        ``qq_native`` 不是通用后端，只有被选为首选时才进链；siliconflow 看
        ``stt_api_key``，openai_compatible 看 ``stt_base_url``，没配的跳过。
        配错/没配时返回空元组，调用方直接留 ``[语音]`` 占位。
        """
        order: list[str] = []
        for name in (self.stt_provider, "siliconflow", "openai_compatible", "qq_native"):
            if name in order:
                continue
            if name == "qq_native":
                if self.stt_provider != "qq_native":
                    continue
            elif name == "siliconflow":
                if not self.stt_api_key:
                    continue
            elif name == "openai_compatible":
                if not self.stt_base_url:
                    continue
            order.append(name)
        return tuple(order)

    @property
    def stt_configured(self) -> bool:
        """STT 是否可用：链上至少有一个后端（qq_native 只要求被选中）。"""
        return bool(self.stt_providers)

    @property
    def tts_enabled(self) -> bool:
        return self.tts_mode != "off"

    @property
    def tts_configured(self) -> bool:
        """TTS 是否可用：custom 要 base_url + model，siliconflow 要有 key。"""
        if not self.tts_enabled:
            return False
        if self.tts_provider == "siliconflow":
            return bool(self.tts_api_key or self.stt_api_key)
        return bool(self.tts_base_url and self.tts_model)


@dataclass
class StickerConfig:
    """表情包行为与表情库位置。

    ``enabled`` 是总开关，默认关闭以保持升级后的零动作行为；只有打开后，
    ``collect`` 才会收集群聊表情，回复后才会按概率补发表情。

    描述生成与语义检索都是「配了就启用」：视觉模型看 ``llm.models.vision``，
    向量通道看这里的 ``embedding_*``；都没配时行为与旧版等价（标签匹配）。
    """

    enabled: bool = False
    collect: bool = False
    # 默认只收真表情（mface/贴纸/[动画表情]）；普通照片、截图被误收时
    # 只属于噪声，打开这个开关才让它们进库（仍标记为 photo，不参与选图）。
    collect_photos: bool = False
    send_probability: float = 0.15
    cooldown_seconds: float = 300.0
    # 接梗/短附和时，只发一张表情包的概率；不满足条件时回落文字。
    nonverbal_probability: float = 0.30
    dir: str = "data/stickers"
    # 单张表情图片的收集上限（字节）；超过或格式识别不了就不收本体
    max_file_bytes: int = 8 * 1024 * 1024
    # ---- 识图时序（入库描述与裁定等待；与表情开关无关，始终生效）----
    # 触发消息本身含图时，裁定最多等这么久（每张图从自己入库时算起）等描述落库。
    # 2026-12-16 线上实测视觉描述成功耗时 24–34 秒（旧默认 15 秒大半等不到，
    # bot 按「没图」回复）：群聊默认 20 秒保持克制，私聊图就是话头本身，
    # 单独放宽到 45 秒；等满仍无描述按缺失裁定，后台继续回写。
    vision_wait_seconds: float = 20.0
    vision_wait_private_seconds: float = 45.0
    # 图片字节拉取失败后的重试次数与退避（QQ 媒体链接偶发拉不下来）。
    vision_fetch_retries: int = 1
    vision_fetch_backoff_seconds: float = 0.4
    # 送视觉模型前按需下采样：长边上限（像素，0 表示不压缩）与 JPEG 质量。
    # Pillow 是正式依赖、优先使用；不可用时退系统 ffmpeg，再不行按原图送。
    vision_image_max_side: int = 1024
    vision_image_quality: int = 80
    # 描述 embedding 检索（OpenAI 兼容 /embeddings）。base_url 与 model
    # 都填了才启用；没有时直接走 fast 角色文本选择。
    embedding_base_url: str = ""
    embedding_model: str = ""
    embedding_api_key: str = ""
    embedding_threshold: float = 0.3
    embedding_refresh_seconds: float = 21600.0

    def __post_init__(self) -> None:
        self.enabled = self.enabled is True
        self.collect = self.collect is True
        self.collect_photos = self.collect_photos is True
        if isinstance(self.send_probability, bool) or not isinstance(self.send_probability, (int, float)):
            self.send_probability = 0.15
        self.send_probability = min(1.0, max(0.0, float(self.send_probability)))
        if isinstance(self.nonverbal_probability, bool) or not isinstance(self.nonverbal_probability, (int, float)):
            self.nonverbal_probability = 0.30
        self.nonverbal_probability = min(1.0, max(0.0, float(self.nonverbal_probability)))
        if isinstance(self.cooldown_seconds, bool) or not isinstance(self.cooldown_seconds, (int, float)):
            self.cooldown_seconds = 300.0
        self.cooldown_seconds = max(0.0, float(self.cooldown_seconds))
        self.dir = str(self.dir or "").strip() or "data/stickers"
        if isinstance(self.max_file_bytes, bool) or not isinstance(self.max_file_bytes, (int, float)) or self.max_file_bytes <= 0:
            self.max_file_bytes = 8 * 1024 * 1024
        self.max_file_bytes = int(self.max_file_bytes)
        if isinstance(self.vision_wait_seconds, bool) or not isinstance(self.vision_wait_seconds, (int, float)):
            self.vision_wait_seconds = 20.0
        self.vision_wait_seconds = max(0.0, float(self.vision_wait_seconds))
        if isinstance(self.vision_wait_private_seconds, bool) or not isinstance(
            self.vision_wait_private_seconds, (int, float)
        ):
            self.vision_wait_private_seconds = 45.0
        self.vision_wait_private_seconds = max(0.0, float(self.vision_wait_private_seconds))
        if isinstance(self.vision_fetch_retries, bool) or not isinstance(self.vision_fetch_retries, int):
            self.vision_fetch_retries = 1
        self.vision_fetch_retries = min(3, max(0, self.vision_fetch_retries))
        if isinstance(self.vision_fetch_backoff_seconds, bool) or not isinstance(
            self.vision_fetch_backoff_seconds, (int, float)
        ):
            self.vision_fetch_backoff_seconds = 0.4
        self.vision_fetch_backoff_seconds = min(5.0, max(0.0, float(self.vision_fetch_backoff_seconds)))
        if isinstance(self.vision_image_max_side, bool) or not isinstance(self.vision_image_max_side, (int, float)):
            self.vision_image_max_side = 1024
        self.vision_image_max_side = max(0, int(self.vision_image_max_side))
        if isinstance(self.vision_image_quality, bool) or not isinstance(self.vision_image_quality, (int, float)):
            self.vision_image_quality = 80
        self.vision_image_quality = min(95, max(30, int(self.vision_image_quality)))
        self.embedding_base_url = str(self.embedding_base_url or "").strip()
        self.embedding_model = str(self.embedding_model or "").strip()
        self.embedding_api_key = str(self.embedding_api_key or "").strip()
        if isinstance(self.embedding_threshold, bool) or not isinstance(self.embedding_threshold, (int, float)):
            self.embedding_threshold = 0.3
        self.embedding_threshold = min(1.0, max(-1.0, float(self.embedding_threshold)))
        if isinstance(self.embedding_refresh_seconds, bool) or not isinstance(self.embedding_refresh_seconds, (int, float)):
            self.embedding_refresh_seconds = 21600.0
        self.embedding_refresh_seconds = max(0.0, float(self.embedding_refresh_seconds))


@dataclass
class PluginsConfig:
    """插件目录与启停。

    插件采用**显式启用**制：``enabled`` 里没列出的插件都不会加载，
    未配置或空列表表示一个插件都不启用（默认全关）。WebUI 的插件开关
    会把选择写回这个列表。
    """

    dir: str = "plugins"
    enabled: list[str] = field(default_factory=list)
    command_prefix: str = "/"

    def __post_init__(self) -> None:
        """把 ``enabled`` 归一化成去重、去空白的字符串列表。

        兼容旧配置里写成 ``null`` 或单个字符串的写法：``None`` 按空列表
        处理（即不启用任何插件），不会意外变成「全部启用」。
        """
        raw = self.enabled
        if raw is None or raw == "":
            raw = []
        elif isinstance(raw, str):
            raw = [raw]
        cleaned: list[str] = []
        if isinstance(raw, (list, tuple, set)):
            for item in raw:
                if item is None:
                    continue
                name = str(item).strip()
                if name and name not in cleaned:
                    cleaned.append(name)
        self.enabled = cleaned


@dataclass
class MarketConfig:
    """插件市场数据源。

    ``index_url`` 指向索引仓库的 ``plugins.json``（raw 地址）；留空或拉取
    失败时回退到随框架发布的内置官方索引（即插件目录里的官方插件）。
    改动在 WebUI 侧按请求读取，无需重启。
    """

    index_url: str = ""

    def __post_init__(self) -> None:
        self.index_url = str(self.index_url or "").strip()


@dataclass
class WebUIConfig:
    """WebUI 服务配置（第二阶段）。

    默认只绑 127.0.0.1；绑到非本地地址时必须设置 ``password``，否则拒绝启动。
    口令可以用 ``${ENV_VAR}`` 从环境变量读，避免写进配置文件。
    """

    enabled: bool = True
    host: str = "127.0.0.1"
    port: int = 8765
    password: str = ""
    # 登录会话有效期（小时）
    session_hours: float = 720.0


@dataclass
class TelegramConfig:
    """``adapters.telegram`` 配置段（Telegram Bot API 长轮询）。

    ``bot_token`` 与 llm 的 api_key 一样支持 ``${ENV_VAR}``（加载时已统一展开）。
    ``allowed_chat_ids`` 为空表示不限制会话；填了则只处理这些 chat_id 的消息。
    ``offset_file`` 落盘保存 getUpdates 的 offset，重启后不重复消费；留空表示不落盘。
    """

    bot_token: str = ""
    poll_timeout: float = 30.0
    allowed_chat_ids: list[str] = field(default_factory=list)
    offset_file: str = "data/telegram_offset.json"

    @classmethod
    def from_options(cls, options: Any) -> "TelegramConfig":
        if not isinstance(options, dict):
            return cls()
        token = options.get("bot_token")
        poll_timeout = _as_float(options.get("poll_timeout"), 30.0)
        allowed = options.get("allowed_chat_ids")
        if allowed is None or allowed == "":
            allowed_ids: list[str] = []
        elif isinstance(allowed, (str, int)):
            allowed_ids = [str(allowed)]
        elif isinstance(allowed, (list, tuple, set)):
            allowed_ids = [str(item) for item in allowed if str(item) != ""]
        else:
            allowed_ids = []
        offset_file = options.get("offset_file", "data/telegram_offset.json")
        return cls(
            bot_token=str(token or "").strip(),
            poll_timeout=max(0.0, poll_timeout),
            allowed_chat_ids=allowed_ids,
            offset_file="" if offset_file is None else str(offset_file),
        )


@dataclass
class QQOfficialConfig:
    """QQ 官方机器人（q.qq.com 开放平台）配置。

    ``client_secret`` 建议写 ``${ENV_VAR}`` 从环境变量读，避免明文进仓库。
    ``sandbox`` 打开后走沙箱域名 ``sandbox.api.sgroup.qq.com``，用于提审前联调。
    """

    app_id: str = ""
    client_secret: str = ""
    sandbox: bool = False
    # 入站图片附件是否下载（转 base64 放进内部 image 段）
    download_images: bool = True

    @property
    def configured(self) -> bool:
        """app_id 与 client_secret 都填了才算可用。"""
        return bool(self.app_id and self.client_secret)

    @classmethod
    def from_options(cls, options: dict[str, Any]) -> "QQOfficialConfig":
        """从 ``adapters.qq_official`` 配置段解析；缺省/类型不对的字段回落默认值。

        ``${ENV_VAR}`` 展开在 :meth:`Config.load` 阶段已经做过，这里不用重复。
        """
        if not isinstance(options, dict):
            return cls()
        return cls(
            app_id=str(options.get("app_id") or ""),
            client_secret=str(options.get("client_secret") or ""),
            sandbox=options.get("sandbox") is True,
            download_images=options.get("download_images") is not False,
        )


def is_loopback_host(host: str) -> bool:
    """判断绑定地址是否只对本机可见。

    ``localhost``、``::1``、以及整个 127.0.0.0/8 都算本地；空字符串按本地处理。
    """
    value = (host or "").strip()
    if value in {"", "localhost"}:
        return True
    try:
        return ipaddress.ip_address(value).is_loopback
    except ValueError:
        return False


@dataclass
class GatewayConfig:
    """通用适配器网关 + 事件通道（感知与行动）的配置。

    默认全关：网关不开时模型看不见 ``adapter_actions`` / ``adapter_call``，
    事件通道也只在 ``judge_events`` 打开时才做快判（落库照常进行，便于观察）。
    ``quiet_hours`` 与 ``proactive.quiet_hours`` 同格式：``HH:MM-HH:MM``。
    """

    # 总开关：关时网关工具不注册、目录不可见
    enabled: bool = False
    # sensitive 动作额外开放的会话（platform:chat_id 或裸 chat_id）；
    # safe 动作各会话默认可用，机主私聊 sensitive 恒可（仍受 allow_sensitive）
    enabled_conversations: list[str] = field(default_factory=list)
    # 事件判断总开关（快判）；关时事件只落库
    judge_events: bool = False
    # sensitive 动作总开关：关时一律禁调（撤回特例除外）；打开也只在机主
    # 私聊与 enabled_conversations 名单会话可用，且审计标红
    allow_sensitive: bool = False
    # 安静时段：非必判事件只挂起记录，必判事件也只记录 + 挂待办
    quiet_hours: str = "23:00-08:00"
    # 每会话每天主动类动作上限
    daily_budget_per_conversation: int = 20
    # 全局每天动作上限（熔断）
    global_daily_cap: int = 200

    def __post_init__(self) -> None:
        cleaned: list[str] = []
        for item in self.enabled_conversations or []:
            name = str(item or "").strip()
            if name and name not in cleaned:
                cleaned.append(name)
        self.enabled_conversations = cleaned
        self.quiet_hours = str(self.quiet_hours or "").strip()


@dataclass
class MCPServerConfig:
    name: str = ""
    transport: str = "stdio"
    enabled: bool = True
    command: str = field(default="", repr=False)
    args: list[str] = field(default_factory=list, repr=False)
    env: dict[str, str] = field(default_factory=dict, repr=False)
    url: str = field(default="", repr=False)
    headers: dict[str, str] = field(default_factory=dict, repr=False)

    @classmethod
    def parse(cls, raw: Any, *, partial: bool = False, expand_env: bool = False) -> "MCPServerConfig":
        """严格解析单项；诊断只写字段名，不带可能含凭据的输入值。"""
        if expand_env:
            raw = _expand_env(raw)
        if not isinstance(raw, dict):
            raise ValueError("应为配置对象")
        item = cls(**{k: v for k, v in raw.items() if _has(cls, k)})
        if not isinstance(item.name, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", item.name):
            raise ValueError("name 只能包含英文字母、数字、下划线或短横线")
        if "__" in item.name or item.name.endswith("_"):
            raise ValueError("name 不能包含双下划线或以下划线结尾")
        if item.transport not in ("stdio", "http") or not isinstance(item.enabled, bool):
            raise ValueError("transport 应为 stdio/http，enabled 应为布尔值")
        if not isinstance(item.args, list) or not all(isinstance(x, str) for x in item.args):
            raise ValueError("args 应为字符串列表")
        for mapping in (item.env, item.headers):
            if not isinstance(mapping, dict) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in mapping.items()
            ):
                raise ValueError("env 和 headers 应为字符串键值表")
        if not isinstance(item.command, str) or not isinstance(item.url, str):
            raise ValueError("command 和 url 应为字符串")
        if not partial and item.enabled and item.transport == "stdio" and not item.command.strip():
            raise ValueError("stdio 需要 command")
        if not partial and item.enabled and item.transport == "http":
            try:
                parsed = urlsplit(item.url)
                valid = parsed.scheme in ("http", "https") and parsed.hostname
            except ValueError:
                valid = False
            if not valid:
                raise ValueError("http 需要含主机名的 HTTP(S) url")
        return item


@dataclass
class MCPConfig:
    servers: list[MCPServerConfig] = field(default_factory=list)
    connect_timeout: float = 10
    call_timeout: float = 30
    max_result_bytes: int = 32768
    stdio_allowed_commands: list[str] = field(default_factory=lambda: ["python", "python3", "uv", "uvx", "npx", "node"])


def _load_mcp(data: Any) -> MCPConfig:
    config = MCPConfig()
    if not isinstance(data, dict):
        return config
    if "stdio_allowed_commands" in data:
        commands = data["stdio_allowed_commands"]
        if isinstance(commands, list) and all(isinstance(name, str) and name.strip() for name in commands):
            config.stdio_allowed_commands = commands
        else:
            logger.warning("mcp.stdio_allowed_commands 应为启动器名称列表，已禁止所有 stdio 连接")
            config.stdio_allowed_commands = []
    for key in ("connect_timeout", "call_timeout", "max_result_bytes"):
        try:
            raw = data[key]
            value = float(raw)
            if isinstance(raw, bool) or not math.isfinite(value) or value <= 0:
                raise ValueError
            if key == "max_result_bytes" and (value < 32 or not value.is_integer()):
                raise ValueError
            setattr(config, key, int(value) if key == "max_result_bytes" else value)
        except KeyError:
            pass
        except (TypeError, ValueError, OverflowError):
            logger.warning("mcp.%s 无效，改用默认值", key)
    servers = data.get("servers", [])
    if not isinstance(servers, list):
        logger.warning("mcp.servers 不是列表，已跳过")
        return config
    names = set()
    for index, raw in enumerate(servers):
        try:
            item = MCPServerConfig.parse(raw)
            if item.name in names:
                raise ValueError("name 重复")
        except ValueError as exc:
            logger.warning("跳过 mcp.servers[%d]：%s", index, exc)
            continue
        names.add(item.name)
        config.servers.append(item)
    return config


COMPUTER_LIMITS = {
    "max_task_rounds": (1, 16),
    "sandbox_quota_mb": (1, 10240),
    "command_timeout_seconds": (1, 600),
    "fetch_timeout_seconds": (1, 120),
    "output_limit_bytes": (32, 1048576),
}


@dataclass
class ComputerConfig:
    """操作电脑的授权与限额；只有本地 Console 账号默认拥有真机权限。"""

    enabled: bool = False
    whitelist: list[str] = field(default_factory=lambda: ["console:console:me"])
    # 默认 8：查资料+写文件+发文件这类委托天然要 5–7 轮，4 轮会在交付前耗尽。
    max_task_rounds: int = 8
    sandbox_quota_mb: int = 100
    command_timeout_seconds: int = 60
    # 抓网页单独上限：共用命令的 60 秒会让一个死站拖满整轮，20 秒够慢站。
    fetch_timeout_seconds: int = 20
    output_limit_bytes: int = 32768

    @classmethod
    def parse(cls, raw: Any) -> "ComputerConfig":
        """安全配置严格校验；报错只写字段和约束，不带入原值。"""
        if not isinstance(raw, dict):
            raise ValueError("computer: 应为对象")
        if raw.keys() - {"enabled", "whitelist", *COMPUTER_LIMITS}:
            raise ValueError("computer: 存在未知配置项")
        if "enabled" in raw and type(raw["enabled"]) is not bool:
            raise ValueError("computer.enabled: 应为布尔值")
        if "whitelist" in raw:
            ids = raw["whitelist"]
            if not isinstance(ids, list) or not all(
                isinstance(item, str) and re.fullmatch(r"[A-Za-z0-9_-]+:[A-Za-z0-9_:.@-]+", item)
                for item in ids
            ):
                raise ValueError("computer.whitelist: 应为精确的 platform:sender_id 字符串列表，不支持变量或通配符")
        for key, (minimum, maximum) in COMPUTER_LIMITS.items():
            if key in raw and (type(raw[key]) is not int or not minimum <= raw[key] <= maximum):
                raise ValueError(f"computer.{key}: 应为 {minimum} 至 {maximum} 的整数")
        return cls(**raw)


def normalize_access_ids(value: Any) -> list[str]:
    """号码列表归一化：只接受 str/int，非空、去空白、去重。

    与 :func:`normalize_muted_senders` 同口径：YAML 里没加引号的纯数字
    账号也认。无效时抛 ValueError，由调用方决定是严格报错还是回落默认。
    """
    if not isinstance(value, list) or any(
        type(item) not in (str, int) or not str(item).strip() for item in value
    ):
        raise ValueError("应为号码的列表")
    return list(dict.fromkeys(str(item).strip() for item in value))


@dataclass
class AccessList:
    """黑/白名单里的一张表：按人（QQ 号）与按群（群号）分别列。"""

    users: list[str] = field(default_factory=list)
    groups: list[str] = field(default_factory=list)


@dataclass
class AccessConfig:
    """收消息的黑白名单：先看黑名单，再看白名单。

    - 私聊看发消息人的 QQ 号；群聊看群号，也看群里发消息人的 QQ 号。
    - 发消息的人或所在的群在 blacklist 里 → 直接忽略，不回应。
    - whitelist 任一张表非空即启用：人或群都不在里面 → 也忽略。
    - 两边都有以 blacklist 为准；两张表都空时行为与没配一样（全放行）。
    - 本地 Console 调试通道不走这张表，避免白名单把自己锁在外面。
    """

    whitelist: AccessList = field(default_factory=AccessList)
    blacklist: AccessList = field(default_factory=AccessList)

    @classmethod
    def parse(cls, raw: Any) -> "AccessConfig":
        """宽松解析：写错的表回落成空表并记 warning，不让配置问题挡住启动。"""
        if not isinstance(raw, dict):
            if raw is not None:
                logger.warning("忽略无效 access，应为对象")
            return cls()
        whitelist = cls._parse_table(raw.get("whitelist"), "access.whitelist")
        blacklist = cls._parse_table(raw.get("blacklist"), "access.blacklist")
        return cls(whitelist=whitelist, blacklist=blacklist)

    @staticmethod
    def _parse_table(raw: Any, path: str) -> AccessList:
        if not isinstance(raw, dict):
            if raw is not None:
                logger.warning("忽略无效 %s，应为对象", path)
            return AccessList()
        table = AccessList()
        for key in ("users", "groups"):
            value = raw.get(key)
            if value is None:
                continue
            try:
                setattr(table, key, normalize_access_ids(value))
            except ValueError:
                logger.warning("忽略无效 %s.%s，应为号码列表", path, key)
        return table

    def block_reason(
        self, platform: str, chat_type: str, chat_id: str, sender_id: str
    ) -> str | None:
        """这条消息是否被名单拦下；返回拦截原因或 None（放行）。"""
        if platform == "console":
            return None
        sender = str(sender_id or "").strip()
        group = str(chat_id or "").strip() if chat_type == "group" else ""
        if sender and sender in self.blacklist.users:
            return "blacklisted_user"
        if group and group in self.blacklist.groups:
            return "blacklisted_group"
        if self.whitelist.users or self.whitelist.groups:
            if sender and sender in self.whitelist.users:
                return None
            if group and group in self.whitelist.groups:
                return None
            return "not_whitelisted"
        return None


@dataclass
class Config:
    llm: LLMConfig = field(default_factory=LLMConfig)
    memory: MemoryConfig = field(default_factory=MemoryConfig)
    privacy: PrivacyConfig = field(default_factory=PrivacyConfig)
    search: SearchConfig = field(default_factory=SearchConfig)
    voice: VoiceConfig = field(default_factory=VoiceConfig)
    chat: ChatConfig = field(default_factory=ChatConfig)
    reply: ReplyConfig = field(default_factory=ReplyConfig)
    attention: AttentionConfig = field(default_factory=AttentionConfig)
    decision: DecisionConfig = field(default_factory=DecisionConfig)
    emotion: EmotionConfig = field(default_factory=EmotionConfig)
    plugins: PluginsConfig = field(default_factory=PluginsConfig)
    stickers: StickerConfig = field(default_factory=StickerConfig)
    market: MarketConfig = field(default_factory=MarketConfig)
    webui: WebUIConfig = field(default_factory=WebUIConfig)
    reminder: ReminderConfig = field(default_factory=ReminderConfig)
    proactive: ProactiveConfig = field(default_factory=ProactiveConfig)
    gateway: GatewayConfig = field(default_factory=GatewayConfig)
    mcp: MCPConfig = field(default_factory=MCPConfig)
    computer: ComputerConfig = field(default_factory=ComputerConfig)
    # 收消息的黑白名单：按 QQ 号 / 群号过滤，见 AccessConfig
    access: AccessConfig = field(default_factory=AccessConfig)
    # 链接理解（core 感知层）：任何 http(s) 链接都尝试读取，不再是插件
    link: LinkConfig = field(default_factory=LinkConfig)
    persona_path: str = "data/SOUL.md"
    # 五文件人设目录：默认为 persona_path 同级的 persona/；不存在时回退单文件
    persona_dir: str = ""
    planner: PlannerConfig = field(default_factory=PlannerConfig)
    persona_examples_path: str = "data/reply_examples.json"
    persona_examples_enabled: bool = True
    persona_examples_count: int = 5
    persona_examples_position: str = "after"
    database_path: str = "data/rubenbot.db"
    adapters: dict[str, Any] = field(default_factory=dict)
    # 后台归纳检查间隔（分钟）
    background_check_minutes: float = 5.0
    log_level: str = "INFO"

    # ---- 导出 ----

    @property
    def enabled_adapters(self) -> list[str]:
        """返回配置中启用（值不为 null/false）的适配器名；``{}`` 也算启用。"""
        return [name for name, opts in self.adapters.items() if opts is not None and opts is not False]

    def persona_example_options(self) -> dict[str, Any]:
        """启动、热加载和只读预览共用的示例选项。

        ``persona_dir`` 与 SOUL 路径绑定；签名里去掉了它，比较两份配置时
        单独按 ``persona.dir`` 处理。
        """
        return {
            "examples_path": self.persona_examples_path,
            "examples_enabled": self.persona_examples_enabled,
            "examples_count": self.persona_examples_count,
            "examples_position": self.persona_examples_position,
        }

    @property
    def persona_directory(self) -> str:
        """五文件人设目录（未显式配置时与 SOUL 文件同级）。"""
        from .persona import persona_dir_for

        return str(persona_dir_for(self.persona_path, self.persona_dir or None))

    def adapter_options(self, name: str) -> dict[str, Any]:
        """某个适配器的配置段；未配置或不是 dict 时返回空 dict。"""
        options = self.adapters.get(name)
        return options if isinstance(options, dict) else {}

    def qq_official_options(self) -> QQOfficialConfig:
        """``adapters.qq_official`` 段的强类型视图。"""
        return QQOfficialConfig.from_options(self.adapter_options("qq_official"))

    def adapter_capability_enabled(self, adapter_name: str, config_key: str, default: bool = True) -> bool:
        """读取 ``adapters.<adapter>.capabilities.<config_key>`` 开关。

        未写时用 ``default``；只接受布尔值，写成字符串等一律视为关闭，避免
        ``"false"`` 这种意外真值。
        """
        caps = self.adapter_options(adapter_name).get("capabilities")
        if not isinstance(caps, dict) or config_key not in caps:
            return default
        return caps[config_key] is True

    def adapter_capabilities(self, adapter_name: str) -> dict[str, bool]:
        """某个适配器配置里的能力开关表（原样返回布尔化后的副本）。"""
        caps = self.adapter_options(adapter_name).get("capabilities")
        if not isinstance(caps, dict):
            return {}
        return {str(key): value is True for key, value in caps.items()}

    def telegram_config(self) -> TelegramConfig:
        """解析 ``adapters.telegram`` 段；未配置时返回默认值。"""
        return TelegramConfig.from_options(self.adapter_options("telegram"))

    @classmethod
    def load(cls, path: str | Path = "config.yaml") -> "Config":
        """从 YAML 加载配置；文件不存在时返回全默认值。"""
        file = Path(path)
        if not file.exists():
            return cls()
        data = yaml.safe_load(file.read_text(encoding="utf-8")) or {}
        if not isinstance(data, dict):
            raise ValueError(f"配置文件格式错误：{file}")
        return cls.from_raw(data)

    @classmethod
    def from_raw(cls, data: dict[str, Any]) -> "Config":
        """从已解析的 YAML 数据构造配置（展开 ``${ENV}``）。

        WebUI 结构化保存时先用它校验合并后的字典，通过了才写盘。
        """
        if not isinstance(data, dict):
            raise ValueError("配置的顶层必须是键值对（YAML mapping）")
        # 授权标识必须是字面值；不能把环境里的密钥展开到白名单并由设置页回显。
        # 模型目录中的名称会回显给 WebUI，只展开连接字段，池引用保持字面值。
        expanded = {key: value if key in ("computer", "llm", "access") else _expand_env(value) for key, value in data.items()}
        llm = data.get("llm")
        if isinstance(llm, dict):
            section = {k: v if k in ("providers", "role_pools") else _expand_env(v) for k, v in llm.items()}
            if isinstance(section.get("providers"), list):
                section["providers"] = [
                    {k: _expand_env(v) if k in ("api_key", "base_url") else v for k, v in p.items()}
                    if isinstance(p, dict) else p for p in section["providers"]
                ]
            expanded["llm"] = section
        return cls.from_dict(expanded)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Config":
        section = data.get("llm") or {}
        if not isinstance(section, dict):
            raise ValueError("llm 应为配置对象")
        if ("providers" in section or "role_pools" in section) and (
            section.get("providers") is None or section.get("role_pools") is None
        ):
            raise ValueError("llm.providers 与 llm.role_pools 必须同时配置且不能为 null")
        llm = LLMConfig(**{k: v for k, v in section.items() if _has(LLMConfig, k)})
        memory = _load_memory(data.get("memory") or {})
        search = _load_search(data.get("search") or {})
        voice = VoiceConfig(
            **{k: v for k, v in (data.get("voice") or {}).items() if _has(VoiceConfig, k)}
        )
        chat = ChatConfig(**{k: v for k, v in (data.get("chat") or {}).items() if _has(ChatConfig, k)})
        reply = ReplyConfig(**{k: v for k, v in (data.get("reply") or {}).items() if _has(ReplyConfig, k)})
        attention = data.get("attention")
        if not isinstance(attention, dict):
            attention = {}
        decision = _load_decision(data.get("decision") or {})
        emotion = _load_emotion(data.get("emotion") or {})
        plugins = PluginsConfig(**{k: v for k, v in (data.get("plugins") or {}).items() if _has(PluginsConfig, k)})
        stickers = StickerConfig(
            **{k: v for k, v in (data.get("stickers") or {}).items() if _has(StickerConfig, k)}
        )
        market = MarketConfig(**{k: v for k, v in (data.get("market") or {}).items() if _has(MarketConfig, k)})
        webui = WebUIConfig(**{k: v for k, v in (data.get("webui") or {}).items() if _has(WebUIConfig, k)})
        reminder = _load_reminder(data.get("reminder") or {})
        proactive = _load_proactive(data.get("proactive") or {})
        gateway = _load_gateway(data.get("gateway") or {})
        persona = data.get("persona") or {}
        if isinstance(persona, str):
            persona = {"path": persona}
        elif not isinstance(persona, dict):
            persona = {}
        planner = persona.get("planner") if isinstance(persona.get("planner"), dict) else {}
        basics = {
            "persona_path": persona.get("path", "data/SOUL.md"),
            "persona_dir": str(persona.get("dir") or ""),
            "planner": _load_planner(planner),
            "persona_examples_path": persona.get("examples_path", "data/reply_examples.json"),
            "persona_examples_enabled": persona.get("examples_enabled", True) is not False,
            "persona_examples_count": _safe_nonnegative_int(persona.get("examples_count", 5), 5),
            "persona_examples_position": "before" if persona.get("examples_position") == "before" else "after",
            "database_path": data.get("database_path", "data/rubenbot.db"),
            "adapters": data.get("adapters") or {},
            "background_check_minutes": data.get("background_check_minutes", 5.0),
            "log_level": data.get("log_level", "INFO"),
        }
        return cls(
            llm=llm,
            memory=memory,
            privacy=PrivacyConfig.parse(data.get("privacy", {})),
            search=search,
            voice=voice,
            chat=chat,
            reply=reply,
            attention=AttentionConfig(**{k: v for k, v in attention.items() if _has(AttentionConfig, k)}),
            decision=decision,
            emotion=emotion,
            plugins=plugins,
            stickers=stickers,
            market=market,
            webui=webui,
            reminder=reminder,
            proactive=proactive,
            gateway=gateway,
            mcp=_load_mcp(data.get("mcp")),
            computer=ComputerConfig.parse(data.get("computer", {})),
            access=AccessConfig.parse(data.get("access")),
            link=LinkConfig.parse(data.get("link")),
            **basics,
        )


def _load_planner(data: dict[str, Any]) -> PlannerConfig:
    """解析 ``persona.planner`` 段：宽松取值，写错回落默认。"""
    default = PlannerConfig()
    if not isinstance(data, dict):
        return default
    triggers = data.get("identity_triggers")
    if isinstance(triggers, list):
        cleaned = [str(item).strip() for item in triggers if isinstance(item, str) and item.strip()]
        triggers = cleaned
    else:
        triggers = list(DEFAULT_IDENTITY_TRIGGERS)
    return PlannerConfig(
        identity_triggers=triggers,
        identity_window=max(0, _safe_nonnegative_int(data.get("identity_window", default.identity_window), default.identity_window)),
    )


def _load_reminder(data: dict[str, Any]) -> ReminderConfig:
    """解析 reminder 段：宽松取值，写错类型回落默认，不让配置问题挡住启动。"""
    if not isinstance(data, dict):
        return ReminderConfig()
    default = ReminderConfig()
    return ReminderConfig(
        enabled=data.get("enabled") is not False,
        max_pending_per_chat=_as_int(
            data.get("max_pending_per_chat"), default.max_pending_per_chat, minimum=0
        ),
        max_delay_minutes=_as_int(
            data.get("max_delay_minutes"), default.max_delay_minutes, minimum=1
        ),
        max_text_chars=_as_int(data.get("max_text_chars"), default.max_text_chars, minimum=20),
    )


def _load_gateway(data: dict[str, Any]) -> GatewayConfig:
    """解析 gateway 段：宽松取值，写错类型回落默认，不让配置问题挡住启动。"""
    if not isinstance(data, dict):
        return GatewayConfig()
    default = GatewayConfig()
    conversations = data.get("enabled_conversations", default.enabled_conversations)
    if isinstance(conversations, (str, int)):
        conversations = [conversations]
    if not isinstance(conversations, (list, tuple)):
        conversations = []
    return GatewayConfig(
        enabled=data.get("enabled") is True,
        enabled_conversations=[str(item) for item in conversations if str(item).strip()],
        judge_events=data.get("judge_events") is True,
        allow_sensitive=data.get("allow_sensitive") is True,
        quiet_hours=str(data.get("quiet_hours", default.quiet_hours) or "").strip(),
        daily_budget_per_conversation=_as_int(
            data.get("daily_budget_per_conversation"),
            default.daily_budget_per_conversation,
            minimum=0,
        ),
        global_daily_cap=_as_int(
            data.get("global_daily_cap"), default.global_daily_cap, minimum=0
        ),
    )


def _load_proactive(data: dict[str, Any]) -> ProactiveConfig:
    """解析 proactive 段：宽松取值，写错类型回落默认，不让配置问题挡住启动。"""
    if not isinstance(data, dict):
        return ProactiveConfig()
    default = ProactiveConfig()
    quiet = data.get("quiet_hours", default.quiet_hours)
    if isinstance(quiet, str):
        quiet = [quiet]
    if not isinstance(quiet, (list, tuple)):
        quiet = default.quiet_hours
    return ProactiveConfig(
        enabled=data.get("enabled") is True,
        idle_hours=max(0.1, _as_float(data.get("idle_hours"), default.idle_hours)),
        quiet_hours=[str(item) for item in quiet],
        daily_limit=_as_int(data.get("daily_limit"), default.daily_limit, minimum=0),
        cooldown_minutes=max(0.0, _as_float(data.get("cooldown_minutes"), default.cooldown_minutes)),
        base=_as_float(data.get("base"), default.base),
        threshold=_as_float(data.get("threshold"), default.threshold),
        threshold_noise=_as_float(data.get("threshold_noise"), default.threshold_noise),
        threshold_noise_band=_as_float(data.get("threshold_noise_band"), default.threshold_noise_band),
        relevance_bonus=_as_float(data.get("relevance_bonus"), default.relevance_bonus),
        relevance_scale=max(0.1, _as_float(data.get("relevance_scale"), default.relevance_scale)),
    )


def _load_memory(data: dict[str, Any]) -> MemoryConfig:
    """解析 memory 段；``rolling_summary`` 单独解析成嵌套配置。

    滚动摘要缺省开启（``enabled: true``），旧配置不写这个段时行为与新版
    默认一致；写错类型的字段回落默认值，不让配置问题挡住启动。
    """
    if not isinstance(data, dict):
        return MemoryConfig()
    plain = {
        k: v for k, v in data.items()
        if _has(MemoryConfig, k) and k not in ("rolling_summary", "group_profile")
    }
    config = MemoryConfig(**plain)
    hours = config.timeline_recent_hours
    if type(hours) not in (int, float) or not math.isfinite(hours) or hours < 0:
        raise ValueError("memory.timeline_recent_hours: 应为非负有限数值")
    if type(config.timeline_max_chars) is not int or config.timeline_max_chars < 0:
        raise ValueError("memory.timeline_max_chars: 应为非负整数")
    raw = data.get("rolling_summary")
    if isinstance(raw, dict):
        default = RollingSummaryConfig()
        config.rolling_summary = RollingSummaryConfig(
            enabled=raw.get("enabled") is not False,
            trigger_after=_as_int(raw.get("trigger_after"), default.trigger_after, minimum=1),
            keep_recent=_as_int(raw.get("keep_recent"), default.keep_recent, minimum=0),
            max_chars=_as_int(raw.get("max_chars"), default.max_chars, minimum=100),
        )
    group_profile = data.get("group_profile")
    if isinstance(group_profile, dict):
        default_group = GroupProfileConfig()
        config.group_profile = GroupProfileConfig(
            enabled=group_profile.get("enabled") is not False,
            update_interval_hours=max(
                0.1,
                _as_float(
                    group_profile.get("update_interval_hours"), default_group.update_interval_hours
                ),
            ),
            min_messages=_as_int(
                group_profile.get("min_messages"), default_group.min_messages, minimum=1
            ),
            max_chars=_as_int(
                group_profile.get("max_chars"), default_group.max_chars, minimum=50
            ),
            max_batch_messages=_as_int(
                group_profile.get("max_batch_messages"),
                default_group.max_batch_messages,
                minimum=1,
            ),
        )
    return config


def _load_search(data: dict[str, Any]) -> SearchConfig:
    """解析 search 段；兼容旧的平铺写法。

    新结构：``order`` + ``tavily.api_key`` / ``deepseek.api_key``。
    旧结构（``provider`` + ``api_key`` 平铺）自动映射成 ``order: [provider]``
    并把 key 填给对应渠道；新结构优先，两者都写时旧字段只作兜底。
    旧配置里的 ``provider: bocha`` 已移除：忽略该渠道并打一行日志，按链中
    其余已配 key 的渠道走。
    """
    if not isinstance(data, dict):
        return SearchConfig()
    plain = {k: v for k, v in data.items() if _has(SearchConfig, k)}
    for name in SEARCH_PROVIDERS:
        if isinstance(plain.get(name), dict):
            plain[name] = SearchChannelConfig(
                **{k: v for k, v in plain[name].items() if _has(SearchChannelConfig, k)}
            )
    config = SearchConfig(**plain)

    legacy_provider = str(data.get("provider") or "").strip().lower()
    legacy_key = str(data.get("api_key") or "").strip()
    if not legacy_provider and not legacy_key:
        return config
    if not legacy_provider:
        # 旧默认渠道就是 bocha：只写了 api_key 的旧配置同样按已移除处理，
        # 别把旧 key 悄悄塞给别的渠道
        logger.info("搜索渠道 bocha 已移除，旧配置中的该渠道被忽略")
        return config
    if legacy_provider not in SEARCH_PROVIDERS:
        logger.warning("搜索渠道 %r 已移除或未知，旧配置中的该渠道被忽略", legacy_provider)
        return config
    channel = config.channel(legacy_provider)
    # 新结构里显式写了渠道 key 时优先；只有渠道 key 为空才用旧平铺 key
    if not channel.api_key and legacy_key:
        channel.api_key = legacy_key
    # 旧写法的 provider 就是唯一渠道；但它没 key 时不必把别的渠道挤出链外
    if "order" not in data and channel.configured:
        config.order = [legacy_provider]
    return config


def normalize_muted_senders(value: Any) -> list[str]:
    """仅显式空列表关闭名单；兼容 YAML 中未加引号的整数账号。"""
    if not isinstance(value, list) or any(type(uid) not in (str, int) or not str(uid).strip() for uid in value):
        raise ValueError("应为非空发送者账号的列表；仅用 [] 关闭")
    return list(dict.fromkeys(str(uid).strip() for uid in value))


def _load_decision(data: dict[str, Any]) -> DecisionConfig:
    """只读取现役合批与护栏配置，忽略旧 YAML 里的未知键。"""
    if not isinstance(data, dict):
        return DecisionConfig()
    cfg = DecisionConfig(**{k: v for k, v in data.items() if _has(DecisionConfig, k)})
    defaults = DecisionConfig()
    try:
        cfg.muted_senders = normalize_muted_senders(cfg.muted_senders)
    except ValueError as exc:
        logger.warning("忽略无效 decision.muted_senders，使用默认名单：%s", exc)
        cfg.muted_senders = defaults.muted_senders
    for key in ("fatigue_window_seconds", "fatigue_reply_limit", "fatigue_cooldown_seconds"):
        value = getattr(cfg, key)
        try:
            number = float(value) if not isinstance(value, bool) else float("nan")
            if not math.isfinite(number) or number < 0 or (key == "fatigue_reply_limit" and not number.is_integer()):
                raise ValueError
            setattr(cfg, key, int(number) if key == "fatigue_reply_limit" else number)
        except (ValueError, TypeError, OverflowError):
            logger.warning("忽略无效 decision.%s，使用默认值", key)
            setattr(cfg, key, getattr(defaults, key))
    return cfg


def _load_emotion(data: dict[str, Any]) -> EmotionConfig:
    """按默认类型转换情绪参数；类型不对时回落默认值。"""
    if not isinstance(data, dict):
        return EmotionConfig()
    defaults = EmotionConfig()
    plain: dict[str, Any] = {}
    for key, value in data.items():
        if not _has(EmotionConfig, key):
            continue
        coerced = _coerce_like_default(value, getattr(defaults, key))
        if coerced is not None:
            plain[key] = coerced
    return EmotionConfig(**plain)


def _coerce_like_default(value: Any, default: Any) -> Any:
    """按默认值的类型宽松转换配置值；类型对不上或转不了时返回 None（用默认值）。

    配置里 ``enabled: "false"`` 这类手误不该让整个 bot 起不来：布尔字段只认
    明确的 true/false（字符串也行），数值字段能转数字就转，其他情况留空。
    """
    if value is None:
        return None
    if isinstance(default, bool):
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            text = value.strip().lower()
            if text in {"true", "yes", "on", "1"}:
                return True
            if text in {"false", "no", "off", "0"}:
                return False
        return None
    if isinstance(default, (int, float)):
        if isinstance(value, bool):
            return None
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        return int(number) if isinstance(default, int) else number
    if isinstance(default, str):
        return "" if value is None else str(value)
    return None


def _has(dataclass_type: type, key: str) -> bool:
    return key in getattr(dataclass_type, "__dataclass_fields__", {})


def _as_float(value: Any, default: float) -> float:
    """宽松转 float：空值/非法值回落到默认，避免配置写错就启动失败。"""
    if value is None or value == "":
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_int(value: Any, default: int, *, minimum: int = 0) -> int:
    """宽松转 int（配置里可能写成字符串），下限兜底到 ``minimum``。"""
    if value is None or value == "" or isinstance(value, bool):
        return default
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, number)
