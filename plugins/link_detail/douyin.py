"""抖音匿名身份：照抄上游 tidain/maibot-platform-parser v1.7.4 的握手。

上游用 aiohttp + 自带 CookieJar；这里按 RubenBot 的结构重写：注册走宿主的
通用 HTTP 入口（固定可信地址，不带用户链接），分享页走受检读取。没有新依赖。

关键差别（抄漏了就会全是空壳）：抖音分享页只对带匿名 ttwid Cookie 的请求
做服务端渲染。没有它，页面只剩 72KB 空壳 + 反爬 JS，``_ROUTER_DATA`` 一
个字都没有；光换 UA 没用，桌面视频页即使带上 ttwid 也不渲染，只有
``www.iesdouyin.com/share/...`` 这条 canonical 地址会吐数据。

ttwid 是抖音发的匿名设备标识，不是登录态；只存它一个值，落盘在运行数据
目录（与 rss 的 ``plugin_data`` 同级），过期或缺失时重新注册。
"""

import asyncio
import json
import time
from email.utils import parsedate_to_datetime
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import urlsplit

# 抖音系域名后缀（routing.HOSTS['douyin'] 的同义写法；这里不引 routing，
# 否则 primary → douyin → routing → primary 成环）。
_DOUYIN_SUFFIXES = (".douyin.com", ".iesdouyin.com")

TTWID_REGISTER_URL = "https://ttwid.bytedance.com/ttwid/union/register/"
REGISTER_REFERER = "https://www.iesdouyin.com/"
REGISTER_PAYLOAD = {
    "region": "cn",
    "aid": 1768,
    "needFid": False,
    "service": "www.iesdouyin.com",
    "union": True,
    "fid": "",
}
# 上游同款 iOS UA：分享页按它渲染，桌面 UA 拿到的仍是空壳。
IOS_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/16.6 Mobile/15E148 Safari/604.1 Edg/132.0.0.0"
)


def share_url(kind, ident):
    return f"https://www.iesdouyin.com/share/{kind}/{ident}/"


def cookie_path_for(config):
    """与 rss 同一口径：数据库旁边的 plugin_data 目录；拿不到配置时只放内存。"""
    try:
        configured = str(getattr(config, "database_path", "data/rubenbot.db"))
        base = Path(configured).parent if configured != ":memory:" else Path("data")
        return base / "plugin_data" / "link_detail_douyin.json"
    except Exception:
        return None


def _harvest_ttwid(headers):
    """从 Set-Cookie 里取 ttwid 及其过期时间；没有就返回 (None, 0)。"""
    jar = SimpleCookie()
    for header in headers.get_list("set-cookie"):
        try:
            jar.load(header)
        except Exception:
            continue
    morsel = jar.get("ttwid")
    if not morsel or not morsel.value:
        return None, 0
    expires = 0
    if morsel["expires"]:
        try:
            expires = int(parsedate_to_datetime(morsel["expires"]).timestamp())
        except (TypeError, ValueError, OverflowError):
            expires = 0
    return morsel.value, expires


class DouyinSession:
    """持有 ttwid、给抖音请求加身份；注册失败时静默退回无 Cookie 抓取。"""

    def __init__(self, fetch, cookie_path):
        self._fetch = fetch
        self._path = cookie_path
        self._ttwid = ""
        self._expires = 0
        self._loaded = False
        self._lock = asyncio.Lock()

    def _load(self):
        if self._loaded:
            return
        self._loaded = True
        if not self._path:
            return
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if isinstance(data, dict) and isinstance(data.get("ttwid"), str):
            self._ttwid = data["ttwid"]
            try:
                self._expires = int(data.get("expires") or 0)
            except (TypeError, ValueError):
                self._expires = 0

    def _save(self):
        if not self._path:
            return
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._path.write_text(
                json.dumps({"ttwid": self._ttwid, "expires": self._expires}),
                encoding="utf-8",
            )
        except OSError:
            pass

    async def ensure(self):
        """返回可用的 ttwid；没有或过期就注册一个，注册失败返回 None。"""
        self._load()
        if self._ttwid and (not self._expires or self._expires > int(time.time()) + 60):
            return self._ttwid
        async with self._lock:
            self._load()
            if self._ttwid and (not self._expires or self._expires > int(time.time()) + 60):
                return self._ttwid
            try:
                value, expires = await self._register()
            except Exception:
                return None
            if not value:
                return None
            self._ttwid, self._expires = value, expires
            self._save()
            return self._ttwid

    async def _register(self):
        resp = await self._fetch(
            TTWID_REGISTER_URL, method="POST",
            headers={"User-Agent": IOS_UA, "Content-Type": "application/json",
                     "Referer": REGISTER_REFERER},
            json=REGISTER_PAYLOAD, timeout=10.0,
        )
        if resp.status_code >= 400:
            return None, 0
        value, expires = _harvest_ttwid(resp.headers)
        try:
            body = resp.json()
        except ValueError:
            body = {}
        if isinstance(body, dict) and body.get("redirect_url"):
            headers = {"User-Agent": IOS_UA, "Referer": REGISTER_REFERER}
            if value:
                headers["Cookie"] = f"ttwid={value}"
            try:
                callback = await self._fetch(
                    body["redirect_url"], headers=headers, timeout=10.0)
            except Exception:
                callback = None
            if callback is not None and callback.status_code < 400:
                again, expires2 = _harvest_ttwid(callback.headers)
                if again:
                    value = again
                    if expires2:
                        expires = expires2
        return value, expires

    def wrap_read(self, read):
        """给抖音系地址的读取加 iOS UA + ttwid Cookie；其余地址原样放过。"""
        async def wrapped(url, **kwargs):
            headers = dict(kwargs.pop("extra_headers", None) or {})
            try:
                host = (urlsplit(url).hostname or "").lower()
            except ValueError:
                host = ""
            if host in ("douyin.com", "iesdouyin.com") or host.endswith(_DOUYIN_SUFFIXES):
                if ttwid := await self.ensure():
                    headers.setdefault("User-Agent", IOS_UA)
                    headers["Cookie"] = f"ttwid={ttwid}"
            return await read(url, extra_headers=headers or None, **kwargs)

        return wrapped
