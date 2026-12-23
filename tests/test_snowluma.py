"""SnowLuma（OneBot v11）适配器：事件解析、发送、重连。"""

import asyncio
import json

import httpx
import pytest

from rubenbot.adapters.base import CapabilityError, MessageEvent, Segment
from rubenbot.adapters.snowluma import (
    SnowLumaAdapter,
    onebot_to_segments,
    parse_onebot_event,
    segment_to_onebot,
)


def group_payload(**overrides):
    payload = {
        "post_type": "message",
        "message_type": "group",
        "self_id": 10000,
        "group_id": 55555,
        "user_id": 12345,
        "message_id": 9001,
        "sender": {"user_id": 12345, "nickname": "阿花", "card": "花姐"},
        "message": [{"type": "text", "data": {"text": "大家晚上好"}}],
        "raw_message": "大家晚上好",
    }
    payload.update(overrides)
    return payload


def test_parse_group_message():
    event = parse_onebot_event(group_payload())
    assert isinstance(event, MessageEvent)
    assert event.platform == "snowluma"
    assert event.chat_type == "group"
    assert event.chat_id == "55555"
    assert event.sender_id == "12345"
    assert event.sender_name == "花姐"  # 群名片优先
    assert event.text == "大家晚上好"
    assert event.mentions_bot is False


def test_parse_private_message():
    event = parse_onebot_event(
        group_payload(message_type="private", group_id=None, sender={"nickname": "阿花"})
    )
    assert event.chat_type == "private"
    assert event.chat_id == "12345"
    assert event.sender_name == "阿花"


def test_parse_ignores_non_message_and_self():
    assert parse_onebot_event({"post_type": "notice"}) is None
    assert parse_onebot_event({"post_type": "message", "message_type": "discuss"}) is None
    assert parse_onebot_event(group_payload(user_id=10000)) is None  # bot 自己


def test_parse_mentions_and_reply():
    message = [
        {"type": "at", "data": {"qq": "10000"}},
        {"type": "text", "data": {"text": " 在吗"}},
    ]
    event = parse_onebot_event(group_payload(message=message, raw_message="[CQ:at,qq=10000] 在吗"))
    assert event.mentions_bot is True
    assert "在吗" in event.text

    reply_message = [
        {"type": "reply", "data": {"id": "777"}},
        {"type": "text", "data": {"text": "回你"}},
    ]
    event = parse_onebot_event(group_payload(message=reply_message))
    assert event.reply_to_id == "777"
    # 事件自身的消息 id 与被引用的目标 id 分开带出去
    assert event.platform_msg_id == "9001"
    assert event.raw["_reply_message_id"] == "9001"


def test_parse_string_message_with_cq_codes():
    event = parse_onebot_event(
        group_payload(
            message="[CQ:at,qq=10000] 你好[CQ:face,id=1]",
            raw_message="[CQ:at,qq=10000] 你好[CQ:face,id=1]",
        )
    )
    assert event.mentions_bot is True
    assert event.text == "@10000 你好[表情]"


def test_parse_string_message_with_cq_reply():
    """字符串形式（CQ 码）里的 reply 段也要解析出被引用 id。"""
    event = parse_onebot_event(
        group_payload(message="[CQ:reply,id=777]回你", raw_message="[CQ:reply,id=777]回你")
    )
    assert event.reply_to_id == "777"
    assert event.platform_msg_id == "9001"
    assert "777" not in event.text  # reply 码不进入正文


def test_onebot_to_segments_variants():
    assert onebot_to_segments("纯文本") == "纯文本"
    assert onebot_to_segments(None) == ""
    assert onebot_to_segments([{"type": "image", "data": {"file": "a.jpg"}}]) == "[图片]"


def test_mface_is_normalized_to_sticker_with_native_ref():
    event = parse_onebot_event(
        group_payload(
            message=[{"type": "mface", "data": {"emoji_id": "商城-1", "summary": "猫"}}]
        )
    )
    assert event is not None
    assert event.segments == [
        {
            "type": "sticker",
            "data": {
                "native_ref": {
                    "kind": "mface",
                    "data": {"emoji_id": "商城-1", "summary": "猫"},
                }
            },
        }
    ]


@pytest.mark.parametrize("as_cq", [False, True])
def test_inbound_image_sources_and_mface_roundtrip(as_cq):
    url = "https://cdn.example/img?a=1&b=x,y[z]"
    data = {"file_id": "7137", "base64": "aW1n", "url": url}
    face = {"emoji_id": "9", "url": url, "file": "base64://aW1n"}
    message = [
        {"type": "image", "data": data}, {"type": "text", "data": {"text": "和"}},
        {"type": "mface", "data": face},
    ]
    if as_cq:
        escaped = "https://cdn.example/img?a=1&amp;b=x&#44;y&#91;z&#93;"
        message = (f"[CQ:image,file_id=7137,base64=aW1n,url={escaped}]和"
                   f"[CQ:mface,emoji_id=9,url={escaped},file=base64://aW1n]")
    event = parse_onebot_event(group_payload(message=message))
    assert event.text == "[图片]和[表情]"
    image, _, sticker = event.segments
    assert image == Segment("image", data)
    assert sticker.type == "sticker"
    assert sticker.data["url"] == url
    assert sticker.data["base64"] == "aW1n"
    assert segment_to_onebot(sticker) == {"type": "mface", "data": face}


@pytest.mark.parametrize("message", ["[CQ:face,id=14]", [{"type": "face", "data": {"id": 14}}]])
def test_id_only_face_has_placeholder_not_an_image_source(message):
    event = parse_onebot_event(group_payload(message=message))
    assert event.text == "[表情]"
    assert event.segments == [Segment.face(14)]


@pytest.mark.parametrize("as_cq", [False, True])
def test_face_with_explicit_image_source_keeps_it(as_cq):
    url = "https://cdn.example/face.png"
    message = (f"看[CQ:face,id=14,url={url}]" if as_cq else [
        Segment.text("看"), {"type": "face", "data": {"id": 14, "url": url}},
    ])
    event = parse_onebot_event(group_payload(message=message))
    assert event.text == "看[表情]"
    assert event.segments[-1] == Segment("face", {"id": "14", "url": url})


def test_segment_to_onebot():
    assert segment_to_onebot(Segment.text("hi")) == {"type": "text", "data": {"text": "hi"}}


def test_segment_to_onebot_restores_normalized_mface_ref():
    assert segment_to_onebot(
        Segment("sticker", {"native_ref": {"kind": "mface", "data": {"emoji_id": "1"}}})
    ) == {"type": "mface", "data": {"emoji_id": "1"}}
    assert segment_to_onebot(Segment.image("http://x/a.png")) == {
        "type": "image",
        "data": {"file": "http://x/a.png"},
    }


def make_adapter(handler) -> SnowLumaAdapter:
    transport = httpx.MockTransport(handler)
    client = httpx.AsyncClient(base_url="http://127.0.0.1:3000", transport=transport)
    return SnowLumaAdapter(http_client=client)


@pytest.mark.parametrize(("source", "expected"), [
    ({"file": "/var/cache/onebot/photo.png", "base64": "aW1n"}, {"base64": "aW1n"}),
    ({"file": "base64://aW1n"}, {"base64": "aW1n"}),
    ({"file": "https://cdn.example/img"}, {"url": "https://cdn.example/img"}),
    ({"url": "file:///etc/passwd", "file": "/var/cache/onebot/photo.png"}, None),
    ({"url": "https://user:pass@cdn.example/img"}, None),
    ({"base64": "file:///etc/passwd", "url": "https://cdn.example/img"}, {"url": "https://cdn.example/img"}),
])
def test_resolve_mface_get_image_filters_result(source, expected):
    file = "0123456789abcdef0123456789abcdef.image"
    segment = parse_onebot_event(group_payload(message=f"[CQ:mface,file={file}]")).segments[0]
    calls = []

    def handler(request):
        calls.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"status": "ok", "data": source})

    adapter = make_adapter(handler)
    async def scenario():
        async with adapter._client:
            return await adapter.resolve_image_source(segment)

    assert asyncio.run(scenario()) == expected
    assert calls == [("/get_image", {"file": file})]


def test_resolve_uses_platform_id_not_failed_url():
    calls = []
    def handler(request):
        calls.append(json.loads(request.content))
        return httpx.Response(503)

    adapter = make_adapter(handler)
    segment = Segment("image", {"file_id": "7137", "file": "https://untrusted.example/image"})
    async def scenario():
        async with adapter._client:
            assert await adapter.resolve_image_source(segment) is None

    asyncio.run(scenario())
    assert calls == [{"file": "7137"}]


def test_resolve_rejects_non_platform_identifiers_without_requests():
    calls = []
    def handler(request):
        calls.append(request)
        return httpx.Response(500)

    adapter = make_adapter(handler)
    async def scenario():
        async with adapter._client:
            for value in ("http://localhost/x", "/etc/passwd", "secret.png", "config.yaml",
                          "../abc.image", "a%2fb", r"C:\\temp\\a", "base64://aW1n"):
                for key in ("file", "file_id"):
                    assert await adapter.resolve_image_source(Segment("image", {key: value})) is None
            for segment in (Segment.face(14), Segment.sticker(native_ref={"kind": "mface", "data": {"emoji_id": "123"}})):
                assert await adapter.resolve_image_source(segment) is None

    asyncio.run(scenario())
    assert calls == []


def test_send_group_and_private():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"status": "ok", "data": {"message_id": 42}})

    adapter = make_adapter(handler)

    async def scenario():
        group_id = await adapter.send("55555", [Segment.text("你好")], chat_type="group")
        private_id = await adapter.send("12345", [Segment.text("私聊")], chat_type="private")
        await adapter._client.aclose()
        return group_id, private_id

    group_id, private_id = asyncio.run(scenario())
    assert group_id == "42"  # 出站回执：OneBot 响应里的 message_id
    assert private_id == "42"
    assert calls[0][0] == "/send_group_msg"
    assert calls[0][1]["group_id"] == 55555  # 数字 id 转 int
    assert calls[0][1]["message"] == [{"type": "text", "data": {"text": "你好"}}]
    assert calls[1][0] == "/send_private_msg"
    assert calls[1][1]["user_id"] == 12345
    # 记录自己发的消息 id，用于识别“回复 bot”
    assert "42" in adapter._bot_message_ids


def test_send_without_message_id_returns_none():
    def handler(request):
        return httpx.Response(200, json={"status": "ok", "data": {}})

    adapter = make_adapter(handler)

    async def scenario():
        result = await adapter.send("1", [Segment.text("x")])
        await adapter._client.aclose()
        return result

    assert asyncio.run(scenario()) is None


def test_send_failure_raises():
    def handler(request):
        return httpx.Response(200, json={"status": "failed", "retcode": 100})

    adapter = make_adapter(handler)

    async def scenario():
        with pytest.raises(RuntimeError):
            await adapter.send("1", [Segment.text("x")])
        await adapter._client.aclose()

    asyncio.run(scenario())


def test_media_send_uses_long_timeout_text_stays_short():
    """视频/文件上传/大图要等协议端下载+上传，走 120 秒；文本与小图仍 20 秒。"""
    timeouts = {}

    def handler(request):
        timeouts[request.url.path] = request.extensions["timeout"]["read"]
        return httpx.Response(200, json={"status": "ok", "data": {"message_id": 42}})

    adapter = make_adapter(handler)
    big_image = "base64://" + "a" * 1_000_001

    async def scenario():
        await adapter.send("55555", [Segment.text("你好")], chat_type="group")
        # 链接解析发视频的真实路径：call_action 带 video 段（URL 与转码 base64 同口径）
        await adapter.call_action(
            "send_group_msg",
            {"group_id": 55555, "message": [{"type": "video", "data": {"file": "https://cdn.example/v.mp4"}}]},
        )
        await adapter.send_file("55555", "a.md", b"hello", chat_type="group")
        # 合并转发节点里嵌大图同样放宽；小图不放宽
        await adapter.call_action(
            "send_group_forward_msg",
            {"group_id": 55555, "messages": [
                {"type": "node", "data": {"name": "x", "uin": "1",
                 "content": [{"type": "image", "data": {"file": big_image}}]}}]},
        )
        await adapter.call_api(
            "send_group_msg",
            {"group_id": 55555, "message": [{"type": "image", "data": {"file": "base64://aW1n"}}]},
        )
        # 调用方显式传 timeout 时以它为准
        await adapter.call_api("get_status", {}, timeout=3.0)
        await adapter._client.aclose()

    asyncio.run(scenario())
    assert timeouts["/send_group_msg"] == 20.0  # 最后一次是小图，覆盖了文本那次的同值
    assert timeouts["/upload_group_file"] == 120.0
    assert timeouts["/send_group_forward_msg"] == 120.0
    assert timeouts["/get_status"] == 3.0


def test_video_send_timeout_is_long_and_text_is_short():
    """单独核对视频段 120 秒、文本段 20 秒（同为 send_group_msg，不靠覆盖顺序）。"""
    seen = []

    def handler(request):
        seen.append(request.extensions["timeout"]["read"])
        return httpx.Response(200, json={"status": "ok", "data": {"message_id": 1}})

    adapter = make_adapter(handler)

    async def scenario():
        await adapter.call_action(
            "send_group_msg",
            {"group_id": 1, "message": [{"type": "video", "data": {"file": "base64://AAAA"}}]},
        )
        await adapter.send("1", [Segment.text("hi")], chat_type="group")
        await adapter._client.aclose()

    asyncio.run(scenario())
    assert seen == [120.0, 20.0]


def test_call_action_timeout_error_names_exception_type():
    """httpx 超时异常 str 为空，CapabilityError 必须带类型名，日志才看得出是超时。"""
    def handler(request):
        raise httpx.ReadTimeout("", request=request)

    adapter = make_adapter(handler)

    async def scenario():
        with pytest.raises(CapabilityError, match="ReadTimeout"):
            await adapter.call_action(
                "send_group_msg",
                {"group_id": 1, "message": [{"type": "video", "data": {"file": "https://cdn.example/v.mp4"}}]},
            )
        await adapter._client.aclose()

    asyncio.run(scenario())


def test_handle_raw_marks_reply_to_bot():
    """回复 bot 自己发出的消息时，自动置位 mentions_bot。"""
    adapter = SnowLumaAdapter()
    adapter._bot_message_ids.add("424242")
    received = []

    async def on_event(event):
        received.append(event)

    async def scenario():
        adapter._on_event = on_event
        message = [
            {"type": "reply", "data": {"id": "424242"}},
            {"type": "text", "data": {"text": "刚才说什么"}},
        ]
        await adapter._handle_raw(json.dumps(group_payload(message=message)))

    asyncio.run(scenario())
    assert received and received[0].mentions_bot is True


def test_handle_raw_ignores_self_message_but_tracks_id():
    adapter = SnowLumaAdapter()
    received = []

    async def on_event(event):
        received.append(event)

    async def scenario():
        adapter._on_event = on_event
        await adapter._handle_raw(json.dumps(group_payload(user_id=10000, message_id=123)))

    asyncio.run(scenario())
    assert received == []
    assert "123" in adapter._bot_message_ids


def test_start_reconnects_after_disconnect(monkeypatch):
    """ws 连接失败时按退避重连，stop 后退出。"""
    import rubenbot.adapters.snowluma as module

    attempts = []

    class FakeConnect:
        def __init__(self, *a, **k):
            attempts.append(1)

        async def __aenter__(self):
            raise OSError("连接被拒绝")

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(module, "ws_connect", FakeConnect)
    monkeypatch.setattr(module, "_RECONNECT_MIN", 0.01)

    adapter = SnowLumaAdapter(ws_url="ws://fake")

    async def scenario():
        task = asyncio.create_task(adapter.start(lambda event: None))
        await asyncio.sleep(0.08)
        await adapter.stop()
        try:
            await asyncio.wait_for(task, timeout=1)
        except asyncio.CancelledError:
            pass

    asyncio.run(scenario())
    assert len(attempts) >= 2
    assert adapter.reconnect_count >= 1


# ----------------------------------------------------------------------
# 能力：发表情（send_sticker）
# ----------------------------------------------------------------------


def test_sticker_segment_prefers_native_mface():
    """有本平台原生 mface 引用时直接用，不读图片文件。"""
    from rubenbot.adapters.snowluma import sticker_segment_for_onebot

    sticker = {
        "file": "/tmp/never-read.png",
        "native_refs": {
            "snowluma": {"kind": "mface", "data": {"emoji_id": "7", "summary": "[表情]"}}
        },
    }
    assert sticker_segment_for_onebot(sticker) == {
        "type": "mface",
        "data": {"emoji_id": "7", "summary": "[表情]"},
    }


def test_sticker_segment_falls_back_to_image_file(tmp_path):
    """本地文件内联为 base64://：协议端在容器里读不到 bot 主机路径（实测 ENOENT）。"""
    import base64

    from rubenbot.adapters.snowluma import sticker_segment_for_onebot

    path = tmp_path / "cat.png"
    path.write_bytes(b"png")
    segment = sticker_segment_for_onebot({"file": str(path)})
    assert segment["type"] == "image"
    source = segment["data"]["file"]
    assert source.startswith("base64://")
    assert base64.b64decode(source[len("base64://"):]) == b"png"


def test_sticker_segment_inlines_library_file_over_native_url(tmp_path):
    """库里有本地本体时用字节，不留协议端下载不到的 rkey URL（实测 400）。"""
    from rubenbot.adapters.base import sticker_native_ref
    from rubenbot.adapters.snowluma import sticker_segment_for_onebot

    path = tmp_path / "cat.png"
    path.write_bytes(b"png")
    reference = {
        "file": str(path),
        "native_refs": {"snowluma": {"kind": "image", "data": {
            "file": "abc.jpg", "url": "https://multimedia.nt.qq.com.cn/download?rkey=x",
            "summary": "[动画表情]",
        }}},
    }
    assert sticker_native_ref(reference, "snowluma")["kind"] == "image"
    segment = sticker_segment_for_onebot(reference)
    assert segment["type"] == "image"
    assert segment["data"]["summary"] == "[动画表情]"
    assert segment["data"]["file"].startswith("base64://")
    assert "url" not in segment["data"]


def test_sticker_segment_without_source_is_none():
    from rubenbot.adapters.snowluma import sticker_segment_for_onebot

    assert sticker_segment_for_onebot({"id": "st_x"}) is None
    assert sticker_segment_for_onebot("不是引用") is None


def test_sticker_segment_accepts_bare_native_data():
    """原生引用也接受直接给段 data 的写法（没有 kind，按 mface 处理）。"""
    from rubenbot.adapters.snowluma import sticker_segment_for_onebot

    assert sticker_segment_for_onebot(
        {"native_refs": {"snowluma": {"emoji_id": "3"}}}
    ) == {"type": "mface", "data": {"emoji_id": "3"}}


def test_call_capability_send_sticker_uses_mface():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"status": "ok", "data": {"message_id": 5}})

    adapter = make_adapter(handler)

    async def scenario():
        result = await adapter.call_capability(
            "send_sticker",
            chat_id="55555",
            sticker={
                "native_refs": {"snowluma": {"kind": "mface", "data": {"emoji_id": "7"}}}
            },
        )
        await adapter._client.aclose()
        return result

    result = asyncio.run(scenario())
    assert calls == [
        (
            "/send_group_msg",
            {
                "group_id": 55555,
                "message": [{"type": "mface", "data": {"emoji_id": "7"}}],
            },
        )
    ]
    assert result == {"message_id": 5}


def test_call_capability_send_sticker_private_and_image_fallback(tmp_path):
    path = tmp_path / "cat.png"
    path.write_bytes(b"png")
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"status": "ok", "data": {}})

    adapter = make_adapter(handler)

    async def scenario():
        await adapter.call_capability(
            "send_sticker",
            chat_id="12345",
            chat_type="private",
            sticker={"file": str(path)},
        )
        await adapter._client.aclose()

    asyncio.run(scenario())
    path_, payload = calls[0]
    assert path_ == "/send_private_msg"
    assert payload["user_id"] == 12345
    segment = payload["message"][0]
    assert segment["type"] == "image" and segment["data"]["file"].startswith("base64://")


def test_call_capability_send_sticker_without_source_raises():
    from rubenbot.adapters.base import CapabilityError

    adapter = make_adapter(lambda request: httpx.Response(200, json={"status": "ok"}))

    async def scenario():
        with pytest.raises(CapabilityError, match="缺少可用的表情引用或图片文件"):
            await adapter.call_capability("send_sticker", chat_id="1", sticker={"id": "st_x"})
        with pytest.raises(CapabilityError, match="需要 chat_id"):
            await adapter.call_capability("send_sticker", sticker={"file": "x"})
        await adapter._client.aclose()

    asyncio.run(scenario())


def test_call_capability_send_sticker_failure_wrapped():
    from rubenbot.adapters.base import CapabilityError

    adapter = make_adapter(
        lambda request: httpx.Response(200, json={"status": "failed", "retcode": 100})
    )

    async def scenario():
        with pytest.raises(CapabilityError, match="send_sticker 失败"):
            await adapter.call_capability(
                "send_sticker",
                chat_id="1",
                sticker={"native_refs": {"snowluma": {"kind": "mface", "data": {"emoji_id": "1"}}}},
            )
        await adapter._client.aclose()

    asyncio.run(scenario())


def test_unsupported_capability_raises():
    from rubenbot.adapters.base import CapabilityNotSupported

    adapter = make_adapter(lambda request: httpx.Response(200, json={"status": "ok"}))

    async def scenario():
        with pytest.raises(CapabilityNotSupported):
            await adapter.call_capability("message.teleport", target="月球")
        await adapter._client.aclose()

    asyncio.run(scenario())


# ----------------------------------------------------------------------
# 入站展开：合并转发与名片卡
# ----------------------------------------------------------------------


def _contact_card_message():
    card = {
        "app": "com.tencent.contact.lua",
        "prompt": "推荐联系人：喜忧半半开",
        "meta": {"contact": {"nickname": "喜忧半半开", "contact": "2737855297"}},
    }
    return [{"type": "json", "data": {"data": json.dumps(card, ensure_ascii=False)}}]


def test_parse_contact_card_shows_nickname_and_qq():
    event = parse_onebot_event(group_payload(message=_contact_card_message()))
    assert event.text == "[名片卡] 推荐联系人：喜忧半半开（QQ 2737855297）"
    assert event.segments[0].type == "json"


def test_parse_generic_json_card_and_broken_json():
    card = {
        "prompt": "[分享] 一篇文章",
        "meta": {"news": {"title": "标题", "desc": "摘要", "jumpUrl": "https://example.com/a"}},
    }
    event = parse_onebot_event(
        group_payload(message=[{"type": "json", "data": {"data": json.dumps(card, ensure_ascii=False)}}])
    )
    assert event.text == "[卡片] [分享] 一篇文章；标题；摘要；https://example.com/a"

    broken = parse_onebot_event(
        group_payload(message=[{"type": "json", "data": {"data": "{不是json"}}])
    )
    assert broken.text == "[json卡片：内容未能解析]"


def test_parse_forward_placeholder_carries_id():
    event = parse_onebot_event(
        group_payload(message=[{"type": "forward", "data": {"id": "fwd-1"}}])
    )
    assert event.text == "[合并转发 id=fwd-1]"


def _forward_adapter(nodes_by_id, calls):
    def handler(request):
        calls.append((request.url.path, json.loads(request.content)))
        forward_id = json.loads(request.content).get("id")
        nodes = nodes_by_id.get(forward_id)
        if nodes is None:
            return httpx.Response(200, json={"status": "failed", "retcode": 100})
        return httpx.Response(200, json={"status": "ok", "data": {"messages": nodes}})

    return make_adapter(handler)


def _handle(adapter, payload):
    received = []

    async def on_event(event):
        received.append(event)

    async def scenario():
        adapter._on_event = on_event
        await adapter._handle_raw(json.dumps(payload))
        await adapter._client.aclose()

    asyncio.run(scenario())
    assert received
    return received[0]


def test_handle_raw_expands_forward_into_text():
    calls = []
    adapter = _forward_adapter(
        {
            "fwd-1": [
                {"type": "node", "data": {"name": "阿花", "uin": "12345", "content": [
                    {"type": "text", "data": {"text": "你最喜欢谁"}},
                ]}},
                {"sender": {"nickname": "多萝", "user_id": 2737855297}, "content": [
                    {"type": "text", "data": {"text": "看图"}},
                    {"type": "image", "data": {"file": "a.jpg"}},
                ]},
            ]
        },
        calls,
    )
    event = _handle(
        adapter,
        group_payload(message=[{"type": "forward", "data": {"id": "fwd-1"}}]),
    )
    assert calls == [("/get_forward_msg", {"id": "fwd-1"})]
    assert "[合并转发，共 2 条]" in event.text
    assert "阿花（12345）：你最喜欢谁" in event.text
    assert "多萝（2737855297）：看图[图片]" in event.text
    assert "[forward]" not in event.text


def test_handle_raw_expands_nested_forward_and_contact_card_node():
    calls = []
    adapter = _forward_adapter(
        {
            "outer": [
                {"type": "node", "data": {"name": "阿花", "uin": "1", "content": [
                    {"type": "forward", "data": {"id": "inner"}},
                ]}},
            ],
            "inner": [
                {"type": "node", "data": {"name": "阿强", "uin": "2", "content": _contact_card_message()}},
            ],
        },
        calls,
    )
    event = _handle(
        adapter,
        group_payload(message=[{"type": "forward", "data": {"id": "outer"}}]),
    )
    assert "阿强（2）：[名片卡] 推荐联系人：喜忧半半开（QQ 2737855297）" in event.text


def test_handle_raw_forward_failure_and_cycle_degrade_with_id():
    calls = []
    adapter = _forward_adapter(
        {
            "loop": [
                {"type": "node", "data": {"name": "阿花", "uin": "1", "content": [
                    {"type": "forward", "data": {"id": "loop"}},
                ]}},
            ]
        },
        calls,
    )
    event = _handle(
        adapter,
        group_payload(message=[
            {"type": "forward", "data": {"id": "missing"}},
            {"type": "forward", "data": {"id": "loop"}},
        ]),
    )
    assert "[合并转发 id=missing：内容获取失败，未能展开]" in event.text
    assert "[合并转发 id=loop：与上层重复，未再展开]" in event.text


def test_handle_raw_forward_truncates_long_content():
    calls = []
    adapter = _forward_adapter(
        {
            "big": [
                {"type": "node", "data": {"name": "阿花", "uin": "1", "content": "长" * 9000}},
            ]
        },
        calls,
    )
    event = _handle(
        adapter,
        group_payload(message=[{"type": "forward", "data": {"id": "big"}}]),
    )
    assert "合并转发过长，后续内容已截断" in event.text
    assert len(event.text) < 4500


def test_parse_cq_forward_and_contact():
    event = parse_onebot_event(
        group_payload(message="[CQ:forward,id=fwd-9][CQ:contact,type=qq,id=2737855297]")
    )
    assert "[合并转发 id=fwd-9]" in event.text
    assert "[名片卡] QQ 2737855297" in event.text
