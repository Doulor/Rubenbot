"""SnowLuma WebUI 同域反代：路径改写与鉴权。"""

from __future__ import annotations

from pathlib import Path

import pytest

from rubenbot.config import Config
from rubenbot.memory.store import MemoryStore
from rubenbot.web.auth import SessionSigner
from rubenbot.web.snowluma_proxy import (
    rewrite_html,
    rewrite_js,
    rewrite_location,
    rewrite_set_cookie,
    strip_asset_segment,
)
from rubenbot.web.state import WebState

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from rubenbot.web.app import create_app  # noqa: E402


def test_rewrite_html_prefixes_assets_and_injects_interceptor():
    html = '<html><head><link href="/assets/a.css"></head><body><script src="/assets/b.js"></script></body></html>'
    out = rewrite_html(html)
    # 静态资源走带版本段路径，绕开浏览器/CF 边缘缓存的旧 bundle
    assert 'href="/snowluma/_v3/assets/a.css"' in out
    assert 'src="/snowluma/_v3/assets/b.js"' in out
    assert "/snowluma" in out.split("</head>")[0]  # 拦截脚本注入 head
    # 路由前缀靠 bundle 注入 basepath，不再剥地址栏（鉴权后挂载会 404）
    assert "origReplace" not in out


def test_rewrite_location_and_cookie():
    assert rewrite_location("/login") == "/snowluma/login"
    assert rewrite_location("/snowluma/login") == "/snowluma/login"
    assert rewrite_location("https://example.com/") == "https://example.com/"
    assert "Path=/snowluma/" in rewrite_set_cookie("sid=x; Path=/; HttpOnly")


def test_proxy_requires_login(tmp_path: Path):
    config = Config()
    config.webui.host = "127.0.0.1"
    config.webui.password = "s3cret-pass"
    config.persona_path = str(tmp_path / "SOUL.md")
    config_path = tmp_path / "config.yaml"
    config_path.write_text("webui:\n  host: 127.0.0.1\n", encoding="utf-8")
    store = MemoryStore(":memory:")
    try:
        state = WebState(
            config=config,
            store=store,
            config_path=config_path,
            signer=SessionSigner(config.webui.password),
        )
        client = TestClient(create_app(state), follow_redirects=False)
        resp = client.get("/snowluma/")
        assert resp.status_code == 302
        assert resp.headers["location"] == "/"
    finally:
        store.close()


def test_rewrite_js_injects_router_basepath():
    bundle = b"Uc=Or({routeTree:Pc,defaultPreload:`intent`,defaultNotFoundComponent:Mc})"
    out = rewrite_js(bundle)
    assert b"basepath:`/snowluma`,defaultPreload:`intent`" in out
    # 幂等：已注入不重复加
    assert rewrite_js(out) == out
    # 无标志的普通 JS 原样返回
    assert rewrite_js(b"console.log(1)") == b"console.log(1)"
    # Vite 依赖表相对串改到版本段下（preload 助手拼根路径）
    deps = b'm.f=["assets/overview.js","assets/overview.css"]'
    assert rewrite_js(deps) == (
        b'm.f=["snowluma/_v3/assets/overview.js","snowluma/_v3/assets/overview.css"]'
    )


def test_strip_asset_segment():
    assert strip_asset_segment("_v3/assets/router.js") == "assets/router.js"
    assert strip_asset_segment("_v3") == ""
    assert strip_asset_segment("api/status") == "api/status"
    assert strip_asset_segment("assets/router.js") == "assets/router.js"


def test_websocket_proxy_handlers_annotate_websocket():
    # websocket 参数没标 WebSocket 类型时 FastAPI 当查询参数校验，
    # 握手直接 403、handler 永远进不去（VNC 连不上服务器的真因）。
    import inspect

    from fastapi import WebSocket

    from rubenbot.web import app as web_app

    source = inspect.getsource(web_app)
    assert "async def snowluma_webui_ws(websocket: WebSocket" in source
    assert "async def snowluma_vnc_ws(websocket: WebSocket" in source
    assert WebSocket is not None
