"""SnowLuma（OneBot v11）适配器。

- 正向 WebSocket 连接 OneBot v11 的 WS 服务（可配置 access_token）
- 通过 HTTP API 发送消息（send_group_msg / send_private_msg）
- 自动重连（指数退避）；WS 层 ping/pong 由 websockets 库负责，另可选 HTTP 心跳探测

OneBot v11 事件结构参考：post_type=message，message_type=group/private，
sender 里有 user_id / nickname，message 可能是字符串或消息段数组。
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
from pathlib import Path
from typing import Any, Mapping

import httpx

try:  # websockets 13+ 的新版客户端 API
    from websockets.asyncio.client import connect as ws_connect
except ImportError:  # pragma: no cover - 兼容旧版
    from websockets.client import connect as ws_connect  # type: ignore

from .base import (
    SEND_STICKER,
    BaseAdapter,
    CapabilityError,
    CapabilityNotSupported,
    EventCallback,
    MessageEvent,
    Segment,
    as_segment,
    render_segments,
    segment_mentions,
    sticker_native_ref,
)
from .platform import KIND_NOTICE, KIND_REQUEST, PlatformEvent
from .qzone import QzoneClient

logger = logging.getLogger(__name__)

_RECONNECT_MIN = 1.0
_RECONNECT_MAX = 60.0

# OneBot HTTP 调用超时：普通接口 20 秒足够，卡死能早暴露；带媒体段
# （视频/文件/语音/大图）的发送要等协议端先下载或接收内联字节、再上传
# QQ，16.5MB 视频实测 20 秒不够（2026-12-23 链接解析视频发不出）。
# 媒体类单独放宽到 120 秒，不把所有接口一起放宽掩盖真卡死。
_API_TIMEOUT_SECONDS = 20.0
_MEDIA_TIMEOUT_SECONDS = 120.0
# 图片段内联字节超过这个量级（base64 字符数）才算大图走长超时，
# 小图/表情仍走普通超时。
_LARGE_INLINE_IMAGE_CHARS = 1_000_000
_MEDIA_SEGMENT_TYPES = frozenset({"video", "file", "record"})


def _exc_detail(exc: BaseException) -> str:
    """异常的日志友好描述：httpx 超时类异常 str 为空，只剩冒号后空白看不出原因。"""
    text = str(exc).strip()
    return f"{type(exc).__name__}：{text}" if text else type(exc).__name__


def _needs_media_timeout(action: str, params: Mapping[str, Any] | None) -> bool:
    """这次调用是否要等协议端搬媒体：上传接口，或消息里带视频/文件/语音/大图段。"""
    if action.startswith("upload_"):
        return True
    stack: list[Any] = [params or {}]
    depth = 0
    while stack and depth < 8:
        depth += 1
        next_level: list[Any] = []
        for node in stack:
            if isinstance(node, Mapping):
                seg_type = node.get("type")
                if seg_type in _MEDIA_SEGMENT_TYPES:
                    return True
                if seg_type in ("image", "mface"):
                    data = node.get("data")
                    if isinstance(data, Mapping):
                        for key in ("file", "url", "base64"):
                            value = data.get(key)
                            if isinstance(value, str) and len(value) > _LARGE_INLINE_IMAGE_CHARS:
                                return True
                next_level.extend(node.values())
            elif isinstance(node, (list, tuple)):
                next_level.extend(node)
            elif isinstance(node, str) and any(
                f"[CQ:{kind}" in node for kind in _MEDIA_SEGMENT_TYPES
            ):
                return True
        stack = next_level
    return False

# 合并转发入站展开的护栏：嵌套限深、节点数与总长限幅，超了明说截断，
# 不让一条转发把上下文塞爆；取不到内容时降级为带 id 的占位，不编。
_FORWARD_MAX_DEPTH = 2
_FORWARD_MAX_NODES = 60
_FORWARD_MAX_CHARS = 4000
_FORWARD_TIMEOUT_SECONDS = 10.0

# 网关目录里的空间动作名 -> 适配器能力名（发说说走 OneBot 扩展 send_qzone_msg，不在此列）
_QZONE_ACTIONS = {
    "qzone_feeds": "qzone.feeds",
    "qzone_my_comments": "qzone.my_comments",
    "qzone_like": "qzone.like",
    "qzone_comment": "qzone.comment",
    "qzone_reply": "qzone.reply",
}


class SnowLumaAdapter(BaseAdapter):
    """OneBot v11 正向 WS + HTTP API。"""

    name = "snowluma"

    # SnowLuma 在 OneBot v11 之外的扩展动作，以及经 get_cookies 直调的空间接口
    capabilities = frozenset(
        {
            "message.emoji_like",
            "message.transcribe",
            "message.voice",
            SEND_STICKER,
            "qzone.publish",
            "qzone.feeds",
            "qzone.like",
            "qzone.comment",
            "qzone.my_comments",
            "qzone.reply",
        }
    )
    capability_config_keys = {
        "message.emoji_like": "emoji_like",
        "message.voice": "voice",
        "message.transcribe": "transcribe",
        SEND_STICKER: "sticker",
        "qzone.publish": "qzone",
        # 空间只读能力共用一个开关；写操作各自独立，默认全关
        "qzone.feeds": "feeds",
        "qzone.my_comments": "feeds",
        "qzone.like": "like",
        "qzone.comment": "comment",
        "qzone.reply": "reply",
    }
    # 配置未写开关时的默认值：贴表情与空间只读默认开，其余（对外写操作）默认关
    capability_defaults = {
        "qzone.publish": False,
        "qzone.like": False,
        "qzone.comment": False,
        "qzone.reply": False,
    }

    def __init__(
        self,
        ws_url: str = "ws://127.0.0.1:3001",
        http_url: str = "http://127.0.0.1:3000",
        access_token: str = "",
        self_id: str | int | None = None,
        reconnect: bool = True,
        http_client: httpx.AsyncClient | None = None,
        qzone_client: QzoneClient | None = None,
    ):
        self.ws_url = ws_url
        self.http_url = http_url.rstrip("/")
        self.access_token = access_token
        self.self_id = str(self_id) if self_id not in (None, "") else None
        self.reconnect = reconnect
        self._client = http_client
        self._owns_client = http_client is None
        # 空间接口客户端：缺省惰性创建，登录态 Cookie 由 get_cookies 取
        self._qzone = qzone_client
        self._owns_qzone = qzone_client is None
        self._stop = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._on_event: EventCallback | None = None
        self._ws: Any = None
        # 记录 bot 自己发出的消息 id，用于识别“回复 bot”
        self._bot_message_ids: set[str] = set()
        # 统计信息，便于调试
        self.reconnect_count = 0

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    @property
    def connected(self) -> bool:
        """只读连接状态；重连等待期间不把已断开的 WS 算作在线。"""
        return self._ws is not None and self._ws.state.name == "OPEN"

    async def start(self, on_event: EventCallback) -> None:
        """连接并持续收事件；返回意味着已 stop。"""
        self._on_event = on_event
        self._stop.clear()
        delay = _RECONNECT_MIN
        while not self._stop.is_set():
            try:
                await self._run_once()
                delay = _RECONNECT_MIN
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 连接错误需要重试
                if self._stop.is_set():
                    break
                logger.warning("SnowLuma WS 断开：%s（%.0fs 后重连）", exc, delay)
            if not self.reconnect or self._stop.is_set():
                break
            self.reconnect_count += 1
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass
            delay = min(delay * 2, _RECONNECT_MAX)

    async def _run_once(self) -> None:
        headers = {"Authorization": f"Bearer {self.access_token}"} if self.access_token else None
        async with ws_connect(
            self.ws_url,
            additional_headers=headers,
            ping_interval=20,
            ping_timeout=20,
            max_size=None,
        ) as ws:
            self._ws = ws
            logger.info("SnowLuma WS 已连接：%s", self.ws_url)
            async for message in ws:
                if self._stop.is_set():
                    break
                try:
                    await self._handle_raw(message)
                except Exception as exc:  # noqa: BLE001 - 单条事件解析失败不能断连接
                    logger.warning("处理 OneBot 事件失败：%s", exc)
        self._ws = None

    async def stop(self) -> None:
        self._stop.set()
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:  # noqa: BLE001
                pass
            self._ws = None
        if self._task is not None:
            self._task.cancel()
            self._task = None
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None
        if self._owns_qzone and self._qzone is not None:
            await self._qzone.aclose()
            self._qzone = None

    # ------------------------------------------------------------------
    # 事件解析
    # ------------------------------------------------------------------

    async def _handle_raw(self, raw: Any) -> None:
        if isinstance(raw, (bytes, bytearray)):
            raw = raw.decode("utf-8", errors="replace")
        if isinstance(raw, str):
            data = json.loads(raw)
        else:
            data = raw
        if not isinstance(data, dict):
            return
        # 先记录 bot 自己的消息 id（OneBot 若回显自身消息）
        if data.get("post_type") == "message" and data.get("user_id") is not None:
            effective_self = self.self_id or (str(data["self_id"]) if data.get("self_id") is not None else None)
            if effective_self is not None and str(data["user_id"]) == effective_self:
                if data.get("message_id") is not None:
                    self._bot_message_ids.add(str(data["message_id"]))
        event = parse_onebot_event(data, self_id=self.self_id)
        if event is None:
            # 非消息事件：notice / request 归一成统一平台事件；心跳等直接忽略
            await self._dispatch_platform_event(data)
            return
        if event.reply_to_id and event.reply_to_id in self._bot_message_ids:
            event.mentions_bot = True
            event.reply_sender_id = "__bot__"
        await self._expand_inbound(event)
        if self._on_event is not None:
            await self._on_event(event)

    async def _expand_inbound(self, event: MessageEvent) -> None:
        """入站展开合并转发：调 get_forward_msg 把节点正文写进段投影。

        展开结果进 ``event.text``，上下文、流水与记忆看到的都是正文，
        不是 ``[forward]`` 占位符。失败只降级占位，绝不挡住消息本身。
        """
        forwards = [seg for seg in event.segments if seg.type == "forward"]
        if not forwards:
            return
        budget = {"chars": _FORWARD_MAX_CHARS, "nodes": _FORWARD_MAX_NODES}
        for segment in forwards:
            forward_id = str(segment.data.get("id") or "")
            segment["data"]["render_text"] = await self._expand_forward(
                forward_id, depth=0, seen=set(), budget=budget
            )
        event.text = render_segments(event.segments).strip()

    async def _expand_forward(
        self, forward_id: str, *, depth: int, seen: set[str], budget: dict[str, int]
    ) -> str:
        """一条合并转发 -> 可读正文；嵌套递归、限深限长、失败降级。"""
        if not forward_id:
            return "[合并转发：缺少 id，内容未能展开]"
        if forward_id in seen:
            return f"[合并转发 id={forward_id}：与上层重复，未再展开]"
        if depth > _FORWARD_MAX_DEPTH:
            return f"[合并转发 id={forward_id}：嵌套过深，未展开]"
        try:
            payload = await asyncio.wait_for(
                self.call_api("get_forward_msg", {"id": forward_id}),
                timeout=_FORWARD_TIMEOUT_SECONDS,
            )
        except Exception as exc:  # noqa: BLE001 - 展开失败只降级，不挡消息
            logger.warning("合并转发展开失败 id=%s：%s", forward_id, exc)
            return f"[合并转发 id={forward_id}：内容获取失败，未能展开]"
        nodes = _forward_nodes(payload)
        if not nodes:
            return f"[合并转发 id={forward_id}：内容为空，未能展开]"
        seen = seen | {forward_id}
        lines = [f"[合并转发，共 {len(nodes)} 条]"]
        omitted = 0
        for node in nodes:
            if budget["nodes"] <= 0 or budget["chars"] <= 0:
                omitted += 1
                continue
            budget["nodes"] -= 1
            name, uin, content = _forward_node_parts(node)
            body = await self._render_forward_content(
                content, depth=depth, seen=seen, budget=budget
            )
            who = name or uin or "某人"
            if name and uin and uin != name:
                who = f"{name}（{uin}）"
            line = f"{who}：{body or '[空消息]'}"
            if len(line) > budget["chars"]:
                line = line[: budget["chars"]].rstrip() + "…（合并转发过长，后续内容已截断）"
                budget["chars"] = 0
            else:
                budget["chars"] -= len(line) + 1
            lines.append(line)
        if omitted:
            lines.append(f"……另有 {omitted} 条未展开（超出展开上限）")
        return "\n".join(lines)

    async def _render_forward_content(
        self, content: Any, *, depth: int, seen: set[str], budget: dict[str, int]
    ) -> str:
        """转发节点的内容 -> 正文；非文本段给占位，嵌套转发递归展开。"""
        if isinstance(content, str):
            segments = onebot_message_segments(content)
            if not segments:
                return content.strip()
        elif isinstance(content, list):
            segments = onebot_message_segments(content)
        elif isinstance(content, dict):
            segments = onebot_message_segments([content])
        else:
            return ""
        parts: list[str] = []
        for segment in segments:
            if segment.type == "forward":
                parts.append(
                    await self._expand_forward(
                        str(segment.data.get("id") or ""),
                        depth=depth + 1,
                        seen=seen,
                        budget=budget,
                    )
                )
            else:
                parts.append(segment.render())
        return "".join(parts).strip()

    async def _dispatch_platform_event(self, data: dict[str, Any]) -> None:
        """把 notice / request 交给核心入口；自身引发的事件在入口过滤。

        入口过滤放在这里也放在核心（双保险）：这里能拿到协议端的 self_id，
        核心层则不依赖适配器是否传对。meta_event 的心跳没有语义，直接丢弃。
        """
        callback = self.platform_event_callback
        if callback is None:
            return
        event = parse_onebot_platform_event(data, self_id=self.self_id)
        if event is None:
            return
        await callback(event)

    # ------------------------------------------------------------------
    # 发送
    # ------------------------------------------------------------------

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            headers = {"Authorization": f"Bearer {self.access_token}"} if self.access_token else {}
            self._client = httpx.AsyncClient(
                base_url=self.http_url, timeout=_API_TIMEOUT_SECONDS, headers=headers
            )
            self._owns_client = True
        return self._client

    async def call_api(
        self,
        action: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """调用 OneBot v11 HTTP API。

        超时默认按 payload 判：带媒体段/上传接口走长超时（协议端要下载、
        上传），其余走普通超时；调用方显式传 ``timeout`` 时以它为准。
        """
        if timeout is None:
            timeout = (
                _MEDIA_TIMEOUT_SECONDS
                if _needs_media_timeout(action, params)
                else _API_TIMEOUT_SECONDS
            )
        client = await self._get_client()
        resp = await client.post(f"/{action}", json=params or {}, timeout=timeout)
        resp.raise_for_status()
        payload = resp.json()
        if isinstance(payload, dict) and payload.get("status") == "failed":
            raise RuntimeError(f"OneBot API {action} 失败：{payload}")
        return payload if isinstance(payload, dict) else {"data": payload}

    async def resolve_image_source(self, segment: Mapping[str, Any]) -> Mapping[str, Any] | None:
        """用 OneBot 文件标识补取图源；不让协议端代抓 URL，也不读它的缓存路径。"""
        seg = as_segment(segment)
        data = seg.data
        if seg.type == "sticker":
            ref = data.get("native_ref")
            if not isinstance(ref, Mapping) or ref.get("kind") != "mface":
                return None
            data = ref.get("data")
        elif seg.type != "image":
            return None
        if not isinstance(data, Mapping) or (file_id := _onebot_image_id(data)) is None:
            return None
        try:
            response = await self.call_api("get_image", {"file": file_id})
        except (httpx.HTTPError, RuntimeError, ValueError):
            return None
        result = response.get("data")
        if not isinstance(result, Mapping):
            return None
        return _inline_image_sources(result) or None

    async def call_action(
        self,
        name: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> Any:
        """通用动作通道：动作名原样作为 OneBot 接口名，走现有 HTTP 通道。

        风险分级、冷却与审计都由核心层（``rubenbot.gateway``）负责，这里
        只做协议层调用；失败抛 :class:`CapabilityError`（带上游信息），
        由网关收敛成给模型看的错误摘要。
        """
        action = str(name or "").strip()
        if not action:
            raise CapabilityError("动作名不能为空")
        # QQ 空间互动不是 OneBot 接口：目录里的 qzone_* 动作分派到空间能力，
        # 能力开关由网关按目录的 capability 绑定门控（见 gateway/service.py）
        capability = _QZONE_ACTIONS.get(action)
        if capability is not None:
            return await self._qzone_capability(capability, **dict(params or {}))
        try:
            payload = await self.call_api(action, dict(params or {}), timeout=timeout)
        except Exception as exc:  # noqa: BLE001 - 网关负责把失败原因回给模型
            raise CapabilityError(f"{action} 失败：{_exc_detail(exc)}") from exc
        return payload.get("data", payload) if isinstance(payload, dict) else payload


    async def send(self, chat_id: str, segments: list[Segment], *, chat_type: str = "group") -> str | None:
        action = "send_private_msg" if chat_type == "private" else "send_group_msg"
        key = "user_id" if chat_type == "private" else "group_id"
        payload = await self.call_api(
            action,
            {key: _to_id(chat_id), "message": [segment_to_onebot(s) for s in segments]},
        )
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        message_id = data.get("message_id")
        if message_id is None:
            return None
        message_id = str(message_id)
        self._bot_message_ids.add(message_id)
        # 简单裁剪，避免无限增长
        if len(self._bot_message_ids) > 500:
            self._bot_message_ids = set(list(self._bot_message_ids)[-250:])
        return message_id

    async def send_file(self, chat_id: str, filename: str, content: bytes, *, chat_type: str) -> None:
        # 协议端（SnowLuma 容器）读不到本机路径，实测传路径报 ENOENT；
        # 用 base64 内联来源，实测 upload_private_file 可成功发布为 file 段。
        private = chat_type == "private"
        await self.call_api("upload_private_file" if private else "upload_group_file", {
            "user_id" if private else "group_id": _to_id(chat_id),
            "name": filename, "file": _inline_bytes(content),
        })

    async def heartbeat(self) -> bool:
        """可选 HTTP 心跳探测：get_status 是否可用。"""
        try:
            data = await self.call_api("get_status", {})
            return bool(data)
        except Exception:  # noqa: BLE001
            return False

    async def refresh_identities(
        self, *, chat_id: str | None = None, person_id: str | None = None
    ) -> list[dict[str, str]]:
        """读取 OneBot 展示信息，返回 WebUI 身份缓存可消费的统一行。

        不下载头像。指定群和用户时只取这名成员的名片，不枚举全群。
        """
        uid = str(person_id or "").removeprefix("snowluma:")
        gid = str(chat_id or "").removeprefix("group:")
        if uid and gid:
            payload = await self.call_api("get_group_member_info", {"group_id": _to_id(gid), "user_id": _to_id(uid)})
            data = payload.get("data") or {}
            return [{"id": uid, "kind": "user", "group_id": gid, "name": data.get("card") or data.get("nickname") or ""}]
        if uid:
            payload = await self.call_api("get_stranger_info", {"user_id": _to_id(uid)})
            return [{"id": uid, "kind": "user", "name": (payload.get("data") or {}).get("nickname") or ""}]
        if gid:
            payload = await self.call_api("get_group_info", {"group_id": _to_id(gid)})
            return [{"id": gid, "kind": "group", "name": (payload.get("data") or {}).get("group_name") or ""}]
        payload = await self.call_api("get_group_list", {})
        return [{"id": str(row["group_id"]), "kind": "group", "name": row.get("group_name") or ""}
                for row in (payload.get("data") or []) if isinstance(row, dict) and row.get("group_id")]

    # ------------------------------------------------------------------
    # 平台能力
    # ------------------------------------------------------------------

    async def call_capability(self, name: str, **kwargs: Any) -> Any:
        """调用 SnowLuma 扩展动作；失败统一抛 :class:`CapabilityError`。"""
        if name == "message.voice":
            return await self._send_voice(kwargs)
        if name == "message.transcribe":
            return await self._transcribe_ptt(kwargs)
        if name == SEND_STICKER:
            return await self._send_sticker(kwargs)
        if name == "message.emoji_like":
            message_id = kwargs.get("message_id")
            emoji_id = kwargs.get("emoji_id", kwargs.get("emoji"))
            if message_id in (None, "") or emoji_id in (None, ""):
                raise CapabilityError("message.emoji_like 需要 message_id 和 emoji_id")
            return await self._extension_api(
                name,
                "set_msg_emoji_like",
                {"message_id": _to_id(message_id), "emoji_id": str(emoji_id)},
            )
        if name == "qzone.publish":
            content = kwargs.get("content")
            if content is None or not str(content).strip():
                raise CapabilityError("qzone.publish 需要非空 content")
            return await self._extension_api(name, "send_qzone_msg", {"content": str(content)})
        if name.startswith("qzone."):
            return await self._qzone_capability(name, **kwargs)
        raise CapabilityNotSupported(self.name, name)

    async def _qzone_capability(self, capability: str, **kwargs: Any) -> Any:
        """空间互动能力：经 get_cookies 取登录态后直调空间 Web 接口。"""
        client = self._get_qzone_client()
        try:
            if capability == "qzone.feeds":
                return await client.feeds(
                    kwargs.get("uin"),
                    num=kwargs.get("num", 10),
                    pos=kwargs.get("pos", 0),
                )
            if capability == "qzone.my_comments":
                return await client.my_comments(
                    num=kwargs.get("num", 10),
                    pos=kwargs.get("pos", 0),
                )
            if capability == "qzone.like":
                return await client.like(_required(kwargs, "uin"), _required(kwargs, "tid"))
            if capability == "qzone.comment":
                return await client.comment(
                    _required(kwargs, "uin"),
                    _required(kwargs, "tid"),
                    _required_str(kwargs, "content"),
                )
            if capability == "qzone.reply":
                comment_id = kwargs.get("comment_id", kwargs.get("commentid"))
                if comment_id in (None, ""):
                    raise CapabilityError("qzone.reply 需要 comment_id")
                return await client.reply(
                    _required(kwargs, "uin"),
                    _required(kwargs, "tid"),
                    comment_id,
                    _required_str(kwargs, "content"),
                    comment_uin=kwargs.get("comment_uin"),
                    reply_uin=kwargs.get("reply_uin"),
                    comment_nickname=kwargs.get("comment_nickname"),
                )
        except CapabilityError:
            raise
        except Exception as exc:  # noqa: BLE001 - 能力失败不能打断调用方
            raise CapabilityError(f"{capability} 失败：{_exc_detail(exc)}") from exc
        raise CapabilityNotSupported(self.name, capability)

    def _get_qzone_client(self) -> QzoneClient:
        if self._qzone is None:
            self._qzone = QzoneClient(self._fetch_qzone_cookie)
            self._owns_qzone = True
        return self._qzone

    async def _fetch_qzone_cookie(self, domain: str) -> str:
        """经 OneBot ``get_cookies`` 取协议端登录态 Cookie。"""
        try:
            payload = await self.call_api("get_cookies", {"domain": domain})
        except Exception as exc:  # noqa: BLE001 - 由 QzoneClient 汇总成失败原因
            raise RuntimeError(f"{domain}: {exc}") from exc
        data = payload.get("data")
        if isinstance(data, str):
            return data
        if isinstance(data, list):
            # 部分实现（get_cookies 的 format=array）返回 [{name, value}, ...]
            pairs = [
                f"{item['name']}={item.get('value', '')}"
                for item in data
                if isinstance(item, dict) and item.get("name")
            ]
            return "; ".join(pairs)
        if not isinstance(data, dict):
            data = payload
        for key in ("cookies", "cookie"):
            value = data.get(key)
            if value:
                return str(value)
        return ""

    async def _extension_api(self, capability: str, action: str, params: dict[str, Any]) -> Any:
        """扩展动作调用：把网络/平台错误收敛为能力失败原因。"""
        try:
            payload = await self.call_api(action, params)
        except Exception as exc:  # noqa: BLE001 - 能力失败不能打断调用方
            raise CapabilityError(f"{capability} 失败（{action}）：{_exc_detail(exc)}") from exc
        return payload.get("data", payload)

    async def _send_voice(self, kwargs: dict[str, Any]) -> Any:
        """message.voice：把音频字节内联成 record 段发出去。

        协议端与 bot 不共享文件系统（SnowLuma 在容器里，实测传本机路径
        报 ``ENOENT``），所以这里一律发 ``base64://`` 内联来源；协议端
        自己落临时文件再转码。音频本身仍在本地不落盘。
        """
        data = kwargs.get("audio") or kwargs.get("data") or b""
        if isinstance(data, str):
            data = data.encode("utf-8")
        if not data:
            raise CapabilityError("message.voice 需要非空音频数据")
        chat_id = kwargs.get("chat_id")
        if chat_id in (None, ""):
            raise CapabilityError("message.voice 需要 chat_id")
        chat_type = str(kwargs.get("chat_type") or "group")
        action = "send_private_msg" if chat_type == "private" else "send_group_msg"
        key = "user_id" if chat_type == "private" else "group_id"
        try:
            payload = await self.call_api(
                action,
                {
                    key: _to_id(str(chat_id)),
                    "message": [{"type": "record", "data": {"file": _inline_bytes(data)}}],
                },
            )
        except CapabilityError:
            raise
        except Exception as exc:  # noqa: BLE001 - 能力失败不能打断调用方
            raise CapabilityError(f"message.voice 失败：{_exc_detail(exc)}") from exc
        return payload.get("data", payload) if isinstance(payload, dict) else payload

    async def _transcribe_ptt(self, kwargs: dict[str, Any]) -> dict[str, Any]:
        """message.transcribe：调 SnowLuma 的 ``fetch_ptt_text`` 取 QQ 官方转写。

        上游说明这个动作的线格式来自逆向、未经真机验证，失败或返回空文本
        都如实抛 :class:`CapabilityError`（由语音层顺延到下一个 STT 后端），
        绝不臆造文本。响应形状各实现不一，这里宽松地取常见字段。
        """
        message_id = kwargs.get("message_id")
        if message_id in (None, ""):
            raise CapabilityError("message.transcribe 需要 message_id")
        payload = await self._extension_api(
            "message.transcribe", "fetch_ptt_text", {"message_id": _to_id(message_id)}
        )
        text = _ptt_text(payload)
        if not text:
            raise CapabilityError(f"fetch_ptt_text 没有返回文本：{payload!r}"[:300])
        return {"text": text}

    async def _send_sticker(self, kwargs: dict[str, Any]) -> Any:
        """send_sticker：优先用本平台原生 mface 段，没有原生引用就退图片段。

        OneBot v11 的 ``mface`` 段最常见的原生引用来自 QQ 商城表情：
        ``{"type": "mface", "data": {"emoji_id": ..., "summary": ..., "url": ...}}``。
        表情库回填的 ``native_refs["snowluma"]`` 就按这个结构存
        （见 :func:`rubenbot.stickers.StickerStore.record_native_ref` 的调用方）。

        退化顺序：原生 mface → 图片文件（本地路径 / URL / base64 都交给 OneBot
        ``image`` 段）→ 什么都没有就报错，由上层照常处理。
        """
        chat_id = kwargs.get("chat_id")
        if chat_id in (None, ""):
            raise CapabilityError("send_sticker 需要 chat_id")
        chat_type = str(kwargs.get("chat_type") or "group")
        sticker = kwargs.get("sticker")
        segment = sticker_segment_for_onebot(sticker)
        if segment is None:
            raise CapabilityError("send_sticker 缺少可用的表情引用或图片文件")
        action = "send_private_msg" if chat_type == "private" else "send_group_msg"
        key = "user_id" if chat_type == "private" else "group_id"
        try:
            # segment 已经是 OneBot 段（mface / image），别再走一遍翻译
            payload = await self.call_api(
                action,
                {key: _to_id(str(chat_id)), "message": [segment]},
            )
        except CapabilityError:
            raise
        except Exception as exc:  # noqa: BLE001 - 能力失败不能打断调用方
            raise CapabilityError(f"send_sticker 失败：{_exc_detail(exc)}") from exc
        return payload.get("data", payload) if isinstance(payload, dict) else payload


def _ptt_text(payload: Any) -> str:
    """从 ``fetch_ptt_text`` 的响应里挖转写文本（各实现字段名不一）。"""
    if isinstance(payload, str):
        return payload.strip()
    if not isinstance(payload, dict):
        return ""
    for key in ("text", "transcript", "ptt_text", "result", "data"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, dict):
            nested = _ptt_text(value)
            if nested:
                return nested
    return ""


def sticker_segment_for_onebot(sticker: Any) -> dict[str, Any] | None:
    """表情引用 -> OneBot 发送段（mface 优先，退图片）；没有可用来源返回 None。

    原生引用约定为 ``{"kind": "mface"|"image", "data": {...}}``；也接受直接
    给段 ``data`` 的旧写法（没有 ``kind`` 时按 mface 处理）。纯函数，便于单测。

    图片段的本体一律内联成 ``base64://``：SnowLuma 在容器里，读不到 bot 主机
    的路径；QQ 多媒体 URL 又带一次性 ``rkey``，交回协议端自己下载会被 400
    （2026-11-23 实测：带 rkey 与去掉查询都一样）。所以表情库有本地文件就用
    库里的字节，没有才退回 URL。
    """
    native = sticker_native_ref(sticker, "snowluma")
    if isinstance(native, Mapping):
        kind = str(native.get("kind") or "mface")
        if kind not in ("mface", "image"):
            kind = "mface"
        raw = native.get("data")
        if not isinstance(raw, Mapping):
            raw = {key: value for key, value in native.items() if key != "kind"}
        data = {str(k): v for k, v in raw.items() if v not in (None, "")}
        if data:
            if kind == "image":
                inline = _local_inline(_library_file(sticker))
                if inline:
                    # 保留 summary 等描述字段，只换掉协议端读不到的来源
                    data = {k: v for k, v in data.items() if k not in ("file", "url")}
                    return {"type": "image", "data": {**data, "file": inline}}
            return {"type": kind, "data": data}
    file = _sticker_file(sticker)
    if file.startswith(("http://", "https://", "base64://", "data:")):
        return {"type": "image", "data": {"file": file}}
    inline = _local_inline(file)
    if inline:
        return {"type": "image", "data": {"file": inline}}
    return None


def _sticker_file(sticker: Any) -> str:
    """表情引用里的图片本体：本地文件优先，其次 URL（占位段里可能有）。"""
    if not isinstance(sticker, Mapping):
        return ""
    for key in ("file", "url"):
        value = sticker.get(key)
        if value:
            return str(value)
    return ""


def _library_file(sticker: Any) -> str:
    """表情引用里的本地文件路径；只有 URL 时返回空串（URL 不可靠，见上）。"""
    if not isinstance(sticker, Mapping):
        return ""
    value = sticker.get("file")
    return str(value) if value else ""


def _local_inline(path_value: str) -> str:
    """本地文件 -> ``base64://`` 内联来源；不是可读文件时返回空串。"""
    if not path_value or path_value.startswith(("http://", "https://", "base64://", "data:")):
        return ""
    try:
        candidate = Path(path_value)
        if candidate.is_file() and candidate.stat().st_size > 0:
            return _inline_bytes(candidate.read_bytes())
    except OSError:
        return ""
    return ""


def _inline_bytes(data: bytes) -> str:
    """音频/图片字节 -> OneBot ``file`` 字段接受的内联来源。"""
    return "base64://" + base64.b64encode(data).decode("ascii")


def _to_id(value: str | int) -> int | str:
    try:
        return int(value)
    except (TypeError, ValueError):
        return value


def _required(kwargs: dict[str, Any], key: str) -> Any:
    value = kwargs.get(key)
    if value in (None, ""):
        raise CapabilityError(f"缺少参数 {key}")
    return value


def _required_str(kwargs: dict[str, Any], key: str) -> str:
    value = str(_required(kwargs, key)).strip()
    if not value:
        raise CapabilityError(f"缺少参数 {key}")
    return value


def to_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def segment_to_onebot(segment: Segment | dict[str, Any]) -> dict[str, Any]:
    """Segment -> OneBot v11 消息段。

    图片支持 ``file`` / ``url`` / ``base64`` 任一输入：OneBot 的 ``file``
    字段本身接受本地路径、URL 或 ``base64://`` 数据。
    """
    segment = as_segment(segment)
    data = segment.data
    if segment.type == "text":
        return {"type": "text", "data": {"text": str(data.get("text", ""))}}
    if segment.type == "image":
        return {"type": "image", "data": {"file": _image_source(data)}}
    if segment.type == "at":
        return {"type": "at", "data": {"qq": str(data.get("qq", ""))}}
    if segment.type == "reply":
        return {"type": "reply", "data": {"id": str(data.get("id", ""))}}
    if segment.type == "face":
        return {"type": "face", "data": {"id": str(data.get("id", ""))}}
    if segment.type == "sticker":
        # 表情段：与 send_sticker 能力同一套翻译（原生 mface 优先，退图片）
        reference = {"native_refs": {"snowluma": data.get("native_ref")}, "file": data.get("file")}
        translated = sticker_segment_for_onebot(reference)
        if translated is not None:
            return translated
        return {"type": "text", "data": {"text": segment.render()}}
    if segment.type in ("record", "video", "file"):
        source = data.get("file") or data.get("url") or ""
        return {"type": segment.type, "data": {"file": source}}
    if segment.type == "music":
        # OneBot v11 音乐分享：type 为 netease / qq / kugou 等音源名
        music_type = str(data.get("type") or "netease")
        payload: dict[str, Any] = {"type": music_type}
        if data.get("id") not in (None, ""):
            payload["id"] = str(data.get("id"))
        for key in ("url", "audio", "title", "content", "image"):
            value = data.get(key)
            if value not in (None, ""):
                payload[key] = str(value)
        return {"type": "music", "data": payload}
    # 未知类型退化为文本，保证消息不会凭空丢失
    return {"type": "text", "data": {"text": segment.render()}}


def _image_source(data: dict[str, Any]) -> str:
    """图片段的输入归一：file 优先，其次 url，最后 base64。"""
    file = data.get("file")
    if file:
        return str(file)
    url = data.get("url")
    if url:
        return str(url)
    raw = data.get("base64")
    if raw:
        value = str(raw)
        if value.startswith(("base64://", "data:")):
            return value
        return "base64://" + value
    return ""


def _onebot_image_id(data: Mapping[str, Any]) -> str | None:
    """只接受数值文件 ID、摘要及 QQ 的摘要式图片名，不把普通文件名当标识。"""
    for key in ("file_id", "file"):
        value = data.get(key)
        if type(value) is int and key == "file_id":
            value = str(value)
        if not isinstance(value, str):
            continue
        if key == "file_id" and re.fullmatch(r"[0-9]{1,20}", value):
            return value
        if re.fullmatch(r"[a-f0-9]{32}(?:\.(?:image|jpg|jpeg|png|gif|webp))?", value, re.ASCII | re.I):
            return value
    return None


def _inline_image_sources(data: Mapping[str, Any]) -> dict[str, str]:
    """只投影可内联的图源；HTTP(S) 由核心下载时逐跳校验、固定到公网 IP。"""
    sources = {}
    for key in ("base64", "url", "file"):
        value = data.get(key)
        if not isinstance(value, str):
            continue
        if key == "base64" or value.startswith(("base64://", "data:image/")):
            encoded = value.removeprefix("base64://")
            if encoded.startswith("data:image/"):
                header, _, encoded = encoded.partition(",")
                if not header.endswith(";base64"):
                    continue
            if len(encoded) % 4 == 0 and re.fullmatch(r"[A-Za-z0-9+/]+={0,2}", encoded):
                sources.setdefault("base64", encoded)
        elif value.startswith(("https://", "http://")):
            try:
                url = httpx.URL(value)
            except httpx.InvalidURL:
                continue
            if url.raw_host and not url.userinfo:
                sources.setdefault("url", value)
    return sources


# OneBot 段类型 -> 保留的 data 字段
_SEGMENT_FIELDS: dict[str, tuple[str, ...]] = {
    "text": ("text",),
    "image": ("file", "file_id", "url", "base64", "mime_type", "summary"),
    "at": ("qq", "name"),
    "reply": ("id", "user_id", "qq", "sender_id"),
    "face": ("id",),
    "record": ("file", "url"),
    "video": ("file", "url"),
    "file": ("file", "url", "name"),
    "forward": ("id",),
    "json": ("data",),
    "contact": ("type", "id"),
}

# 字符串形式消息里的 CQ 码：拆出 type 与 key=value 参数
_CQ_CODE_RE = re.compile(r"\[CQ:(?P<type>[A-Za-z0-9_.-]+)(?P<params>(?:,[^,=\[\]]+=[^,\[\]]*)*)\]")
_CQ_PARAM_RE = re.compile(r",([^,=\]]+)=([^,\]]*)")


def onebot_message_segments(message: Any) -> list[Segment]:
    """OneBot ``message`` 字段（字符串或消息段数组）-> 统一消息段列表。"""
    if isinstance(message, str):
        return _cq_string_to_segments(message)
    if not isinstance(message, list):
        return []
    segments: list[Segment] = []
    for item in message:
        if not isinstance(item, dict):
            continue
        seg_type = str(item.get("type") or "")
        if not seg_type:
            continue
        raw_data = item.get("data") or {}
        if not isinstance(raw_data, dict):
            raw_data = {}
        segments.append(_inbound_segment(seg_type, raw_data))
    return segments


def _inbound_segment(kind: str, raw_data: dict[str, Any]) -> Segment:
    if kind == "mface":
        # 平台原段供发送时还原；图源同时放在通用位置，核心无需认识 mface。
        return Segment.sticker(
            native_ref={"kind": kind, "data": dict(raw_data)}, **_inline_image_sources(raw_data)
        )
    fields = _SEGMENT_FIELDS.get(kind)
    if fields is None:
        return Segment(kind, raw_data)
    data = {key: raw_data[key] for key in fields if raw_data.get(key) is not None}
    if kind in ("at", "reply", "face", "forward", "contact"):
        data = {key: str(value) for key, value in data.items()}
    if kind == "forward":
        # 同步解析阶段先给带 id 的占位；入站展开成功后会被正文替换。
        forward_id = data.get("id") or ""
        data["render_text"] = (
            f"[合并转发 id={forward_id}]" if forward_id else "[合并转发：缺少 id，内容未能展开]"
        )
    elif kind == "json":
        data["render_text"] = _json_card_text(raw_data)
    elif kind == "contact":
        label = "群" if data.get("type") == "group" else "QQ"
        data["render_text"] = f"[名片卡] {label} {data.get('id') or '未知'}"
    if kind == "face":
        # 仅采用段里明示的图源；普通表情 id 不是可下载的文件 id。
        data.update(_inline_image_sources(raw_data))
    return Segment(kind, data)


def _cq_string_to_segments(message: str) -> list[Segment]:
    """字符串形式（CQ 码）消息 -> 消息段列表。

    图片和表情与数组共用翻译；只有 ID 而无图源的表情也要保留，以便摄入时留痕。
    """
    segments: list[Segment] = []
    pos = 0
    for match in _CQ_CODE_RE.finditer(message):
        if match.start() > pos:
            segments.append(Segment.text(message[pos : match.start()]))
        kind = match.group("type").lower()
        if kind in ("at", "reply", "image", "mface", "face", "forward", "json", "contact"):
            # 先按协议分隔，再反转义一次；URL 中编码的逗号不是参数分隔符。
            params = {
                key: value.replace("&#44;", ",").replace("&#91;", "[").replace("&#93;", "]").replace("&amp;", "&")
                for key, value in _CQ_PARAM_RE.findall(match.group("params"))
            }
            segments.append(_inbound_segment(kind, params))
        pos = match.end()
    if pos < len(message):
        segments.append(Segment.text(message[pos:]))
    return segments


def onebot_to_segments(message: Any) -> str:
    """把 OneBot 的 message 字段渲染为纯文本（``MessageEvent.text`` 的投影）。"""
    return _onebot_text(onebot_message_segments(message), isinstance(message, str))


def _onebot_text(segments: list[Segment], from_cq: bool) -> str:
    text = render_segments(segments)
    if from_cq:
        # 字符串形式按旧行为归一空白
        text = re.sub(r"\s+", " ", text)
    return text.strip()


def _forward_nodes(payload: Any) -> list[Any]:
    """``get_forward_msg`` 响应 -> 节点列表（各实现字段名不一，宽松取）。"""
    data = payload.get("data") if isinstance(payload, dict) else payload
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ("messages", "message", "nodes"):
            value = data.get(key)
            if isinstance(value, list):
                return value
    return []


def _forward_node_parts(node: Any) -> tuple[str, str, Any]:
    """转发节点 -> （发送者名， QQ 号， 内容）。

    常见形状：``{"type": "node", "data": {"name", "uin", "content"}}`` 与
    ``{"sender": {"nickname", "user_id"}, "content"|"message": ...}``。
    """
    if not isinstance(node, dict):
        return "", "", node
    data = node.get("data") if isinstance(node.get("data"), dict) else {}
    sender = node.get("sender") if isinstance(node.get("sender"), dict) else {}
    if not sender and isinstance(data.get("sender"), dict):
        sender = data["sender"]
    name = (
        data.get("name")
        or data.get("nickname")
        or sender.get("card")
        or sender.get("nickname")
        or sender.get("name")
        or ""
    )
    uin = (
        data.get("uin")
        or data.get("user_id")
        or sender.get("user_id")
        or sender.get("uin")
        or ""
    )
    content: Any = None
    for source in (data, node):
        for key in ("content", "message"):
            if source.get(key) is not None:
                content = source[key]
                break
        if content is not None:
            break
    return str(name), str(uin), content


def _json_card_text(raw_data: dict[str, Any]) -> str:
    """json 卡片段 -> 可读正文（名片卡带昵称与 QQ 号，其余卡带标题等）。

    解析不出来就明说未能解析，不把整段原始 JSON 塞进上下文。
    """
    payload: Any = raw_data.get("data", raw_data)
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            return "[json卡片：内容未能解析]"
    if not isinstance(payload, dict):
        return "[json卡片：内容未能解析]"
    prompt = str(payload.get("prompt") or "").strip()
    meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
    contact = meta.get("contact") if isinstance(meta.get("contact"), dict) else {}
    if contact:
        nickname = str(contact.get("nickname") or "").strip()
        qq = str(contact.get("contact") or "").strip()
        head = prompt or (f"推荐联系人：{nickname}" if nickname else "推荐联系人")
        tail = f"（QQ {qq}）" if qq and qq not in head else ""
        return f"[名片卡] {head}{tail}"[:600]
    parts: list[str] = []
    for value in [prompt, payload.get("title"), payload.get("desc")]:
        if value and str(value).strip() not in parts:
            parts.append(str(value).strip())
    for section in meta.values():
        if not isinstance(section, dict):
            continue
        for key in ("title", "desc", "tag", "url", "jumpUrl", "qqdocurl"):
            value = section.get(key)
            if value and str(value).strip() not in parts:
                parts.append(str(value).strip())
    if not parts:
        return "[json卡片：内容未能解析]"
    return ("[卡片] " + "；".join(part[:200] for part in parts))[:600]


def parse_onebot_platform_event(
    data: dict[str, Any], *, self_id: str | None = None
) -> PlatformEvent | None:
    """OneBot v11 的 notice / request 事件 -> 统一 :class:`PlatformEvent`。

    只看 ``post_type`` 为 notice / request 的推送；meta_event（心跳）与
    message（已由 :func:`parse_onebot_event` 处理）一律返回 None。
    ``self_id`` 只用于判定「这件事是不是冲着 bot 来的」，自身引发的事件
    在核心入口统一过滤，这里不丢，便于审计。
    """
    post_type = str(data.get("post_type") or "")
    if post_type not in ("notice", "request"):
        return None
    effective_self = self_id or (str(data["self_id"]) if data.get("self_id") is not None else None)
    notice_type = str(data.get("notice_type") or "")
    request_type = str(data.get("request_type") or "")
    sub_type = str(data.get("sub_type") or "")
    group_id = data.get("group_id")
    user_id = data.get("user_id")
    target_id = data.get("target_id")
    operator_id = data.get("operator_id")

    kind = KIND_REQUEST if post_type == "request" else KIND_NOTICE
    event_type = request_type if kind == KIND_REQUEST else notice_type
    if not event_type:
        return None

    conversation_type = "group" if group_id not in (None, "") else "private"
    conversation_id = str(group_id) if conversation_type == "group" else str(user_id or "")
    actor_id = str(user_id) if user_id not in (None, "") else str(operator_id or "")
    actor_name = _onebot_name(data)

    # 戳一戳：target_id 是被戳的人；戳到 bot 才算「必判」
    targets_bot = False
    if kind == KIND_NOTICE and notice_type == "notify" and sub_type == "poke":
        targets_bot = effective_self is not None and str(target_id) == effective_self
    elif kind == KIND_NOTICE and notice_type == "poke":
        targets_bot = effective_self is not None and str(target_id or user_id) == effective_self

    description = _describe_platform_event(
        kind=kind,
        event_type=event_type,
        sub_type=sub_type,
        actor_name=actor_name,
        actor_id=actor_id,
        target_id=str(target_id) if target_id not in (None, "") else "",
        group_id=str(group_id) if group_id not in (None, "") else "",
        data=data,
        targets_bot=targets_bot,
    )

    return PlatformEvent(
        platform="snowluma",
        kind=kind,
        type=event_type,
        sub_type=sub_type,
        actor_id=actor_id,
        actor_name=actor_name,
        target_id=str(target_id) if target_id not in (None, "") else "",
        target_name="",
        conversation_type=conversation_type,
        conversation_id=conversation_id,
        description=description,
        raw={
            key: data[key]
            for key in (
                "post_type",
                "notice_type",
                "request_type",
                "sub_type",
                "group_id",
                "user_id",
                "target_id",
                "operator_id",
                "message_id",
                "duration",
                "comment",
                "flag",
            )
            if data.get(key) is not None
        },
        ts=float(data["time"]) if isinstance(data.get("time"), (int, float)) else 0.0,
        platform_event_id=str(data.get("flag") or data.get("message_id") or ""),
        pending=kind == KIND_REQUEST,
        targets_bot=targets_bot,
    )


def _onebot_name(data: dict[str, Any]) -> str:
    """事件里尽量取一个可读的名字（不同实现字段不一）。"""
    for key in ("sender", "user"):
        value = data.get(key)
        if isinstance(value, dict):
            name = value.get("card") or value.get("nickname") or value.get("name")
            if name:
                return str(name)
    for key in ("nickname", "target_name"):
        if data.get(key):
            return str(data[key])
    return ""


# 事件类型的可读名（只影响描述文案，不认识的原样用类型名）
_NOTICE_LABELS = {
    "group_increase": "进群",
    "group_decrease": "退群/被踢",
    "group_ban": "禁言变动",
    "group_admin": "管理员变动",
    "group_recall": "撤回群消息",
    "friend_recall": "撤回私聊消息",
    "friend_add": "添加好友",
    "group_upload": "上传群文件",
    "group_card": "群名片变更",
    "notify": "通知",
}
_REQUEST_LABELS = {
    "friend": "好友申请",
    "group": "入群申请/邀请",
}


def _describe_platform_event(
    *,
    kind: str,
    event_type: str,
    sub_type: str,
    actor_name: str,
    actor_id: str,
    target_id: str,
    group_id: str,
    data: dict[str, Any],
    targets_bot: bool = False,
) -> str:
    """一句话描述：给模型看的事件描述，不含平台内部术语。"""
    who = actor_name or actor_id or "某人"
    if kind == KIND_REQUEST:
        label = _REQUEST_LABELS.get(event_type, f"{event_type} 申请")
        where = f"群 {group_id}" if group_id else "私聊"
        comment = str(data.get("comment") or "").strip()
        tail = f"：{comment}" if comment else ""
        return f"{who} 发来{label}（{where}）{tail}"
    if event_type == "notify" and sub_type == "poke":
        return f"{who} 戳了戳你" if targets_bot else f"{who} 戳了戳某人"
    label = _NOTICE_LABELS.get(event_type, event_type)
    if event_type == "group_increase":
        return f"{who} 加入了群 {group_id}"
    if event_type == "group_decrease":
        reason = "被踢出" if sub_type == "kick" else "主动退出"
        return f"{who} {reason}群 {group_id}"
    if event_type == "group_ban":
        duration = data.get("duration")
        if sub_type == "ban" and duration:
            return f"{who} 在群 {group_id} 被禁言 {int(duration)} 秒"
        return f"{who} 在群 {group_id} 被解除禁言"
    if event_type in ("group_recall", "friend_recall"):
        return f"{who} 撤回了一条消息（消息 id {data.get('message_id', '?')}）"
    if event_type == "group_admin":
        action = "成为管理员" if sub_type == "set" else "被取消管理员"
        return f"{who} 在群 {group_id} {action}"
    where = f"群 {group_id}" if group_id else "私聊"
    return f"{who} 触发了{label}（{where}）"


def parse_onebot_event(data: dict[str, Any], *, self_id: str | None = None) -> MessageEvent | None:
    """OneBot v11 消息事件 -> 统一事件；非消息事件返回 None。"""
    if data.get("post_type") != "message":
        return None
    message_type = data.get("message_type")
    if message_type not in ("group", "private"):
        return None
    if self_id is None and data.get("self_id") is not None:
        self_id = str(data["self_id"])
    sender = data.get("sender") or {}
    user_id = data.get("user_id")
    if user_id is None:
        return None
    if self_id is not None and str(user_id) == self_id:
        return None  # 自己的消息不回显

    message = data.get("message", data.get("raw_message", ""))
    segments = onebot_message_segments(message)
    text = _onebot_text(segments, isinstance(message, str))
    sender_name = str(sender.get("card") or sender.get("nickname") or user_id)

    if message_type == "private":
        chat_id = str(user_id)
        chat_type = "private"
    else:
        chat_id = str(data.get("group_id"))
        chat_type = "group"

    # 注意：``reply_id`` 是这条消息自身的 id（变量名沿用旧实现）；被引用的
    # 目标 id 在 ``reply_to`` 里，两个都要带出去。
    reply_id = str(data.get("message_id")) if data.get("message_id") is not None else None
    raw_message = data.get("raw_message")
    fallback = onebot_message_segments(raw_message) if isinstance(raw_message, str) and raw_message != message else []
    mentions = segment_mentions(fallback, self_id) | segment_mentions(segments, self_id)
    reply = next((s.data for s in (*segments, *fallback) if s.type == "reply" and s.data.get("id")), {})
    reply_to = reply.get("id")
    reply_sender = reply.get("user_id") or reply.get("qq") or reply.get("sender_id") or ""
    if reply_sender and reply_sender == self_id:
        reply_sender = "__bot__"

    return MessageEvent(
        platform="snowluma",
        chat_type=chat_type,
        chat_id=chat_id,
        sender_id=str(user_id),
        sender_name=sender_name,
        text=text,
        reply_to_id=reply_to,
        mentions=mentions,
        reply_sender_id=reply_sender,
        mentions_bot="__bot__" in mentions or reply_sender == "__bot__",
        raw={**data, "_reply_message_id": reply_id},
        segments=segments,
        platform_msg_id=reply_id,
    )
