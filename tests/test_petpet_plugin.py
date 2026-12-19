"""摸头插件：目标选择、GIF 生成、冷却与失败降级（不联网）。"""

import asyncio
import base64
import importlib.util
import io
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image, ImageDraw

from rubenbot.adapters.base import MessageEvent, Segment
from rubenbot.plugins.loader import load_manifest

PLUGIN_DIR = Path(__file__).resolve().parents[1] / "plugins" / "petpet"
PLUGIN_FILE = PLUGIN_DIR / "plugin.py"


def load_plugin_module():
    spec = importlib.util.spec_from_file_location("petpet_plugin", PLUGIN_FILE)
    module = importlib.util.module_from_spec(spec)
    sys.modules["petpet_plugin"] = module
    spec.loader.exec_module(module)
    return module


plugin = load_plugin_module()


def avatar_bytes(size=200, color=(120, 180, 240)) -> bytes:
    img = Image.new("RGB", (size, size), color)
    draw = ImageDraw.Draw(img)
    draw.ellipse([size * 0.3, size * 0.35, size * 0.42, size * 0.5], fill=(30, 30, 40))
    draw.ellipse([size * 0.58, size * 0.35, size * 0.7, size * 0.5], fill=(30, 30, 40))
    out = io.BytesIO()
    img.save(out, format="PNG")
    return out.getvalue()


class RecordingAdapter:
    def __init__(self, name="snowluma", *, self_id="99999", fail_send=False):
        self.name = name
        self.self_id = self_id
        self.fail_send = fail_send
        self.sent: list[tuple[str, str, list]] = []

    async def send(self, chat_id, segments, *, chat_type="group"):
        if self.fail_send:
            raise RuntimeError("协议端不收图片")
        self.sent.append((chat_id, chat_type, list(segments)))


class FakeClock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


def runtime(adapter):
    return SimpleNamespace(adapters={adapter.name: adapter})


def event(*, mentions=None, sender_id="11111", platform="snowluma", chat_id="g1"):
    segments = [Segment.text("/摸头 ")]
    for uid in (mentions or {}):
        if uid != "__bot__":
            segments.append(Segment.at(uid))
    return MessageEvent(
        platform=platform,
        chat_type="group",
        chat_id=chat_id,
        sender_id=sender_id,
        sender_name="阿花",
        text="/摸头",
        segments=segments,
        mentions=mentions or {},
    )


def make_service(*, avatar=None, status=200, config=None, clock=None, requests=None):
    calls = requests if requests is not None else []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(status, content=avatar if avatar is not None else avatar_bytes())

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return plugin.PetpetService(config, client=client, clock=clock or FakeClock())


def run(coro):
    return asyncio.run(coro)


# ----------------------------------------------------------------------
# 目标选择
# ----------------------------------------------------------------------


def test_resolve_target_mentioned_first():
    ev = event(mentions={"22222": "阿明", "33333": "阿红"})
    assert plugin.resolve_target(ev) == "22222"


def test_resolve_target_no_mention_is_sender():
    assert plugin.resolve_target(event(sender_id="11111")) == "11111"


def test_resolve_target_qq_number_in_args():
    assert plugin.resolve_target(event(), "123456") == "123456"


def test_resolve_target_bot_mention():
    ev = event(mentions={"__bot__": ""})
    assert plugin.resolve_target(ev, bot_id="99999") == "99999"
    # 拿不到 bot 账号时退回摸发送者
    assert plugin.resolve_target(ev, bot_id="") == "11111"


def test_resolve_target_skips_at_all():
    ev = event(mentions={"all": "", "22222": "阿明"})
    assert plugin.resolve_target(ev) == "22222"


# ----------------------------------------------------------------------
# GIF 生成
# ----------------------------------------------------------------------


def test_make_gif_frames_size_and_transparency():
    gif = plugin.make_petpet_gif(avatar_bytes(), frame_ms=20)
    assert gif[:6] in (b"GIF89a", b"GIF87a")
    assert len(gif) < 1024 * 1024
    with Image.open(io.BytesIO(gif)) as img:
        assert img.size == (256, 256)
        assert img.n_frames == 10
        assert img.info.get("loop") == 0
        assert img.info.get("duration") == 20
        # 角落透明（经典 petpet 头像不铺满画布、手也没覆盖到角落）
        frame = img.convert("RGBA")
        assert frame.getpixel((2, 2))[3] == 0


def test_make_gif_rejects_non_image():
    with pytest.raises(ValueError):
        plugin.make_petpet_gif(b"not an image")


# ----------------------------------------------------------------------
# 命令流程
# ----------------------------------------------------------------------


def test_command_sends_gif_for_mentioned():
    adapter = RecordingAdapter()
    requests = []
    service = make_service(requests=requests)
    result = run(service.command(runtime(adapter), event(mentions={"22222": "阿明"}), "@22222"))
    assert result is None
    assert len(requests) == 1 and "nk=22222" in requests[0]
    assert len(adapter.sent) == 1
    segment = adapter.sent[0][2][0]
    assert segment["type"] == "image"
    assert segment["data"]["mime_type"] == "image/gif"
    gif = base64.b64decode(segment["data"]["base64"])
    assert gif[:6] == b"GIF89a"


def test_command_no_mention_pets_sender():
    adapter = RecordingAdapter()
    requests = []
    service = make_service(requests=requests)
    result = run(service.command(runtime(adapter), event(sender_id="11111"), ""))
    assert result is None
    assert "nk=11111" in requests[0]


def test_command_multiple_mentions_pets_first_only():
    adapter = RecordingAdapter()
    requests = []
    service = make_service(requests=requests)
    ev = event(mentions={"22222": "阿明", "33333": "阿红"})
    result = run(service.command(runtime(adapter), ev, "@22222 @33333"))
    assert result is None
    assert len(requests) == 1 and "nk=22222" in requests[0]
    assert len(adapter.sent) == 1


def test_command_cooldown_blocks_second():
    adapter = RecordingAdapter()
    clock = FakeClock()
    service = make_service(clock=clock, config={"cooldown_seconds": 5})
    assert run(service.command(runtime(adapter), event(), "")) is None
    clock.now += 2
    reply = run(service.command(runtime(adapter), event(), ""))
    assert reply is not None and "3 秒" in reply
    assert len(adapter.sent) == 1
    clock.now += 3
    assert run(service.command(runtime(adapter), event(), "")) is None
    assert len(adapter.sent) == 2


def test_command_cooldown_zero_disables():
    adapter = RecordingAdapter()
    service = make_service(config={"cooldown_seconds": 0})
    assert run(service.command(runtime(adapter), event(), "")) is None
    assert run(service.command(runtime(adapter), event(), "")) is None
    assert len(adapter.sent) == 2


def test_command_avatar_download_failure_degrades():
    adapter = RecordingAdapter()
    service = make_service(status=404)
    reply = run(service.command(runtime(adapter), event(mentions={"22222": "阿明"}), ""))
    assert reply is not None and "头像" in reply
    assert adapter.sent == []


def test_command_avatar_not_image_degrades():
    adapter = RecordingAdapter()
    service = make_service(avatar=b"<html>not an image</html>")
    reply = run(service.command(runtime(adapter), event(mentions={"22222": "阿明"}), ""))
    assert reply is not None and "头像" in reply
    assert adapter.sent == []


def test_command_other_platform_no_avatar():
    adapter = RecordingAdapter(name="telegram")
    requests = []
    service = make_service(requests=requests)
    ev = event(platform="telegram", sender_id="123456789")
    reply = run(service.command(runtime(adapter), ev, ""))
    assert reply is not None and "拿不到头像" in reply
    assert requests == []  # 不该拿 Telegram 的数字 ID 去查 QQ 头像


def test_command_send_failure_degrades():
    adapter = RecordingAdapter(fail_send=True)
    service = make_service()
    reply = run(service.command(runtime(adapter), event(mentions={"22222": "阿明"}), ""))
    assert reply is not None and "发不出去" in reply


def test_manifest_is_valid():
    manifest = load_manifest(PLUGIN_DIR, core_version="0.1.0")
    assert manifest.id == "petpet"
    assert set(manifest.permissions) == {"read_messages", "send_messages", "network"}
    assert manifest.triggers  # 触发说明写进 manifest 给详情页看
    keys = {item["key"] for item in manifest.config_schema}
    assert keys == {"cooldown_seconds", "frame_ms"}
    for item in manifest.config_schema:
        assert item.get("label") and len(item.get("description") or "") >= 20
