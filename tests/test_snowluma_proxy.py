"""SnowLuma WebUI 同域反代：路径改写与鉴权。"""

from __future__ import annotations

from pathlib import Path

import pytest

from rubenbot.config import Config
from rubenbot.memory.store import MemoryStore
from rubenbot.web.auth import SessionSigner
from rubenbot.web.snowluma_proxy import rewrite_html, rewrite_location, rewrite_set_cookie
from rubenbot.web.state import WebState

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from rubenbot.web.app import create_app  # noqa: E402


def test_rewrite_html_prefixes_assets_and_injects_interceptor():
    html = '<html><head><link href="/assets/a.css"></head><body><script src="/assets/b.js"></script></body></html>'
    out = rewrite_html(html)
    assert 'href="/snowluma/assets/a.css"' in out
    assert 'src="/snowluma/assets/b.js"' in out
    assert "/snowluma" in out.split("</head>")[0]  # 拦截脚本注入 head
    # 前端路由按根路径解析：拦截脚本须剥 /snowluma 前缀再回填地址栏
    assert "origReplace" in out and "popstate" in out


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
