"""SnowLuma WebUI 同域反代。

适配器页的「打开 SnowLuma WebUI」原先直链 ``http://127.0.0.1:5099``：
RubenBot 穿透到公网后，用户浏览器会去连自己电脑的 127.0.0.1，
到不了目标机。现在统一走 bot 同域 ``/snowluma/`` 反代到本机 5099，
链接是相对路径，本地打开和公网域名打开都指向目标机。

SnowLuma 前端是根路径部署（``/assets/...``、``/api/...``），挂到
子路径下要做三件事：HTML 里绝对 src/href 加前缀；注入一小段脚本
把 fetch/XHR/WebSocket 的绝对路径改写到前缀下；Set-Cookie 与
Location 的路径同步改写。反代入口与 WebUI 共用会话鉴权。

前端路由（TanStack Router）默认按根路径解析，/snowluma/ 会被判
「页面不存在」。曾用拦截脚本先剥前缀、再定时回填地址栏，但路由
是在鉴权异步完成后才挂载的，回填早已发生，已登录态必 404。
现在改走正道：改写路由 bundle，给 createRouter 注入
basepath=/snowluma，路由自己剥前缀、导航链接自带前缀。

缓存坑（2026-12-17 三轮 404 真因）：第一版反代把上游 JS 原样
透传、无 Cache-Control，经 Cloudflare 穿透时 zone 的
browser_cache_ttl=14400 给 .js 静态资源盖了 4 小时浏览器缓存。
之后两版修复（剥前缀、注入 basepath）改的都是同一 hashed 文件名
的 bundle 内容，用户浏览器/CF 边缘一直吃旧 bundle，路由不认
/snowluma 前缀必 404，服务端验活却全是新代码。对策：静态资源
走带版本段的路径 /snowluma/_v3/assets/...（相对 import 自动跟随，
浏览器与边缘缓存全部绕开），HTML/JS/CSS 响应一律 no-store；
以后改写逻辑再变就 bump 版本段。
"""

from __future__ import annotations

import os
import re

PREFIX = "/snowluma"
# 静态资源版本段：改写逻辑变更时 bump，绕开浏览器/边缘旧缓存
ASSET_SEGMENT = "_v3"
ASSET_PREFIX = f"{PREFIX}/{ASSET_SEGMENT}"
# Docker Compose 部署时 SnowLuma 在另一个容器里，用环境变量指过去
# （如 http://snowluma:5099）；裸机部署默认本机 5099。
UPSTREAM = os.environ.get("RUBENBOT_SNOWLUMA_WEBUI", "http://127.0.0.1:5099").rstrip("/")
# noVNC（容器桌面，QQ 扫码登录界面）同域反代：noVNC 全是相对路径，
# WebSocket 也按页面路径拼 websockify，剥前缀直转即可，不用改写。
VNC_PREFIX = "/snowluma-vnc"
VNC_UPSTREAM = os.environ.get("RUBENBOT_SNOWLUMA_VNC", "http://127.0.0.1:6081").rstrip("/")

_INTERCEPTOR = """<script>
(function () {
  var P = "/snowluma";
  var A = "/snowluma/_v3";
  function rw(u) {
    try {
      if (typeof u !== "string") return u;
      if (u.startsWith("/assets/")) return A + u;
      if (u.startsWith("/") && !u.startsWith("//") && u !== P && !u.startsWith(P + "/")) return P + u;
      var url = new URL(u);
      if ((url.protocol === "ws:" || url.protocol === "wss:") &&
          (url.hostname === "127.0.0.1" || url.hostname === "localhost") &&
          !url.pathname.startsWith(P + "/")) {
        return (location.protocol === "https:" ? "wss://" : "ws://") + location.host + P + url.pathname + url.search;
      }
    } catch (e) {}
    return u;
  }
  var of = window.fetch;
  if (of) window.fetch = function (input, init) {
    if (typeof input === "string") input = rw(input);
    else if (input && input.url) { var n = rw(new URL(input.url).pathname + new URL(input.url).search); if (n !== new URL(input.url).pathname) input = new Request(n, input); }
    return of.call(this, input, init);
  };
  var oo = XMLHttpRequest.prototype.open;
  XMLHttpRequest.prototype.open = function (method, url) {
    arguments[1] = rw(url);
    return oo.apply(this, arguments);
  };
  var OW = window.WebSocket;
  window.WebSocket = function (url, protocols) { return new OW(rw(url), protocols); };
  window.WebSocket.prototype = OW.prototype;
  Object.assign(window.WebSocket, OW);
})();
</script>"""

_ATTR_RE = re.compile(r'(\b(?:src|href)\s*=\s*")/(?!/)(?!snowluma/)')
_ASSET_ATTR_RE = re.compile(r'(\b(?:src|href)\s*=\s*")/assets/')


def rewrite_html(html: str) -> str:
    """绝对资源路径加前缀，并注入 fetch/XHR/WS 路径改写脚本。

    /assets/* 走带版本段的路径，绕开浏览器/边缘缓存里的旧 bundle；
    其余绝对路径（logo 等）加普通前缀。
    """
    html = _ASSET_ATTR_RE.sub(r"\g<1>" + ASSET_PREFIX + "/assets/", html)
    html = _ATTR_RE.sub(r"\g<1>" + PREFIX + "/", html)
    if "<head>" in html:
        html = html.replace("<head>", "<head>" + _INTERCEPTOR, 1)
    else:
        html = _INTERCEPTOR + html
    return html


def rewrite_location(value: str) -> str:
    if value.startswith("/") and not value.startswith("//") and not value.startswith(PREFIX + "/"):
        return PREFIX + value
    return value


def rewrite_set_cookie(value: str) -> str:
    return re.sub(r"(?i)(;\s*Path=)/(?=[;\s]|$)", r"\g<1>" + PREFIX + "/", value)


_ROUTER_MARKER = b"defaultPreload:`intent`"


def rewrite_js(content: bytes) -> bytes:
    """给 SnowLuma 路由 bundle 注入 basepath，让路由认 /snowluma 前缀。

    只认 createRouter 的标志性参数组合；上游改版找不到标志时原样
    返回（退回根路径解析，至少不把 bundle 改坏）。
    """
    if _ROUTER_MARKER in content and b"basepath:`" + PREFIX.encode() + b"`" not in content:
        content = content.replace(
            _ROUTER_MARKER, b"basepath:`" + PREFIX.encode() + b"`," + _ROUTER_MARKER, 1
        )
    # Vite 动态导入的依赖表是 "assets/x.js" 相对串，preload 助手会
    # 拼成根路径 "/assets/x.js"（CSS 预加载失败、页面渲染报错）；
    # 改成带版本段的相对串，拼出来正好是 /snowluma/_v3/assets/x.js
    for quote in (b'"', b"'", b"`"):
        content = content.replace(
            quote + b"assets/", quote + ASSET_PREFIX.lstrip("/").encode() + b"/assets/"
        )
    return content


def strip_asset_segment(path: str) -> str:
    """把 /snowluma/_v3/assets/x 的版本段剥掉，还原上游路径。"""
    if path == ASSET_SEGMENT:
        return ""
    if path.startswith(ASSET_SEGMENT + "/"):
        return path[len(ASSET_SEGMENT) + 1 :]
    return path


__all__ = [
    "ASSET_PREFIX",
    "ASSET_SEGMENT",
    "PREFIX",
    "UPSTREAM",
    "strip_asset_segment",
    "rewrite_html",
    "rewrite_js",
    "rewrite_location",
    "rewrite_set_cookie",
]
