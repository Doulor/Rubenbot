"""抖音 ttwid 会话：注册、回调、落盘复用、过期重注册、失败退回无 Cookie。"""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from plugins.link_detail.douyin import (
    IOS_UA, REGISTER_PAYLOAD, REGISTER_REFERER, TTWID_REGISTER_URL,
    DouyinSession, cookie_path_for, share_url,
)
from rubenbot.linkparse.fetch import FetchResult

VID = "7714178252041915690"
SHARE = share_url("video", VID)
CALLBACK = "https://www.iesdouyin.com/ttwid/union/register/callback/?aid=1768&ticket=x"
COOKIE = "ttwid=1%7Cabc; Domain=.iesdouyin.com; Path=/; Expires=Wed, 01 Jan 2031 00:00:00 GMT"


def resp(status=200, *, json_body=None, set_cookie=None):
    headers = {"set-cookie": set_cookie} if set_cookie else {}
    return httpx.Response(status, headers=headers, json=json_body)


class FakeFetch:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    async def __call__(self, url, *, method="GET", headers=None, timeout=10.0, json=None):
        self.calls.append((method, url, dict(headers or {}), json))
        if (method, url) not in self.routes:
            raise AssertionError(f"unexpected fetch {(method, url)}")
        result = self.routes[(method, url)]
        if isinstance(result, Exception):
            raise result
        return result


def run(coro):
    return asyncio.run(coro)


def test_share_url_and_cookie_path():
    assert share_url("video", "123") == "https://www.iesdouyin.com/share/video/123/"
    assert share_url("slides", "123") == "https://www.iesdouyin.com/share/slides/123/"
    cfg = SimpleNamespace(database_path="/tmp/x/rubenbot.db")
    assert cookie_path_for(cfg) == Path("/tmp/x/plugin_data/link_detail_douyin.json")
    assert cookie_path_for(SimpleNamespace(database_path=":memory:")) == Path("data/plugin_data/link_detail_douyin.json")


def test_register_harvests_ttwid_follows_callback_and_persists(tmp_path):
    fetch = FakeFetch({
        ("POST", TTWID_REGISTER_URL): resp(200, json_body={"redirect_url": CALLBACK}, set_cookie=COOKIE),
        ("GET", CALLBACK): resp(200, set_cookie="ttwid=1%7Cabc; Domain=.iesdouyin.com; Path=/"),
    })
    path = tmp_path / "douyin.json"
    session = DouyinSession(fetch, path)
    assert run(session.ensure()) == "1%7Cabc"
    assert len(fetch.calls) == 2
    method, url, headers, body = fetch.calls[0]
    assert method == "POST" and url == TTWID_REGISTER_URL
    assert body == REGISTER_PAYLOAD
    assert headers["Referer"] == REGISTER_REFERER and headers["User-Agent"] == IOS_UA
    assert headers["Content-Type"] == "application/json"
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["ttwid"] == "1%7Cabc" and saved["expires"] > 1900000000
    assert run(session.ensure()) == "1%7Cabc"
    assert len(fetch.calls) == 2


def test_register_without_redirect_url_still_works(tmp_path):
    fetch = FakeFetch({
        ("POST", TTWID_REGISTER_URL): resp(200, json_body={"status_code": 0}, set_cookie=COOKIE),
    })
    session = DouyinSession(fetch, tmp_path / "douyin.json")
    assert run(session.ensure()) == "1%7Cabc"
    assert len(fetch.calls) == 1


@pytest.mark.parametrize("route", [
    {("POST", TTWID_REGISTER_URL): resp(500, json_body={})},
    {("POST", TTWID_REGISTER_URL): resp(200, json_body={}, set_cookie="other=1; Path=/")},
    {("POST", TTWID_REGISTER_URL): httpx.ConnectError("boom")},
])
def test_register_failure_returns_none_and_does_not_crash(tmp_path, route):
    session = DouyinSession(FakeFetch(route), tmp_path / "douyin.json")
    assert run(session.ensure()) is None


def test_expired_stored_ttwid_registers_again(tmp_path):
    path = tmp_path / "douyin.json"
    path.write_text(json.dumps({"ttwid": "old", "expires": 1000}), encoding="utf-8")
    fetch = FakeFetch({
        ("POST", TTWID_REGISTER_URL): resp(200, json_body={}, set_cookie=COOKIE),
    })
    session = DouyinSession(fetch, path)
    assert run(session.ensure()) == "1%7Cabc"
    assert len(fetch.calls) == 1


def test_wrap_read_adds_identity_only_for_douyin_hosts(tmp_path):
    path = tmp_path / "douyin.json"
    path.write_text(json.dumps({"ttwid": "t1", "expires": 4102444800}), encoding="utf-8")
    session = DouyinSession(FakeFetch({}), path)
    seen = []

    async def base_read(url, **kwargs):
        seen.append((url, kwargs.get("extra_headers")))
        return FetchResult(url, "text/html", "")

    wrapped = session.wrap_read(base_read)
    run(wrapped(SHARE))
    run(wrapped("https://www.bilibili.com/video/BV1xx411c7mD"))
    assert seen[0] == (SHARE, {"User-Agent": IOS_UA, "Cookie": "ttwid=t1"})
    assert seen[1][1] is None


def test_wrap_read_without_ttwid_passes_through(tmp_path):
    session = DouyinSession(FakeFetch({
        ("POST", TTWID_REGISTER_URL): resp(500, json_body={}),
    }), tmp_path / "douyin.json")
    seen = []

    async def base_read(url, **kwargs):
        seen.append(kwargs.get("extra_headers"))
        return FetchResult(url, "text/html", "")

    run(session.wrap_read(base_read)(SHARE))
    assert seen == [None]
