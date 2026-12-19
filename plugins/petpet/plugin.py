"""摸头插件：``/摸头 @某人`` 把对方头像做成 petpet 摸头 GIF 发回去。

行为定版（简单可预期，不猜）：
- ``/摸头 @某人`` 摸被 @ 的人；@ 了多个人只摸第一个，只发一张图；
- 没 @ 人摸发送者自己（顺手，也不用回一句用法打断气氛）；
- @ 的是 bot 自己就摸 bot；参数里直接写 QQ 号（``/摸头 123456``）也认；
- 头像只从 QQ 公开头像接口取（SnowLuma 通道 + 数字 QQ 号），
  其他平台拿不到头像时回一句人话，不报错刷屏。

GIF 是程序化绘制的：头像圆形裁切后被一只卡通手从上方反复按压、
压扁再弹回，8 帧循环、透明背景。不引用任何外部素材。
Pillow 是核心依赖；万一运行环境缺了，插件照常加载、命令回一句提示，
不会让 bot 起不来。

所有失败（头像下载、生成、发送）都收敛成一行结果日志 + 一句简短提示，
不抛异常打断主循环。
"""

from __future__ import annotations

import asyncio
import base64
import io
import logging
import math
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

import httpx
import yaml

from rubenbot.adapters.base import Segment
from rubenbot.identity import avatar_url

try:
    from PIL import Image, ImageDraw
except ImportError:  # pragma: no cover - 核心依赖正常都在，缺了只降级
    Image = None  # type: ignore[assignment]
    ImageDraw = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

DEFAULT_COOLDOWN_SECONDS = 5.0
DEFAULT_FRAME_MS = 70

# 头像下载：超时与大小上限，qlogo 的 640 头像一般几十 KB
DOWNLOAD_TIMEOUT = 10.0
MAX_AVATAR_BYTES = 2 * 1024 * 1024

CANVAS_SIZE = 240
FRAME_COUNT = 8
# 超采样倍数：手是程序化绘制的，放大画再缩小边缘才平滑
_SUPERSAMPLE = 4

_SKIN = (255, 217, 179, 255)
_OUTLINE = (138, 90, 51, 255)

_QQ_NUMBER = re.compile(r"\d{5,12}")


@dataclass(frozen=True)
class PetpetConfig:
    """归一化后的插件配置；类型不对的项退回默认值。"""

    cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS
    frame_ms: int = DEFAULT_FRAME_MS

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any] | None) -> "PetpetConfig":
        raw = data if isinstance(data, Mapping) else {}
        cooldown = raw.get("cooldown_seconds")
        frame_ms = raw.get("frame_ms")
        return cls(
            cooldown_seconds=(
                max(0.0, float(cooldown))
                if isinstance(cooldown, (int, float)) and not isinstance(cooldown, bool)
                else DEFAULT_COOLDOWN_SECONDS
            ),
            frame_ms=(
                min(500, max(30, int(frame_ms)))
                if isinstance(frame_ms, (int, float)) and not isinstance(frame_ms, bool)
                else DEFAULT_FRAME_MS
            ),
        )


def load_config(ctx: Any = None) -> PetpetConfig:
    """优先用 ``ctx.extras["petpet_config"]`` 覆盖，其次读插件目录 config.yaml。"""
    extras = getattr(ctx, "extras", None) if ctx is not None else None
    if isinstance(extras, Mapping) and isinstance(extras.get("petpet_config"), Mapping):
        return PetpetConfig.from_mapping(extras["petpet_config"])
    directory = getattr(getattr(ctx, "plugin", None), "path", None)
    base = Path(directory) if directory is not None else Path(__file__).resolve().parent
    file = next(
        (item for item in (base / "config.yaml", base / "config.example.yaml") if item.exists()),
        None,
    )
    if file is None:
        return PetpetConfig()
    try:
        data = yaml.safe_load(file.read_text(encoding="utf-8")) or {}
    except Exception as exc:  # noqa: BLE001 - 配置坏了也要能启动
        logger.warning("petpet 读取配置 %s 失败，使用默认配置：%s", file, exc)
        return PetpetConfig()
    return PetpetConfig.from_mapping(data)


def resolve_target(event: Any, args: str = "", bot_id: str = "") -> str:
    """定版目标选择：第一个被 @ 的人 > 参数里的 QQ 号 > 发送者自己。

    @ 的是 bot 自己（mentions 里的 ``__bot__``）就摸 bot；拿不到 bot 账号时
    退回摸发送者。@全体（``all``）不算具体的人，跳过。
    """
    mentions = getattr(event, "mentions", None) or {}
    for uid in mentions:
        uid = str(uid)
        if uid == "all":
            continue
        if uid == "__bot__":
            return bot_id or str(getattr(event, "sender_id", "") or "")
        return uid
    match = _QQ_NUMBER.search(args or "")
    if match:
        return match.group(0)
    return str(getattr(event, "sender_id", "") or "")


# ----------------------------------------------------------------------
# GIF 生成（纯函数，方便测试）
# ----------------------------------------------------------------------


def _capsule(draw, p1, p2, width, fill, outline=None, outline_extra=0):
    """带圆头的粗线段（手指/手臂的基本形状）；outline 时先画一圈更粗的描边。"""
    if outline is not None:
        _capsule(draw, p1, p2, width + outline_extra * 2, outline)
    draw.line([p1, p2], fill=fill, width=width)
    radius = width / 2
    for x, y in (p1, p2):
        draw.ellipse([x - radius, y - radius, x + radius, y + radius], fill=fill)


def _draw_hand(dy: float):
    """画一只从上方伸下来的卡通手（正面，手指朝下按压）。

    坐标按 240 画布设计、整体缩放 0.84 并右移，超采样后缩回目标尺寸。
    ``dy`` 是按压时的下移量（240 坐标系）。
    """
    ss = _SUPERSAMPLE
    img = Image.new("RGBA", (CANVAS_SIZE * ss, CANVAS_SIZE * ss), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    def p(x: float, y: float):
        return ((30 + x * 0.84) * ss, (-4 + (y + dy) * 0.84) * ss)

    ow = 3 * ss  # 描边半宽
    # 前臂从画面上方伸进来
    _capsule(draw, p(148, -30), p(146, 40), 44 * ss, _SKIN, _OUTLINE, ow)
    # 拇指在左侧斜伸
    _capsule(draw, p(104, 66), p(74, 104), 20 * ss, _SKIN, _OUTLINE, ow)
    # 手掌
    draw.rounded_rectangle(
        [*p(92, 34), *p(202, 112)], radius=28 * ss, fill=_SKIN, outline=_OUTLINE, width=3 * ss
    )
    # 四根手指朝下，长度不一（中指最长）
    for fx, fy in ((108, 130), (134, 140), (160, 138), (184, 124)):
        _capsule(draw, p(fx, 86), p(fx, fy), 19 * ss, _SKIN, _OUTLINE, ow)
    return img.resize((CANVAS_SIZE, CANVAS_SIZE), Image.LANCZOS)


def _prepare_avatar(avatar_bytes: bytes):
    """把头像字节变成圆形裁切的 RGBA 图；不是图片时抛 ValueError。"""
    try:
        with Image.open(io.BytesIO(avatar_bytes)) as opened:
            opened.load()
            avatar = opened.convert("RGBA")
    except Exception as exc:  # noqa: BLE001 - 坏数据统一成 ValueError
        raise ValueError("头像不是可识别的图片") from exc
    # 中心裁成正方形，再圆形裁切（像一颗头）
    side = min(avatar.size)
    left = (avatar.width - side) // 2
    top = (avatar.height - side) // 2
    avatar = avatar.crop((left, top, left + side, top + side)).resize((344, 344), Image.LANCZOS)
    mask = Image.new("L", (344, 344), 0)
    ImageDraw.Draw(mask).ellipse([0, 0, 344, 344], fill=255)
    avatar.putalpha(mask)
    return avatar


def _to_palette_frame(frame):
    """RGBA 帧转带透明索引的调色板帧（GIF 只支持 1 位透明）。"""
    alpha = frame.getchannel("A")
    palette = frame.convert("RGB").quantize(colors=255, method=Image.MEDIANCUT)
    transparent = alpha.point(lambda a: 255 if a < 128 else 0)
    palette.paste(255, mask=transparent)
    palette.info["transparency"] = 255
    return palette


def make_petpet_gif(avatar_bytes: bytes, frame_ms: int = DEFAULT_FRAME_MS) -> bytes:
    """头像字节 -> petpet 摸头 GIF 字节（8 帧循环、240×240、透明背景）。"""
    if Image is None:
        raise RuntimeError("缺少 Pillow")
    avatar = _prepare_avatar(avatar_bytes)
    frames = []
    for i in range(FRAME_COUNT):
        # 按压曲线：余弦缓动，首尾相接循环不跳帧
        press = (1 - math.cos(2 * math.pi * i / FRAME_COUNT)) / 2
        canvas = Image.new("RGBA", (CANVAS_SIZE, CANVAS_SIZE), (0, 0, 0, 0))
        # 头像被压扁（变矮变宽），底边锚定不动
        width = int(172 * (1 + 0.10 * press))
        height = int(172 * (1 - 0.22 * press))
        head = avatar.resize((width, height), Image.LANCZOS)
        canvas.alpha_composite(head, (118 - width // 2, 236 - height))
        canvas.alpha_composite(_draw_hand(-4 + 20 * press), (0, 0))
        frames.append(_to_palette_frame(canvas))
    out = io.BytesIO()
    frames[0].save(
        out,
        format="GIF",
        save_all=True,
        append_images=frames[1:],
        duration=max(30, int(frame_ms)),
        loop=0,
        transparency=255,
        disposal=2,
    )
    return out.getvalue()


# ----------------------------------------------------------------------
# 服务：冷却、头像下载、发送
# ----------------------------------------------------------------------


class PetpetService:
    """摸头命令的执行体；时钟与 HTTP 客户端可注入，便于测试。"""

    def __init__(
        self,
        config: PetpetConfig | Mapping[str, Any] | None = None,
        *,
        client: httpx.AsyncClient | None = None,
        clock: Callable[[], float] | None = None,
    ):
        self.config = (
            config if isinstance(config, PetpetConfig) else PetpetConfig.from_mapping(config)
        )
        self._client = client
        self._owns_client = client is None
        self.clock = clock or time.monotonic
        # (平台, 会话, 发送者) -> 上次摸头时间；冷却按人按会话算
        self._last_at: dict[tuple[str, str, str], float] = {}

    async def command(self, runtime: Any, event: Any, args: str = "") -> str | None:
        """``/摸头`` 命令处理；成功发 GIF 并返回 None，失败返回一句提示。"""
        try:
            return await self._handle(runtime, event, args)
        except Exception as exc:  # noqa: BLE001 - 插件异常不能拖垮主流程
            logger.exception("petpet 处理摸头异常：%s", exc)
            logger.info("[petpet] 结果 动作=摸头 成功=False 原因=异常")
            return "摸头出了点问题，稍后再试试"

    async def _handle(self, runtime: Any, event: Any, args: str) -> str | None:
        if Image is None:
            logger.info("[petpet] 结果 动作=摸头 成功=False 原因=缺少Pillow")
            return "摸头需要 Pillow，装上之后就能摸了"

        platform = str(getattr(event, "platform", "") or "")
        adapter = _adapter_for(runtime, event)
        bot_id = str(getattr(adapter, "self_id", "") or "")
        target = resolve_target(event, args, bot_id)
        url = avatar_url(platform, target)
        if not url:
            logger.info("[petpet] 结果 动作=摸头 成功=False 原因=拿不到头像 平台=%s", platform)
            if platform != "snowluma":
                return "这个平台拿不到头像，摸不了头"
            return "没找到能摸的人，@ 一个人试试"

        key = (platform, str(getattr(event, "chat_id", "") or ""), str(getattr(event, "sender_id", "") or ""))
        now = self.clock()
        if self.config.cooldown_seconds > 0:
            last = self._last_at.get(key)
            if last is not None:
                remaining = self.config.cooldown_seconds - (now - last)
                if remaining > 0:
                    logger.info("[petpet] 结果 动作=摸头 成功=False 原因=冷却")
                    return f"摸太快啦，{math.ceil(remaining)} 秒后再摸吧"
        # 先记冷却再下载：头像接口挂了也不让人在冷却期内反复重试
        self._last_at[key] = now

        avatar = await self._download_avatar(url)
        if avatar is None:
            logger.info("[petpet] 结果 动作=摸头 成功=False 原因=头像下载失败")
            return "头像没取回来，稍后再摸吧"

        try:
            gif = await asyncio.to_thread(make_petpet_gif, avatar, self.config.frame_ms)
        except ValueError:
            logger.info("[petpet] 结果 动作=摸头 成功=False 原因=头像不是图片")
            return "这个头像读不出来，换个人摸吧"
        except Exception as exc:  # noqa: BLE001 - 生成失败降级成一句话
            logger.warning("petpet 生成 GIF 失败：%s", exc)
            logger.info("[petpet] 结果 动作=摸头 成功=False 原因=生成失败")
            return "摸头图没做出来，稍后再试试"

        if adapter is None:
            logger.info("[petpet] 结果 动作=摸头 成功=False 原因=无适配器")
            return "摸头图做好了，但这边发不出去"
        segment = Segment(
            "image",
            {
                "base64": base64.b64encode(gif).decode("ascii"),
                "mime_type": "image/gif",
                "filename": "petpet.gif",
            },
        )
        try:
            await adapter.send(event.chat_id, [segment], chat_type=event.chat_type)
        except Exception as exc:  # noqa: BLE001 - 发送失败降级成文字提示
            logger.warning("petpet GIF 发送失败：%s", exc)
            logger.info("[petpet] 结果 动作=摸头 成功=False 原因=发送失败")
            return "摸头图做好了但发不出去"
        logger.info("[petpet] 结果 动作=摸头 成功=True 字节数=%s", len(gif))
        return None

    async def _download_avatar(self, url: str) -> bytes | None:
        """下载头像字节；超时、限大小，非 200 / 超限 / 网络错误都返回 None。"""
        client = await self._get_client()
        try:
            async with client.stream(
                "GET", url, timeout=DOWNLOAD_TIMEOUT, follow_redirects=True
            ) as response:
                if response.status_code != 200:
                    logger.warning("petpet 头像接口返回 %s", response.status_code)
                    return None
                chunks: list[bytes] = []
                total = 0
                async for chunk in response.aiter_bytes():
                    total += len(chunk)
                    if total > MAX_AVATAR_BYTES:
                        logger.warning("petpet 头像过大（>%s 字节），放弃", MAX_AVATAR_BYTES)
                        return None
                    chunks.append(chunk)
        except httpx.HTTPError as exc:
            logger.warning("petpet 下载头像失败：%s", exc)
            return None
        return b"".join(chunks) or None

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=DOWNLOAD_TIMEOUT)
            self._owns_client = True
        return self._client

    async def aclose(self) -> None:
        """插件停用时释放自己创建的 HTTP 连接池（注入的客户端留给调用方）。"""
        client = self._client
        if client is None or not self._owns_client:
            return
        self._client = None
        try:
            await client.aclose()
        except Exception as exc:  # noqa: BLE001 - 关闭失败不致命
            logger.debug("petpet 关闭 HTTP 客户端失败：%s", exc)


def _adapter_for(runtime: Any, event: Any):
    adapters = getattr(runtime, "adapters", None)
    if not isinstance(adapters, Mapping):
        return None
    return adapters.get(getattr(event, "platform", ""))


def register(ctx) -> None:
    """插件入口：注册 ``/摸头`` 命令，配置可热更新。"""
    service = PetpetService(load_config(ctx))
    ctx.extras["petpet"] = service
    ctx.command("摸头", service.command)
    ctx.on_stop(service.aclose)

    @ctx.on_config_change
    def _on_config_change(_ctx, _old, new) -> None:
        service.config = PetpetConfig.from_mapping(new)
        logger.info(
            "[petpet] 配置已更新，冷却 %s 秒、帧间隔 %s 毫秒",
            service.config.cooldown_seconds,
            service.config.frame_ms,
        )

    logger.debug(
        "petpet 已注册（冷却 %.0fs，帧间隔 %sms）",
        service.config.cooldown_seconds,
        service.config.frame_ms,
    )
