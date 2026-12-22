"""OpenAI 兼容的 LLM 客户端。

聊天使用 chat/completions；手动诊断另外支持只读的 models 目录。
``complete(role=...)`` 里的 role 决定使用哪个模型池（chat / extract / consolidate，
以及 fast / summary / vision 等预置角色），回退规则见 :class:`LLMConfig.model_for`，
模型池与策略见 :meth:`LLMConfig.models_for` / :meth:`LLMConfig.strategy_for`。
``task=`` 是给用量统计用的标签，默认取 role；插件可传自定义名字。

模型池（Q14）：一个角色可以配多个模型。``failover`` 按顺序调、失败切下一个；
``round_robin`` 每次调用轮换起点；``random`` 每次均匀随机。列表里只有一个模型
时三种策略与旧行为完全一致（沿用 ``max_retries`` 的退避重试）；多个模型时最多
按列表走一遍、不额外退避，全部失败抛出最后一次的错误。403 若正文带额度/余额
含义按可切换处理（额度打完切兜底）；404（上游说模型不存在/已下架/未提供）同样切下一个并进冷却——换个模型就能救，普通 403/401 仍直接失败。失败的模型
按 (provider, model) 进内存冷却（跨角色共享、重启清零）：冷却期内池排序跳过它，
到期放行一次探测，成功恢复、再失败按指数退避延长；全池都在冷却时忽略冷却
按原顺序试。冷却基础秒数见 ``llm.cooldown_seconds``，0 关闭。

可选的 ``usage_recorder`` 在每次调用尝试后回调一条用量记录；上游没给 usage
时 token 记 ``None``（落库为 NULL），不猜不编。记录失败只记 debug，不影响主流程。
测试里可以用任意实现了 ``complete`` 的假对象替换。

预算闸（Q11）：``usage_recorder`` 若由 :func:`make_usage_recorder` 创建，会带上
``store`` 属性，客户端据此按 ``llm.budget`` 配置建一个
:class:`~rubenbot.llm_budget.LLMBudgetGate`。每次上游尝试前按任务类型检查当日
累计，超限抛 :class:`LLMBudgetExceeded`（``LLMError`` 的子类），不发起请求，
只影响该类任务；每次尝试后把次数与 token/费用记进台账。台账在数据库 ``meta``
里按本地自然日分桶，跨日自动清零。没有 store（如测试里的假回调）时闸门关闭。

另外负责把上游偶发吐在 ``content`` 里的 DSML 文本工具调用（形如
``<...DSML... calls>`` 的标签块，竖线可能是全角）解析回与结构化调用相同
的内部表示；解析失败只剥除文本并记 warning，绝不抛异常打断正常聊天。
出站前再用 :func:`strip_dsml` 兜底剥除残留片段。

参数自适应：上游以 400 拒绝请求参数时，先按错误点名的参数去掉或改值
（temperature 必须是 1 就置 1；max_tokens 被拒就换成 max_completion_tokens），
同一模型上重试；错误没点名参数时按 temperature → top_p →
frequency_penalty → presence_penalty 的固定顺序逐个去掉采样类参数重试，
单次调用最多 3 次；成功后按 (provider, model) 记在内存里（与 ``_no_tools``
同一模式，重启重置），下次调用一开始就不发这些参数；全部试完还 400 就
抛最初的错误，不切模型池。实现里不写任何提供商或模型名特例。
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import random
import re
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Protocol
from urllib.parse import urlsplit

import httpx

from .config import LLMConfig, ModelTarget
from .llm_budget import BudgetDenial, LLMBudgetGate

logger = logging.getLogger(__name__)

_JSON_BLOCK = re.compile(r"```(?:json)?\s*(.*?)```", re.S)

_DIAGNOSTIC_TIMEOUT = 15.0
_DIAGNOSTIC_MAX_BYTES = 2 * 1024 * 1024
_in_diagnostic = ContextVar("llm_diagnostic", default=False)
_call_log = ContextVar("call_log", default=None)


@contextmanager
def call_log_context(event):
    """同一轮的重试、切换和工具调用合写一行，异步合批后重新绑定会话。"""
    entries = []
    token = _call_log.set((event, entries))
    try:
        yield
    finally:
        _call_log.reset(token)
        if entries:
            source, _, identity = entries[0]
            source.info("%s", " | ".join(text for _, text, _ in entries), extra=identity)


def log_result(source, stage, event, result, reason, *, batch=False, **fields):
    """只接受标识符、计数和原因码，不传入正文、参数或异常消息。"""
    context = _call_log.get()
    if event is None and context:
        event = context[0]

    def label(value):
        text = str(value or "-") if value != 0 else "0"
        return text if re.fullmatch(r"[\w.@:+/-]{1,96}", text) and "://" not in text else "-"

    identity = {key: label(getattr(event, key, None)) for key in ("platform", "chat_type", "chat_id")}
    values = dict(identity, result=result, reason=reason, **fields)
    text = stage + " " + " ".join(f"{key}={label(value)}" for key, value in values.items())
    if batch and context:
        context[1].append((source, text, identity))
    else:
        source.info("%s", text, extra=identity)


def _outside_diagnostic(record: logging.LogRecord) -> bool:
    return not _in_diagnostic.get()


@contextmanager
def _private_http_logs():
    # httpx 的 INFO 含上游自定的 reason phrase，httpcore 的 DEBUG 还含响应头；
    # 两者都可能回显 Bearer。过滤器只屏蔽诊断协程，不改其它并发请求的日志级别。
    for name in ("httpx", "httpcore.http11", "httpcore.http2", "httpcore.connection",
                 "httpcore.proxy", "httpcore.socks"):
        logging.getLogger(name).addFilter(_outside_diagnostic)
    token = _in_diagnostic.set(True)
    try:
        yield
    finally:
        _in_diagnostic.reset(token)

# 值得重试的 HTTP 状态：超时/限流/服务端故障
RETRYABLE_STATUS = frozenset({408, 429})
# 指数退避间隔（秒）：最多重试 2 次 → 1s / 3s；次数更多时按 2 倍继续
RETRY_DELAYS: tuple[float, ...] = (1.0, 3.0)

# 参数自适应：上游以 400 拒绝某个请求参数时，按固定顺序逐个去掉采样类
# 参数重试。顺序与渠道、模型无关：temperature → top_p → frequency_penalty
# → presence_penalty。response_format 不在匿名序列里（json_mode 语义会变），
# 只有错误明确点名它时才去掉。
_PARAM_ADAPT_ORDER: tuple[str, ...] = (
    "temperature", "top_p", "frequency_penalty", "presence_penalty",
)
# 能靠「去掉 / 改值 / 换名」自适应的参数；错误点名其它参数（如 model、
# messages）时不瞎试，直接按原错误失败。
_ADAPTABLE_PARAMS = frozenset({
    "temperature", "top_p", "frequency_penalty", "presence_penalty",
    "max_tokens", "max_completion_tokens", "response_format",
})
# 单次调用里参数自适应重试的上限（不含首次尝试），防无限循环。
_MAX_PARAM_ADAPTATIONS = 3

# 403 额度类错误识别：正文带额度/余额/配额含义才按可切换处理，保守匹配、
# 宁漏勿误——普通权限/封禁 403 不切。只看状态码不够：中转垫片额度耗尽回 403。
_QUOTA_403_RE = re.compile(
    r"quota|insufficient[ _-]?(?:balance|quota|funds|credits?)|balance|exhausted"
    r"|rate[ _-]?limit|too many requests|额度|余额|配额|欠费|充值",
    re.IGNORECASE,
)

# 失败冷却分档倍率（乘 llm.cooldown_seconds 基础值，默认 180 秒）：
# 5xx/网络 3 分钟、429 5 分钟、超时 10 分钟、403 额度/404 模型不可用 30 分钟，封顶 60 分钟。
_COOLDOWN_MULTIPLIERS = {
    "server_error": 1.0,
    "rate_limit": 5 / 3,
    "timeout": 10 / 3,
    "quota": 10.0,
    "model_unavailable": 10.0,
}
_COOLDOWN_CAP_MULTIPLIER = 20.0


def _parse_number(text: str) -> int | float:
    """把错误里 "must be 1" 这类数字读成 int/float；读不出时返回 1。"""
    try:
        value = float(text)
    except (TypeError, ValueError):
        return 1
    return int(value) if value.is_integer() else value


@dataclass
class LLMUsage:
    """一次上游调用的用量快照。

    ``prompt_tokens`` / ``completion_tokens`` / ``total_tokens`` 为 None 表示
    上游响应里没有 usage 字段（或这次尝试根本没拿到响应）。
    """

    ts: float
    task: str
    model: str
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None
    latency_ms: int = 0
    ok: bool = False


# usage 回调签名：可能是同步的，也可能要写库（异步），两种都支持
UsageRecorder = Callable[[LLMUsage], Any | Awaitable[Any]]


@dataclass
class CompletionAudit:
    """单次调用私有的观测值；用量 ID 来自实际插入，不按时间猜测。"""

    usage_id: int | None = None
    finish_reason: str | None = None
    completion_tokens: int | None = None


class LLMProtocol(Protocol):
    """主循环只依赖这个最小接口，方便 mock。"""

    async def complete(
        self,
        messages: list[dict[str, str]],
        *,
        role: str = "chat",
        task: str | None = None,
        temperature: float | None = None,
        json_mode: bool = False,
        max_tokens: int | None = None,
        audit: CompletionAudit | None = None,
    ) -> str: ...


class LLMError(RuntimeError):
    """LLM 调用失败。"""


class _LLMDiagnosticTimeout(LLMError):
    """手动诊断超时；不透传可能带凭据的传输层异常。"""


def _diagnostic_url(target: ModelTarget, path: str) -> str:
    # 旧版配置不校验端点；避免凭据进 URL、查询参数或日志。
    url = target.base_url
    try:
        parts = urlsplit(url)
        _ = parts.port
        valid = (parts.scheme in ("http", "https") and parts.hostname
                 and parts.username is None and not re.search(r"[?#\\\s\x00-\x1f\x7f]", url))
    except ValueError:
        valid = False
    if not valid:
        raise LLMError("提供商地址必须是不含凭据、查询或片段的 HTTP(S) 地址")
    return f"{url.rstrip('/')}/{path}"


class ToolUnsupported(LLMError):
    """当前中转/模型不支持 OpenAI 工具调用（拿它当正常退化信号，不当异常上报）。"""


class LLMInvalidResponse(LLMError):
    """上游响应不是可读取的聊天补全结构。"""


class LLMResponseError(LLMError):
    """上游返回了非 2xx；``status`` 供重试策略判断。

    ``quota`` 表示 403 正文带额度/余额含义（可切下一个模型）；``retry_after``
    是 429 的 Retry-After 秒数（能解析时），供失败冷却尊重上游节奏。
    """

    def __init__(self, message: str, *, status: int, quota: bool = False,
                 retry_after: float | None = None):
        super().__init__(message)
        self.status = status
        self.quota = quota
        self.retry_after = retry_after


class LLMBudgetExceeded(LLMError):
    """任务类型当日预算已熔断，本次调用没有发往上游。

    ``task`` / ``kind`` / ``limit`` / ``current`` 供调用方与日志核对。它仍是
    ``LLMError`` 的子类，所以现有的「LLM 失败即降级」路径天然适用；单独成类
    只是让需要区分「预算停了」和「请求失败」的地方可以按需捕获。
    """

    def __init__(self, denial: BudgetDenial):
        super().__init__(f"LLM 预算熔断：{denial.message()}")
        self.task = denial.task
        self.kind = denial.kind
        self.limit = denial.limit
        self.current = denial.current


def request_result_code(exc: BaseException | None) -> str:
    """按异常类型归因，不解析或记录可能含上游正文的异常消息。"""
    while exc is not None:
        if isinstance(exc, (TimeoutError, httpx.TimeoutException, _LLMDiagnosticTimeout)):
            return "timeout"
        if isinstance(exc, LLMResponseError):
            return f"http_{exc.status}"
        if isinstance(exc, LLMInvalidResponse):
            return "invalid_response"
        if isinstance(exc, LLMBudgetExceeded):
            return "budget_exceeded"
        if isinstance(exc, ToolUnsupported):
            return "tools_unsupported"
        exc = exc.__cause__
    return "request_failed"


def is_retryable_status(status: int) -> bool:
    """408 / 429 / 5xx 值得退避重试；401、404 这类配置错误不重试。"""
    return status in RETRYABLE_STATUS or 500 <= status < 600


def _error_chain(exc: BaseException):
    """沿 __cause__ 逐个给出异常链节点（防环）。

    不能只看最深一层：httpx 网络错误的最深 cause 是 httpcore 异常或
    OSError，认不出类型会把可切换的网络故障误判成不可切换（2026-12-22
    线上 gemini-3.8-flash 连接失败没切兜底就是这么来的）。分类要沿链找
    第一个可识别的节点。
    """
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        yield exc
        exc = exc.__cause__


def error_diagnostic(exc: BaseException | None) -> dict[str, Any]:
    """一次 LLM 失败的安全诊断字段，供 failed/switch/retry 日志使用。

    只给类别、异常类型名与 HTTP 状态码；错误原文、token、key、请求正文
    绝不进日志（与发送诊断日志同一口径）。``error_kind`` 取值：quota /
    auth / rate_limit / server / network / timeout / invalid_response /
    model_unavailable / client_error / budget / tools_unsupported / unknown。
    """
    if exc is None:
        return {"error_kind": "unknown", "exc_type": "None"}
    for node in _error_chain(exc):
        kind: str | None = None
        status: int | None = None
        if isinstance(node, LLMBudgetExceeded):
            kind = "budget"
        elif isinstance(node, ToolUnsupported):
            kind = "tools_unsupported"
        elif isinstance(node, LLMResponseError):
            status = node.status
            if node.status == 429:
                kind = "rate_limit"
            elif node.status == 408:
                kind = "timeout"
            elif node.status == 403 and node.quota:
                kind = "quota"
            elif node.status == 404:
                kind = "model_unavailable"
            elif node.status in (401, 403):
                kind = "auth"
            elif 500 <= node.status < 600:
                kind = "server"
            else:
                kind = "client_error"
        elif isinstance(node, LLMInvalidResponse):
            kind = "invalid_response"
        elif isinstance(node, (TimeoutError, httpx.TimeoutException, _LLMDiagnosticTimeout)):
            kind = "timeout"
        elif isinstance(node, (httpx.HTTPError, OSError)):
            kind = "network"
        if kind is not None:
            fields: dict[str, Any] = {"error_kind": kind, "exc_type": type(node).__name__}
            if status is not None:
                fields["http_status"] = status
            return fields
    return {"error_kind": "unknown", "exc_type": type(exc).__name__}


# error_kind → 冷却分档；不在表里的类别不可切换、不进冷却。
_COOLDOWN_KIND_BY_ERROR = {
    "timeout": "timeout",
    "rate_limit": "rate_limit",
    "quota": "quota",
    "server": "server_error",
    "network": "server_error",
    "invalid_response": "server_error",
    "model_unavailable": "model_unavailable",
}


def _failure_kind(exc: BaseException) -> str | None:
    """把一次尝试失败归到冷却分档；不可切换的失败返回 None（不进冷却）。

    分档：timeout（超时/408）/ rate_limit（429）/ quota（403 额度类）/
    model_unavailable（404 模型不存在/已下架）/
    server_error（5xx、网络错误、空响应等其余可切换故障）。
    """
    return _COOLDOWN_KIND_BY_ERROR.get(error_diagnostic(exc)["error_kind"])


def _parse_retry_after(value: str | None) -> float | None:
    """解析 Retry-After 的秒数形式；HTTP 日期形式不解析（回落分档时长）。"""
    if not value:
        return None
    try:
        seconds = float(value.strip())
    except ValueError:
        return None
    return seconds if seconds >= 0 else None


def retry_delay(attempt: int, delays: tuple[float, ...] = RETRY_DELAYS) -> float:
    """第 ``attempt`` 次重试前等待的秒数（从 0 开始数）。"""
    if not delays:
        return 0.0
    if attempt < len(delays):
        return delays[attempt]
    return delays[-1] * (2 ** (attempt - len(delays) + 1))


def usage_from_response(data: Any) -> tuple[int | None, int | None, int | None]:
    """从响应 JSON 里取 (prompt, completion, total) tokens；缺失的项为 None。

    ``total`` 缺失时只在 prompt/completion 都有值时才相加，不伪造半份数据。
    """
    usage = data.get("usage") if isinstance(data, dict) else None
    if not isinstance(usage, dict):
        return None, None, None
    prompt = _as_token_count(usage.get("prompt_tokens"))
    completion = _as_token_count(usage.get("completion_tokens"))
    total = _as_token_count(usage.get("total_tokens"))
    if total is None and prompt is not None and completion is not None:
        total = prompt + completion
    return prompt, completion, total


def _as_token_count(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if number >= 0 else None


class LLMClient:
    """OpenAI 兼容的异步客户端。"""

    def __init__(
        self,
        config: LLMConfig,
        transport: httpx.AsyncBaseTransport | None = None,
        usage_recorder: UsageRecorder | None = None,
        retry_delays: tuple[float, ...] | None = None,
        budget_gate: LLMBudgetGate | None = None,
    ):
        self.config = config
        self._transport = transport
        self._usage_recorder = usage_recorder
        # 预算闸：显式注入优先；否则从用量回调带出的 store 建一个（没有库就不拦）
        store = getattr(usage_recorder, "store", None)
        self.budget = budget_gate if budget_gate is not None else LLMBudgetGate(config.budget, store)
        # 测试可注入零延迟；生产用模块默认的 1s / 3s
        self._retry_delays = RETRY_DELAYS if retry_delays is None else retry_delays
        self._clients: dict[str, httpx.AsyncClient] = {}
        # 旧配置保留整端点的探测语义；新配置只记住实际拒绝工具的提供商模型。
        self._tools_unsupported = False
        self._no_tools: set[tuple[str, str]] = set()
        # 上游参数自适应：按 (provider, model) 记住已确认不支持的参数处理
        #（去掉 / 置指定值 / 换名），只放内存，重启/重建客户端后从头开始
        #（与 _no_tools 同一模式，不写配置文件）。
        # 值形如 {"temperature": ("drop", None)} / {"temperature": ("set", 1)} /
        # {"max_tokens": ("rename", "max_completion_tokens")}。
        self._param_adaptations: dict[tuple[str, str], dict[str, tuple[str, Any]]] = {}
        # 轮询策略的调用计数：只放内存，重启/重建客户端后从头开始（规格允许）
        self._round_robin: dict[str, int] = {}
        # 模型失败冷却：(provider, model) -> {until, failures, probing}。
        # 跨角色共享（额度本来就共享），只放内存、重启清零。until 用 monotonic。
        self._cooldown: dict[tuple[str, str], dict[str, Any]] = {}

    @property
    def supports_tools(self) -> bool:
        """当前是否还能尝试工具调用；模型/中转不支持时由 ``chat_with_tools``
        抛出 :class:`ToolUnsupported` 并置 False。"""
        return not self._tools_unsupported and any(
            (t.provider, t.model) not in self._no_tools for t in self.config.targets_for("chat")
        )

    async def _diagnostic_request(self, url: str, key: str, body: dict | None) -> tuple[int, Any]:
        """只向指定地址发一次；不沿重定向、不借用聊天角色的凭据或 Cookie。"""
        status = None
        try:
            with _private_http_logs():
                async with asyncio.timeout(_DIAGNOSTIC_TIMEOUT), httpx.AsyncClient(
                    headers={"Authorization": f"Bearer {key}"} if key else {},
                    timeout=_DIAGNOSTIC_TIMEOUT, transport=self._transport,
                ) as client, client.stream(
                    "GET" if body is None else "POST", url, json=body,
                ) as response:
                    status = response.status_code
                    if body is None and not 200 <= status < 300:
                        return status, None  # 查目录只需状态码，不必读错误页。
                    raw = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(raw) + len(chunk) > _DIAGNOSTIC_MAX_BYTES:
                            return status, None
                        raw.extend(chunk)
                    try:
                        return status, json.loads(raw)
                    except (ValueError, RecursionError):
                        return status, None
        except (TimeoutError, httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
            # 探测会尽力从错误页取 usage；正文传输失败不应覆盖已收到的 HTTP 状态。
            if status is not None and not 200 <= status < 300:
                return status, None
            if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
                raise _LLMDiagnosticTimeout("上游请求超时") from None
            raise LLMError("无法请求提供商端点") from None

    @staticmethod
    def _check_diagnostic_status(status: int) -> None:
        if not 200 <= status < 300:
            raise LLMResponseError(f"上游返回 HTTP {status}", status=status)

    async def discover_models(self, target: ModelTarget) -> list[str]:
        """读取提供商目录，只返回去重排序后的模型 ID；目录读取不占生成预算。"""
        url = _diagnostic_url(target, "models")
        status, data = await self._diagnostic_request(url, target.api_key, None)
        self._check_diagnostic_status(status)
        rows = data.get("data") if isinstance(data, dict) and data.get("error") is None else None
        if not isinstance(rows, list):
            raise LLMInvalidResponse("上游响应不是模型目录")
        names = set()
        for row in rows:
            value = row.get("id") if isinstance(row, dict) else None
            if not isinstance(value, str) or not value.strip():
                raise LLMInvalidResponse("上游模型目录含无效 ID")
            try:
                value.encode("utf-8")  # JSON 转义可携带孤立代理字符，WebUI 不能返回它。
            except UnicodeEncodeError:
                raise LLMInvalidResponse("上游模型 ID 编码无效") from None
            # 上游可控字段里也可能回显本站密钥，不能因它位于 id 字段就透传。
            if not target.api_key or target.api_key not in value:
                names.add(value.strip())
        return sorted(names)

    async def probe_model(self, target: ModelTarget) -> int:
        """单独测试所选模型，返回毫秒数；无论成败，每次上游尝试只记一笔。"""
        url = _diagnostic_url(target, "chat/completions")
        task = "model_probe"
        denial = self.budget.denial(task)
        if denial is not None:
            raise LLMBudgetExceeded(denial)
        started = time.perf_counter()
        data = None
        ok = False
        try:
            status, data = await self._diagnostic_request(url, target.api_key, {
                "model": target.model, "messages": [{"role": "user", "content": "Hi"}],
                "max_tokens": 1,
            })
            self._check_diagnostic_status(status)
            choices = data.get("choices") if isinstance(data, dict) and data.get("error") is None else None
            first = choices[0] if isinstance(choices, list) and choices else None
            message = first.get("message") if isinstance(first, dict) else None
            content = message.get("content") if isinstance(message, dict) else None
            # 单 token 可能耗在推理上：仅在明确截断时接受空正文。
            if not (isinstance(message, dict) and (
                isinstance(content, str) and content.strip() or
                content in (None, "") and first.get("finish_reason") in ("length", "max_tokens")
            )):
                raise LLMInvalidResponse("上游响应不是有效的聊天补全")
            ok = True
            return int((time.perf_counter() - started) * 1000)
        finally:
            # 外层取消仍向上传播；在途尝试不能因此绕过预算台账。
            await self._record_usage(task, target.model, data, started, ok=ok, provider=target.provider)

    async def _get_client(self, target: ModelTarget | None = None) -> httpx.AsyncClient:
        # 按提供商隔离认证头、Cookie 和连接池；兼容回放工具预取聊天端点的钩子。
        target = target or self.config.targets_for("chat")[0]
        client = self._clients.get(target.provider)
        if client is None or client.is_closed:
            client = httpx.AsyncClient(
                base_url=target.base_url.rstrip("/"),
                headers={"Authorization": f"Bearer {target.api_key}"} if target.api_key else {},
                timeout=self.config.timeout,
                transport=self._transport,
            )
            self._clients[target.provider] = client
        return client

    async def close(self) -> None:
        clients, self._clients = self._clients, {}
        await asyncio.gather(*(c.aclose() for c in clients.values() if not c.is_closed))

    async def complete(
        self,
        messages: list[dict[str, str]],
        *,
        role: str = "chat",
        task: str | None = None,
        temperature: float | None = None,
        json_mode: bool = False,
        max_tokens: int | None = None,
        audit: CompletionAudit | None = None,
    ) -> str:
        """调用 chat/completions，返回第一条回复的文本内容。

        ``task`` 只用于用量打标；默认与 ``role`` 相同。每次尝试都会记一条
        用量（失败记 ok=0，token 为 NULL）；记录里的 model 是这次实际用的模型。
        """
        task_name = (task or role or "chat").strip() or "chat"
        temperature_value = (
            self.config.chat_temperature
            if role in ("chat", "reply") and temperature is None and self.config.chat_temperature is not None
            else self.config.temperature if temperature is None else temperature
        )
        payload: dict[str, Any] = {"messages": messages, "temperature": temperature_value}
        if role in ("chat", "reply") and self.config.chat_frequency_penalty:
            payload["frequency_penalty"] = self.config.chat_frequency_penalty
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        if json_mode:
            payload["response_format"] = {"type": "json_object"}

        def on_success(data: Any) -> str:
            choices = data["choices"]
            first = choices[0] if isinstance(choices, list) and choices else None
            message = first.get("message") if isinstance(first, dict) else None
            if not isinstance(message, dict):
                raise LLMInvalidResponse("LLM 响应缺少有效的 message")
            content = message.get("content")
            if content is not None and not isinstance(content, str):
                raise LLMInvalidResponse("LLM 响应的 content 不是文本")
            # 部分中转在输出额度耗尽时只给空内容和结束标记。
            return strip_dsml(content or "")

        return await self._call_pool(
            role,
            task_name,
            payload,
            on_success=on_success,
            allow_tool_unsupported=False, audit=audit,
        )

    async def chat_with_tools(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        role: str = "chat",
        task: str | None = None,
        temperature: float | None = None,
        tool_choice: str = "auto",
    ) -> dict[str, Any]:
        """单次工具调用请求，返回原始 ``choices[0].message``（可能带 tool_calls）。

        只做一次往返，工具循环由调用方控制（core 里最多两轮）。中转或模型不
        支持工具调用时抛 :class:`ToolUnsupported`，由调用方退化为普通生成。
        与 ``complete`` 一样按 ``task``（默认取 role）记一条用量，并且同样
        支持模型池的故障转移（工具调用失败时切下一个模型）。
        """
        if getattr(self, "_tools_unsupported", False):
            raise ToolUnsupported("已探测到当前模型不支持工具调用")
        task_name = (task or role or "chat").strip() or "chat"
        payload: dict[str, Any] = {
            "messages": messages,
            "temperature": self.config.temperature if temperature is None else temperature,
            "tools": tools,
            "tool_choice": tool_choice,
        }

        def on_success(data: Any) -> dict[str, Any]:
            choices = (data.get("choices") if isinstance(data, dict) else None) or []
            message = choices[0].get("message") or {}
            # 上游可能把工具调用写成 content 里的 DSML 文本；统一转成结构化 tool_calls，
            # 让调用方走同一条执行通道（权限/审计/回喂都一样）。
            return normalize_dsml_message(message)

        return await self._call_pool(
            role,
            task_name,
            payload,
            on_success=on_success,
            allow_tool_unsupported=True,
        )

    async def _call_pool(
        self,
        role: str,
        task: str,
        payload: dict[str, Any],
        *,
        on_success: Callable[[Any], Any],
        allow_tool_unsupported: bool,
        audit: CompletionAudit | None = None,
    ) -> Any:
        """按角色的模型池与策略发请求；返回 ``on_success`` 的结果。

        - 单模型列表：完全沿用旧行为——``max_retries`` 次退避重试，最终失败
          抛 ``LLM 调用最终失败``。
        - 多模型列表：按策略排好的顺序最多走一遍；可重试的失败切下一个模型
          （含 403 额度类与 404 模型不可用），400/401/普通 403 这类换模型也救不了的错误
          直接抛（不重试、不降级）。全部失败时抛出最后一次的错误。
        - 失败冷却：可切换的失败让该模型进冷却（见 ``_note_cooldown_failure``），
          冷却期内排序跳过；到期只放行一个探测；全池冷却则忽略冷却照常试。
        """
        targets = self.config.targets_for(role)
        if allow_tool_unsupported:
            targets = [t for t in targets if (t.provider, t.model) not in self._no_tools]
            if not targets:
                log_result(logger, "LLM", None, "failed", "tools_unsupported", batch=True, task=task)
                raise ToolUnsupported("已探测到该角色的模型池不支持工具调用")
        strategy = self.config.strategy_for(role)
        order = self._model_order(role, targets, strategy)
        order, probes = self._apply_cooldown(order, task)

        # 按顺序尝试模型池，返回第一个成功的结果。可切换的失败切下一个；
        # 全部失败抛最后一次的错误（保留原异常类型，不吞上游信息）。
        last_error: Exception | None = None
        attempted: set[tuple[str, str]] = set()
        try:
            for index, target in enumerate(order):
                key = (target.provider, target.model)
                attempted.add(key)
                try:
                    result = await self._call_single(
                        target, task, payload, on_success=on_success,
                        allow_tool_unsupported=allow_tool_unsupported, audit=audit,
                        retries=0 if allow_tool_unsupported or len(order) > 1 else None,
                    )
                except Exception as exc:
                    kind = _failure_kind(exc)
                    retryable = kind is not None
                    if retryable:
                        # 冷却从这次尝试失败起算，不看整轮最终成没成。
                        self._note_cooldown_failure(target, kind, exc, task,
                                                    probe=key in probes)
                    following = order[index + 1] if retryable and index + 1 < len(order) else None
                    # 预算熔断已有节流警告；每调用再打一行会在启动积压时刷爆日志。
                    if not isinstance(exc, LLMBudgetExceeded):
                        log_result(logger, "LLM", None, "switch" if following else "failed",
                                   request_result_code(exc), batch=True, task=task, provider=target.provider,
                                   model=target.model, next_provider=following.provider if following else None,
                                   next_model=following.model if following else None,
                                   **error_diagnostic(exc))
                    if len(order) == 1 or not retryable:
                        raise
                    last_error = exc.__cause__ if isinstance(exc, LLMError) and isinstance(exc.__cause__, Exception) else exc
                else:
                    self._note_cooldown_success(target, task, probe=key in probes)
                    return result
        finally:
            # 没轮到试的探测名额还回去，下次调用还能探（别把模型永久卡在探测中）。
            for key in probes - attempted:
                entry = self._cooldown.get(key)
                if entry is not None:
                    entry["probing"] = False
        assert last_error is not None
        # 全部失败时沿用与单模型一致的错误形状（信息里带最后一次的模型/状态），
        # 网络错误和空响应都包成 LLMError，调用方统一按 LLM 失败处理。
        raise LLMError(f"LLM 调用最终失败: {last_error}") from last_error

    # ------------------------------------------------------------------
    # 模型失败冷却
    # ------------------------------------------------------------------

    def _cooldown_base(self) -> float:
        try:
            return max(0.0, float(self.config.cooldown_seconds))
        except (TypeError, ValueError):
            return 0.0

    def _cooldown_duration(self, kind: str, failures: int,
                           retry_after: float | None) -> float:
        """本次冷却秒数：分档基础值 × 连续失败翻倍，封顶；429 尊重 Retry-After。"""
        base = self._cooldown_base()
        cap = base * _COOLDOWN_CAP_MULTIPLIER
        if kind == "rate_limit" and retry_after is not None:
            return min(cap, retry_after)
        tier = base * _COOLDOWN_MULTIPLIERS.get(kind, 1.0)
        return min(cap, tier * (2 ** max(0, failures - 1)))

    def _apply_cooldown(
        self, order: list[ModelTarget], task: str,
    ) -> tuple[list[ModelTarget], set[tuple[str, str]]]:
        """按冷却状态过滤候选；返回（实际顺序，本次占用的探测名额）。

        冷却未到期的跳过；已到期且没人在探的放行并占用探测名额（并发下
        只放一个，其余继续跳过）。全部候选都在冷却时忽略冷却按原顺序试，
        绝不比没有冷却时更差。
        """
        if self._cooldown_base() <= 0 or not self._cooldown:
            return order, set()
        now = time.monotonic()
        available: list[ModelTarget] = []
        probes: set[tuple[str, str]] = set()
        skipped: list[ModelTarget] = []
        for target in order:
            key = (target.provider, target.model)
            entry = self._cooldown.get(key)
            if entry is None:
                available.append(target)
            elif entry["until"] > now or entry["probing"]:
                skipped.append(target)
            else:
                entry["probing"] = True
                probes.add(key)
                available.append(target)
        if not available:
            # 全池冷却：忽略冷却，但仍避开别人正在探测的那个（有得选时）。
            rest = [t for t in order
                    if not self._cooldown.get((t.provider, t.model), {}).get("probing")]
            log_result(logger, "LLM", None, "cooldown_all", "ignore_cooldown",
                       batch=True, task=task, candidates=len(order))
            return (rest or order), set()
        for target in skipped:
            entry = self._cooldown[(target.provider, target.model)]
            log_result(logger, "LLM", None, "cooldown_skip", entry.get("kind") or "cooldown",
                       batch=True, task=task, provider=target.provider, model=target.model,
                       remain_s=max(0, int(entry["until"] - now)))
        return available, probes

    def _note_cooldown_failure(self, target: ModelTarget, kind: str,
                               exc: BaseException, task: str, *, probe: bool) -> None:
        base = self._cooldown_base()
        if base <= 0:
            return
        key = (target.provider, target.model)
        entry = self._cooldown.setdefault(
            key, {"until": 0.0, "failures": 0, "probing": False, "kind": kind})
        entry["failures"] += 1
        entry["probing"] = False
        entry["kind"] = kind
        retry_after = next(
            (node.retry_after for node in _error_chain(exc)
             if isinstance(node, LLMResponseError)),
            None,
        )
        duration = self._cooldown_duration(kind, entry["failures"], retry_after)
        entry["until"] = time.monotonic() + duration
        log_result(logger, "LLM", None,
                   "cooldown_probe_fail" if probe else "cooldown", kind,
                   batch=True, task=task, provider=target.provider, model=target.model,
                   cooldown_s=int(duration), failures=entry["failures"])

    def _note_cooldown_success(self, target: ModelTarget, task: str, *, probe: bool) -> None:
        key = (target.provider, target.model)
        entry = self._cooldown.pop(key, None)
        if entry is not None and (probe or entry["failures"]):
            log_result(logger, "LLM", None, "cooldown_recovered", entry.get("kind") or "ok",
                       batch=True, task=task, provider=target.provider, model=target.model,
                       failures=entry["failures"])

    def _model_order(self, role: str, models: list[ModelTarget], strategy: str) -> list[ModelTarget]:
        """按策略给出本次调用的尝试顺序。

        - ``failover``：原顺序，依次尝试；
        - ``round_robin``：以内存计数为起点轮换，计数只增不减（重启可重置）；
        - ``random``：均匀随机起点，后续仍按列表顺序（全部试到）。
        """
        if len(models) <= 1 or strategy == "failover":
            return list(models)
        key = str(role or "chat").strip() or "chat"
        if strategy == "round_robin":
            start = self._round_robin.get(key, 0) % len(models)
            self._round_robin[key] = start + 1
        else:  # random
            start = random.randrange(len(models))
        return models[start:] + models[:start]

    @staticmethod
    def _apply_param_action(body: dict[str, Any], param: str, action: tuple[str, Any]) -> None:
        """把一次参数自适应动作应用到请求体上（原地改）。"""
        kind, value = action
        if kind == "drop":
            body.pop(param, None)
        elif kind == "set":
            if param in body:
                body[param] = value
        elif kind == "rename":
            if param in body:
                body[value] = body.pop(param)

    def _apply_param_adaptations(self, target: ModelTarget, body: dict[str, Any]) -> None:
        """发请求前先应用已记住的自适应：不再白白撞一次 400。"""
        adaptations = self._param_adaptations.get((target.provider, target.model))
        if not adaptations:
            return
        for param, action in adaptations.items():
            self._apply_param_action(body, param, action)

    def _remember_param_adaptations(
        self,
        target: ModelTarget,
        named: list[tuple[str, tuple[str, Any]]],
        last_anonymous: tuple[str, tuple[str, Any]] | None,
    ) -> None:
        """记住一次成功调用里证实的参数处理。

        点名错误给出的处理逐条记；匿名 400 只记最后一步（去掉它才成功的那
        个参数）——前面几步只证明了「单去它们不够」，不能断定它们也被拒。
        """
        key = (target.provider, target.model)
        store = self._param_adaptations.setdefault(key, {})
        for param, action in named:
            store[param] = action
        if last_anonymous is not None:
            param, action = last_anonymous
            store[param] = action
        if store:
            logger.info(
                "模型 %s / %s 参数自适应已记住：%s",
                target.provider, target.model,
                ", ".join(f"{param}={action[0]}" for param, action in store.items()),
            )

    @staticmethod
    def _param_action_for_named(param: str, message: str) -> tuple[str, Any]:
        """错误点名某个参数时，决定怎么改它。"""
        if param == "max_tokens":
            # 新版 OpenAI 模型只认 max_completion_tokens；老端点反之。
            return ("rename", "max_completion_tokens")
        if param == "max_completion_tokens":
            return ("rename", "max_tokens")
        if param in ("temperature", "top_p", "frequency_penalty", "presence_penalty"):
            match = re.search(r"must be\s+(?:exactly\s+)?(-?\d+(?:\.\d+)?)", message, re.IGNORECASE)
            if match:
                return ("set", _parse_number(match.group(1)))
        return ("drop", None)

    @staticmethod
    def _error_param_and_message(data: Any, raw_text: str) -> tuple[str | None, str]:
        """从 400 错误里取 OpenAI 风格的 error.param 与 message。"""
        message = ""
        param_field: str | None = None
        if isinstance(data, dict):
            error = data.get("error")
            if isinstance(error, dict):
                raw_param = error.get("param")
                if isinstance(raw_param, str) and raw_param.strip():
                    param_field = raw_param.strip().lower()
                raw_message = error.get("message")
                if isinstance(raw_message, str):
                    message = raw_message
            elif isinstance(error, str):
                message = error
        if not message:
            message = (raw_text or "")[:4000]
        return param_field, message

    @staticmethod
    def _is_non_param_400(data: Any, raw_text: str) -> bool:
        """400 是否已明确与请求参数无关：点名了不可自适应的参数，或消息说明
        是模型不存在、key 无效、上下文超限这类原因。这类错误不瞎试，直接失败。
        """
        param_field, message = LLMClient._error_param_and_message(data, raw_text)
        if param_field is not None and param_field not in _ADAPTABLE_PARAMS:
            return True
        lowered = message.lower()
        if "model" in lowered and any(
            phrase in lowered
            for phrase in (
                "does not exist", "doesn't exist", "not found", "unknown model",
                "no such model", "invalid model",
            )
        ):
            return True
        return any(phrase in lowered for phrase in (
            "invalid api key", "incorrect api key", "authentication failed",
            "context length", "maximum context",
        ))

    @staticmethod
    def _parse_param_error(data: Any, raw_text: str) -> tuple[str, tuple[str, Any]] | None:
        """从 400 错误里解析被拒的参数与处理方式；解析不出返回 None。

        只认 OpenAI 风格的 error.param 与消息里点名的参数。
        """
        param_field, message = LLMClient._error_param_and_message(data, raw_text)
        haystack = message
        if param_field is not None:
            if param_field in _ADAPTABLE_PARAMS:
                return param_field, LLMClient._param_action_for_named(param_field, message)
            return None  # 点名了别的参数：不是采样/格式问题，不瞎试
        # "'temperature' must be 1" / "Unsupported value: 'temperature' must be 1"
        match = re.search(
            r"['\"]?([a-z_][a-z0-9_]*)['\"]?\s+must be\s+(?:exactly\s+)?(-?\d+(?:\.\d+)?)",
            haystack, re.IGNORECASE,
        )
        if match and match.group(1).lower() in _ADAPTABLE_PARAMS:
            param = match.group(1).lower()
            return param, LLMClient._param_action_for_named(param, match.group(0))
        # "'temperature' is not supported" / "unsupported parameter: temperature"
        for pattern in (
            r"['\"]([a-z_][a-z0-9_]*)['\"]\s+(?:is\s+)?not supported",
            r"(?:unknown|unsupported|invalid)\s+parameter:?\s*['\"]?([a-z_][a-z0-9_]*)",
            r"parameter\s+['\"]([a-z_][a-z0-9_]*)['\"]\s+(?:is\s+)?(?:not supported|unsupported|unknown)",
        ):
            match = re.search(pattern, haystack, re.IGNORECASE)
            if match and match.group(1).lower() in _ADAPTABLE_PARAMS:
                param = match.group(1).lower()
                return param, LLMClient._param_action_for_named(param, match.group(0))
        return None

    def _adapt_body_for_400(
        self, target: ModelTarget, body: dict[str, Any], data: Any, raw_text: str,
    ) -> tuple[dict[str, Any], tuple[str, tuple[str, Any]], bool] | None:
        """400 时尝试把请求体改成上游能接受的样子。

        返回 (新请求体, 本步学到的 (参数, 动作), 是否点名错误)；无法适配时
        返回 None。点名错误优先于匿名序列；已确认与参数无关的 400 与含
        工具字样的匿名 400 不在这里瞎试，留给原有路径处理。
        """
        if self._is_non_param_400(data, raw_text):
            return None
        parsed = self._parse_param_error(data, raw_text)
        if parsed is not None:
            param, action = parsed
            if param not in body:
                return None
            new_body = dict(body)
            self._apply_param_action(new_body, param, action)
            return new_body, (param, action), True
        lowered = (raw_text or "")[:4000].lower()
        if "tool" in lowered or "function" in lowered:
            return None
        for param in _PARAM_ADAPT_ORDER:
            if param in body:
                new_body = dict(body)
                del new_body[param]
                return new_body, (param, ("drop", None)), False
        return None

    async def _call_single(
        self,
        target: ModelTarget,
        task: str,
        payload: dict[str, Any],
        *,
        on_success: Callable[[Any], Any],
        allow_tool_unsupported: bool,
        audit: CompletionAudit | None = None,
        retries: int | None = None,
    ) -> Any:
        """用指定模型调一次（失败时按 ``retries`` 退避重试，默认 ``max_retries``）。

        ``allow_tool_unsupported`` 为 True 时把「不支持工具」的 4xx 转成
        :class:`ToolUnsupported` 并记住，后续不再白试。

        参数自适应：上游以 400 拒绝请求时，先看错误是否点名了某个参数
        （``error.param`` 或消息里的参数名），点名了就去掉它或按错误要求
        改值（temperature 必须是 1 就置 1；max_tokens 被拒就换成
        max_completion_tokens），同一模型上重试；错误没点名参数时，按
        temperature → top_p → frequency_penalty → presence_penalty 的固定
        顺序逐个去掉采样类参数重试。单次调用里自适应重试最多 3 次，成功后
        把证实的处理按 (provider, model) 记在内存里（与 ``_no_tools`` 同一
        模式），下次调用一开始就不发这些参数；全部试完还 400 就抛最初的
        400，不掩盖真实原因。400 不走模型池降级。
        """
        model = target.model
        client = await self._get_client(target)
        body = {**payload, "model": model}
        self._apply_param_adaptations(target, body)
        retries = self.config.max_retries if retries is None else retries
        last_error: Exception | None = None
        # 自适应序列里第一次的 400：全部试完还失败时抛它，不掩盖真实原因。
        original_400: LLMResponseError | None = None
        named_adaptations: list[tuple[str, tuple[str, Any]]] = []
        last_anonymous: tuple[str, tuple[str, Any]] | None = None
        attempt = 0
        adaptive = 0
        while True:
            denial = self.budget.denial(task)
            if denial is not None:
                # 已熔断：不再发起新请求，也不按 max_retries 继续烧
                raise LLMBudgetExceeded(denial)
            started = time.perf_counter()
            try:
                with _private_http_logs():
                    resp = await client.post("/chat/completions", json=body)
            except asyncio.CancelledError:
                # 策划外层等待到期取消在途请求，也是一笔实际尝试。取消仍向上传播。
                if audit is not None:
                    await self._record_usage(task, model, None, started, ok=False, provider=target.provider, audit=audit)
                raise
            except httpx.HTTPError as exc:
                # 网络/超时层失败：这次尝试没有响应，token 记 NULL
                await self._record_usage(
                    task, model, None, started, ok=False, provider=target.provider, audit=audit
                )
                last_error = exc
            else:
                try:
                    data: Any = resp.json()
                except ValueError:
                    data = None
                if resp.status_code >= 400:
                    # 429/5xx 也可能带 usage 计费信息，能读到就记上
                    await self._record_usage(
                        task, model, data, started, ok=False, provider=target.provider, audit=audit
                    )
                    text = resp.text[:300]
                    if resp.status_code == 400:
                        adapted = self._adapt_body_for_400(target, body, data, resp.text)
                        if adapted is not None and adaptive < _MAX_PARAM_ADAPTATIONS:
                            if original_400 is None:
                                original_400 = LLMResponseError(
                                    f"LLM 返回 {resp.status_code}: {text}", status=resp.status_code
                                )
                            new_body, learned_entry, is_named = adapted
                            if is_named:
                                named_adaptations.append(learned_entry)
                            else:
                                last_anonymous = learned_entry
                            body = new_body
                            adaptive += 1
                            continue
                        if original_400 is not None:
                            # 自适应已耗尽或无法再适配：抛最初的 400
                            raise original_400
                    if allow_tool_unsupported and resp.status_code in (400, 404, 422, 501):
                        lowered = text.lower()
                        if "tool" in lowered or "function" in lowered or "unsupported" in lowered:
                            if self.config.providers is None:
                                self._tools_unsupported = True
                            else:
                                self._no_tools.add((target.provider, model))
                            raise ToolUnsupported(f"模型不支持工具调用：{text}")
                    quota = (resp.status_code == 403
                             and bool(_QUOTA_403_RE.search(resp.text[:2000])))
                    error: Exception = LLMResponseError(
                        f"LLM 返回 {resp.status_code}: {text}", status=resp.status_code,
                        quota=quota,
                        retry_after=_parse_retry_after(resp.headers.get("retry-after")),
                    )
                    if not is_retryable_status(resp.status_code) and not quota:
                        # 401/404/普通 403 这类配置错误重试也没用，直接失败；
                        # 403 额度类走可切换路径：切下一个模型，不在本模型重试。
                        raise error
                    last_error = error
                else:
                    choices = (data.get("choices") if isinstance(data, dict) else None) or []
                    try:
                        if not choices:
                            raise LLMInvalidResponse("LLM 响应缺少 choices")
                        result = on_success(data)
                    except LLMInvalidResponse as exc:
                        await self._record_usage(
                            task, model, data, started, ok=False, provider=target.provider, audit=audit
                        )
                        last_error = exc
                    else:
                        await self._record_usage(
                            task, model, data, started, ok=True, provider=target.provider, audit=audit
                        )
                        if named_adaptations or last_anonymous is not None:
                            self._remember_param_adaptations(target, named_adaptations, last_anonymous)
                        return result
            if attempt >= retries:
                break
            delay = retry_delay(attempt, self._retry_delays)
            log_result(logger, "LLM", None, "retry", request_result_code(last_error), batch=True,
                       task=task, provider=target.provider, model=model, attempt=attempt + 1, delay_s=delay,
                       **error_diagnostic(last_error))
            await asyncio.sleep(delay)
            attempt += 1
        raise LLMError(f"LLM 调用最终失败: {last_error}") from last_error

    async def _record_usage(
        self,
        task: str,
        model: str,
        data: Any,
        started: float,
        *,
        ok: bool,
        provider: str = "",
        audit: CompletionAudit | None = None,
    ) -> None:
        """写一条用量；没配回调或写失败都只记 debug，绝不影响调用结果。

        同时把这次尝试记进预算台账（成功失败都算一次）。
        """
        prompt, completion, total = usage_from_response(data)
        self.budget.record(
            task,
            provider=provider,
            model=model,
            prompt_tokens=prompt,
            completion_tokens=completion,
        )
        if audit is not None:
            audit.usage_id = None
            audit.completion_tokens = completion
            choices = data.get("choices") if ok and isinstance(data, dict) else None
            finish = choices[0].get("finish_reason") if choices and isinstance(choices[0], dict) else None
            # 兼容端点可能给出任意正文；只保存已知结束标记。
            known = ("stop", "length", "content_filter", "tool_calls", "function_call", "max_tokens")
            audit.finish_reason = finish if finish in known else "other" if finish is not None else None
        recorder = self._usage_recorder
        if recorder is None:
            return
        usage = LLMUsage(
            ts=time.time(),
            task=task,
            model=model,
            prompt_tokens=prompt,
            completion_tokens=completion,
            total_tokens=total,
            latency_ms=max(0, int((time.perf_counter() - started) * 1000)),
            ok=ok,
        )
        try:
            result = recorder(usage)
            if inspect.isawaitable(result):
                result = await result
            if audit is not None and type(result) is int:
                audit.usage_id = result
        except Exception as exc:  # noqa: BLE001 - 统计失败不能影响主流程
            logger.debug("LLM 用量记录失败：%s", exc)


def make_usage_recorder(store: Any) -> UsageRecorder | None:
    """把 store 包成用量回调；``store`` 没有用量表（或测试用的假 store）时返回 None。

    回调对象带 ``store`` 属性，:class:`LLMClient` 据此建立同库的预算台账。
    """
    add = getattr(store, "add_llm_usage", None)
    if not callable(add):
        return None

    def record(usage: LLMUsage) -> int:
        return add(
            task=usage.task,
            model=usage.model,
            prompt_tokens=usage.prompt_tokens,
            completion_tokens=usage.completion_tokens,
            latency_ms=usage.latency_ms,
            ok=usage.ok,
            ts=usage.ts,
        )

    record.store = store  # type: ignore[attr-defined] - 预算闸从这里取库
    return record


def parse_json_payload(text: str) -> Any:
    """尽力从模型输出里解析 JSON：支持 ``` 代码块包裹和前后废话。"""
    text = (text or "").strip()
    if not text:
        return None
    block = _JSON_BLOCK.search(text)
    if block:
        text = block.group(1).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    # 退化：取第一个 [ 或 { 到最后一个 ] 或 }
    start = min((i for i in (text.find("["), text.find("{")) if i >= 0), default=-1)
    if start >= 0:
        end = max(text.rfind("]"), text.rfind("}"))
        if end > start:
            try:
                return json.loads(text[start : end + 1])
            except json.JSONDecodeError:
                return None
    return None


# ----------------------------------------------------------------------
# DSML 文本工具调用
# ----------------------------------------------------------------------
# 上游（DeepSeek 系）有时不吐结构化 tool_calls，而是把调用写成 content 里的
# 标签文本。标签的竖线可能是全角 ｜、数量也不固定，这里一律宽松匹配：
#   <｜｜DSML｜｜ calls>      块边界
#   <｜｜DSML｜｜ invoke ...> 一次工具调用
#   <｜｜DSML｜｜ parameter ...> 一个参数
_DSML_TAG_RE = re.compile(
    r"<\s*(?P<closing>/?)\s*[|｜]*\s*DSML\s*[|｜]*\s*"
    r"(?P<name>calls|invoke|parameter)\b(?P<attrs>[^<>]*)>",
    re.IGNORECASE,
)
# 「疑似 DSML 痕迹」：只要看到这个词就不让原文漏到出站消息里。
# 标签竖线可能是全角、也可能被拆条从中间切断，所以不依赖具体标签形态；
# 大写 DSML 在正常中文聊天里几乎不会自然出现，按出现即处理。
_DSML_HINT_RE = re.compile(r"DSML")
# 模型偶发用 HTML 式换行代替真换行：出站前统一归一成真换行，再走既有断句。
# 与 qzone 适配器同款写法（那里是单行场景，把换行折成空格）；这里要的是真换行。
_BR_RE = re.compile(r"<br\s*/?>", re.I)
_DSML_ATTR_RE = re.compile(r"(\w+)\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^\s\"'>]+))")


def _dsml_attrs(raw: str) -> dict[str, str]:
    """解析标签属性（``name="x" string="true"``）；容忍单/双/无引号。"""
    attrs: dict[str, str] = {}
    for match in _DSML_ATTR_RE.finditer(raw or ""):
        value = next((group for group in match.groups()[1:] if group is not None), "")
        attrs[match.group(1).lower()] = value
    return attrs


def _dsml_value(raw: str, attrs: dict[str, str]) -> Any:
    """按 ``string`` 属性解释参数值：true 原样字符串，false 按 JSON 解析。

    解析失败不抛异常：按原文字符串回传并记 warning，让工具层自己去报参数问题。
    """
    text = (raw or "").strip()
    flag = str(attrs.get("string", "")).strip().lower()
    if flag in ("true", "1", "yes"):
        return text
    if not text:
        return ""
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        if flag in ("false", "0", "no"):
            logger.warning("DSML 参数按 JSON 解析失败，按字符串回传：%r", text[:80])
        return text


def parse_dsml_calls(text: str) -> tuple[list[dict[str, Any]], str]:
    """把 content 里的 DSML 文本调用解析成结构化 tool_calls。

    返回 ``(调用列表, 块外正常文本)``。调用形如::

        {"id": "dsml_call_1", "type": "function",
         "function": {"name": "adapter_call", "arguments": '{"action": ...}'}}

    一个 calls 块可含多个 invoke，全部转换；块内无法识别的部分丢弃。
    没有闭合的 calls 块视为畸形：已完整闭合的 invoke 仍然保留，块尾文本丢弃。
    本函数不抛异常。
    """
    calls: list[dict[str, Any]] = []
    if not text or not _DSML_HINT_RE.search(text):
        return calls, text

    kept: list[str] = []
    cursor = 0
    inside = False
    invoke: dict[str, Any] | None = None
    param: dict[str, Any] | None = None

    def flush_param(end: int) -> None:
        nonlocal param
        if param is None:
            return
        name = str(param.get("name") or "").strip()
        if invoke is not None and name:
            invoke["args"][name] = _dsml_value(text[param["start"] : end], param["attrs"])
        elif not name:
            logger.warning("DSML parameter 缺少 name，已忽略")
        param = None

    def flush_invoke() -> None:
        nonlocal invoke
        if invoke is None:
            return
        name = str(invoke.get("name") or "").strip()
        if name:
            calls.append(
                {
                    "id": f"dsml_call_{len(calls) + 1}",
                    "type": "function",
                    "function": {
                        "name": name,
                        "arguments": json.dumps(invoke["args"], ensure_ascii=False),
                    },
                }
            )
        else:
            logger.warning("DSML invoke 缺少 name，已忽略")
        invoke = None

    for match in _DSML_TAG_RE.finditer(text):
        if not inside:
            kept.append(text[cursor:match.start()])
        cursor = match.end()
        closing = bool(match.group("closing"))
        name = match.group("name").lower()
        attrs = _dsml_attrs(match.group("attrs"))
        if name == "calls":
            if closing:
                if inside:
                    flush_param(match.start())
                    flush_invoke()
                inside = False
            else:
                if inside:
                    # 嵌套 calls：按新块处理，上一块的完成部分照常保留
                    logger.warning("DSML calls 块嵌套，按新一轮处理")
                    flush_param(match.start())
                    flush_invoke()
                inside = True
        elif name == "invoke":
            if not inside:
                continue
            flush_param(match.start())
            flush_invoke()
            if not closing:
                invoke = {"name": str(attrs.get("name") or "").strip(), "args": {}}
        elif name == "parameter":
            if not inside or invoke is None:
                continue
            flush_param(match.start())
            if not closing:
                param = {
                    "name": str(attrs.get("name") or "").strip(),
                    "attrs": attrs,
                    "start": match.end(),
                }
    if inside:
        # 块没有闭合：块尾一律丢弃，宁可少说话也不让 DSML 文本漏出去
        logger.warning("DSML calls 块没有闭合，块尾文本已丢弃")
        flush_param(len(text))
        flush_invoke()
    else:
        kept.append(text[cursor:])
    return calls, "".join(kept)


def strip_dsml(text: str) -> str:
    """剥除回复里的任何 DSML 片段（含残缺/畸形块），出站前的最后一道闸。

    没有 DSML 痕迹时原样返回；整条只有畸形 DSML 块时返回空串，交给调用方
    走沉默/空回复路径。不抛异常。

    模型偶发写的 ``<br>``（含 ``<br/>``、``<br />``、大小写不限）先归一成
    真换行，再走既有断句；没有 ``<br>`` 时这一步不改原文。
    """
    if not text:
        return text
    text = _BR_RE.sub("\n", text)
    if not _DSML_HINT_RE.search(text):
        return text
    _calls, cleaned = parse_dsml_calls(text)
    # 块外孤立的完整标签（如拆条后的 ``</... parameter>``）
    cleaned = _DSML_TAG_RE.sub("", cleaned)
    if _DSML_HINT_RE.search(cleaned):
        # 残缺标签没法可靠判断边界：含 DSML 字样的整行丢弃，其余行照常保留
        logger.warning("出站文本里有不完整的 DSML 残片，含残片的行已丢弃")
        cleaned = "\n".join(
            line for line in cleaned.splitlines() if not _DSML_HINT_RE.search(line)
        )
    cleaned = re.sub(r"[ \t]+\n", "\n", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def normalize_dsml_message(message: dict[str, Any]) -> dict[str, Any]:
    """把模型响应 message 里的 DSML 文本调用合并进结构化 ``tool_calls``。

    - 解析出的调用追加到已有 ``tool_calls`` 后面（ID 用 ``dsml_call_N``）；
    - ``content`` 只保留块外正常文本；
    - 没有可解析的调用但存在 DSML 痕迹：只剥除并记 warning，不抛异常。
    """
    if not isinstance(message, dict):
        return message
    content = message.get("content")
    if not isinstance(content, str) or not _DSML_HINT_RE.search(content):
        return message
    calls, cleaned = parse_dsml_calls(content)
    cleaned = strip_dsml(cleaned) if _DSML_HINT_RE.search(cleaned) else cleaned
    updated = dict(message)
    updated["content"] = cleaned
    if calls:
        existing = list(message.get("tool_calls") or [])
        updated["tool_calls"] = [*existing, *calls]
        logger.info("从 content 中解析出 %s 个 DSML 工具调用", len(calls))
    else:
        logger.warning("content 里有 DSML 片段但没有可用调用，已剥除")
    return updated
