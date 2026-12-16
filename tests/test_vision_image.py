"""识图前预处理：文件头尺寸、按需下采样、压缩失败与原图回退。"""

import asyncio
import io
import struct
import zlib

import pytest

from rubenbot.vision_image import _encode_with_pillow, image_size, needs_shrink, prepare_image


def png(width: int, height: int) -> bytes:
    """造一张纯色 PNG。"""
    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    pixels = (b"\x00" + b"\x00" * width * 3) * height
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
            + chunk(b"IDAT", zlib.compress(pixels)) + chunk(b"IEND", b""))


GIF = b"GIF89a" + struct.pack("<HH", 320, 200) + b"\x00" * 4
JPEG_HEADER = (b"\xff\xd8" + b"\xff\xe0" + struct.pack(">H", 16) + b"JFIF\x00" + b"\x00" * 9
               + b"\xff\xc0" + struct.pack(">HBHH", 17, 8, 480, 640) + b"\x00" * 11)
# VP8X：24–26 是 canvas 宽 -1，27–29 是高 -1
WEBP = (b"RIFF" + struct.pack("<I", 40) + b"WEBP" + b"VP8X" + struct.pack("<I", 10)
        + b"\x00" * 4 + struct.pack("<I", 32)[:3] + struct.pack("<I", 32)[:3] + b"\x00" * 8)


def test_image_size_reads_common_headers():
    assert image_size(png(800, 600)) == (800, 600)
    assert image_size(GIF) == (320, 200)
    assert image_size(JPEG_HEADER) == (640, 480)
    assert image_size(WEBP) == (33, 33)
    assert image_size(b"not an image") is None
    assert image_size(b"") is None


def test_needs_shrink_by_side_and_bytes():
    assert needs_shrink(png(2000, 1000), ".png", 1024)
    assert not needs_shrink(png(800, 600), ".png", 1024)
    # 长边不超上限但体积很大时也要压
    big = b"\x89PNG\r\n\x1a\n" + b"x" * 2_000_000
    assert needs_shrink(big, ".png", 1024)
    # 关闭压缩
    assert not needs_shrink(png(4000, 4000), ".png", 0)


def run(coro):
    return asyncio.run(coro)


def test_prepare_image_uses_encoder_and_reports_jpeg():
    seen = {}

    async def encoder(data, side, quality):
        seen.update(bytes=len(data), side=side, quality=quality)
        return b"\xff\xd8shrunk"

    result, mime = run(prepare_image(png(2000, 1000), ".png", max_side=1024,
                                     quality=80, encoder=encoder))
    assert result == b"\xff\xd8shrunk" and mime == "image/jpeg"
    assert seen["side"] == 1024 and seen["quality"] == 80


def test_prepare_image_keeps_small_original_untouched():
    async def encoder(data, side, quality):  # pragma: no cover - 不应被调用
        raise AssertionError("小图不该重编码")

    data = png(320, 200)
    result, mime = run(prepare_image(data, ".png", max_side=1024, quality=80, encoder=encoder))
    assert result is data and mime == "image/png"


def test_prepare_image_falls_back_to_original_when_encoder_fails():
    async def encoder(data, side, quality):
        raise RuntimeError("编码器炸了")

    data = png(2000, 1000)
    result, mime = run(prepare_image(data, ".png", max_side=1024, quality=80, encoder=encoder))
    assert result is data and mime == "image/png"


def test_prepare_image_keeps_original_when_shrunk_is_larger():
    async def encoder(data, side, quality):
        return data + b"padding"

    data = png(2000, 1000)
    result, mime = run(prepare_image(data, ".png", max_side=1024, quality=80, encoder=encoder))
    assert result is data and mime == "image/png"


# ---- Pillow 真压缩（正式依赖；没装的环境跳过，线上靠 pyproject 保证）----

PIL = pytest.importorskip("PIL")
from PIL import Image  # noqa: E402


def _photo(width: int, height: int, color=(200, 30, 30)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buffer, format="JPEG", quality=95)
    return buffer.getvalue()


def test_pillow_shrinks_large_photo_to_max_side():
    # 多萝教材照片那种 1080×2400 长图：长边压到上限内、转 JPEG、体积大降。
    data = _photo(1080, 2400)
    result, mime = run(prepare_image(data, ".jpg", max_side=1024, quality=80))
    assert mime == "image/jpeg"
    with Image.open(io.BytesIO(result)) as shrunk:
        assert max(shrunk.size) == 1024
        assert shrunk.format == "JPEG"


def test_pillow_keeps_small_image_unscaled():
    # 小图不放大也不重编码，原样送。
    data = _photo(320, 200)
    result, mime = run(prepare_image(data, ".jpg", max_side=1024, quality=80))
    assert result is data and mime == "image/jpeg"


def test_pillow_bad_bytes_fall_back_to_original():
    # 坏字节（体积大到触发压缩）：Pillow 编码失败退回原图，绝不丢图。
    garbage = b"\xff\xd8" + b"x" * 2_000_000
    assert run(_encode_with_pillow(garbage, 1024, 80)) is None
    result, _mime = run(prepare_image(garbage, ".jpg", max_side=1024, quality=80))
    assert result is garbage


def test_pillow_gif_uses_first_frame():
    buffer = io.BytesIO()
    first = Image.new("RGB", (64, 64), (255, 0, 0))
    second = Image.new("RGB", (64, 64), (0, 0, 255))
    first.save(buffer, format="GIF", save_all=True, append_images=[second])
    shrunk = run(_encode_with_pillow(buffer.getvalue(), 1024, 80))
    assert shrunk is not None
    with Image.open(io.BytesIO(shrunk)) as frame:
        assert frame.format == "JPEG"
        red, _green, blue = frame.convert("RGB").getpixel((32, 32))
    assert red > 200 and blue < 60  # 第一帧的红色，不是第二帧的蓝色


def test_pillow_transparent_png_flattens_on_white():
    buffer = io.BytesIO()
    Image.new("RGBA", (2000, 100), (0, 0, 0, 0)).save(buffer, format="PNG")
    # 直接测 Pillow 通道：纯色透明 PNG 本身体积极小，prepare_image 会因
    # 「压完反而更大」保留原图，那是另一条已测过的规则。
    result = run(_encode_with_pillow(buffer.getvalue(), 1024, 80))
    assert result is not None
    with Image.open(io.BytesIO(result)) as flat:
        assert flat.convert("RGB").getpixel((10, 10))[0] > 240  # 白底，不是黑块
