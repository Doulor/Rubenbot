"""SnowLuma WebUI 同域反代。

适配器页的「打开 SnowLuma WebUI」原先直链 ``http://127.0.0.1:5099``：
RubenBot 穿透到公网后，用户浏览器会去连自己电脑的 127.0.0.1，
到不了目标机。现在统一走 bot 同域 ``/snowluma/`` 反代到本机 5099，
链接是相对路径，本地打开和公网域名打开都指向目标机。

SnowLuma 前端是根路径部署（``/assets/...``、``/api/...``），挂到
子路径下要做三件事：HTML 里绝对 src/href 加前缀；注入一小段脚本
把 fetch/XHR/WebSocket 的绝对路径改写到前缀下；Set-Cookie 与
Location 的路径同步改写。反代入口与 WebUI 共用会话鉴权。
"""

from __future__ import annotations

import re

PREFIX = "/snowluma"
UPSTREAM = "http://127.0.0.1:5099"

_INTERCEPTOR = """<script>
(function () {
  var P = "/snowluma";
  function rw(u) {
    try {
      if (typeof u !== "string") return u;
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
  // SnowLuma 前端路由按根路径解析（无 basename），pathname 带 /snowluma
  // 前缀会被判「页面不存在」。加载前先把前缀剥掉让路由认路，再异步
  // 回填地址栏前缀（刷新仍走反代）；导航同理，popstate 在捕获阶段先剥。
  var oh = window.history;
  var origPush = oh.pushState.bind(oh);
  var origReplace = oh.replaceState.bind(oh);
  function stripped() {
    var p = location.pathname;
    if (p === P) return "/" + location.search + location.hash;
    if (p.startsWith(P + "/")) return p.slice(P.length) + location.search + location.hash;
    return null;
  }
  function reprefix() {
    setTimeout(function () {
      if (!location.pathname.startsWith(P + "/") && location.pathname !== P) {
        origReplace(oh.state, "", P + location.pathname + location.search + location.hash);
      }
    }, 0);
  }
  var s0 = stripped();
  if (s0 !== null) { origReplace(oh.state, "", s0); reprefix(); }
  function wrap(orig) {
    return function (state, title, url) {
      if (typeof url === "string" && (url === P || url.startsWith(P + "/"))) {
        url = url.slice(P.length) || "/";
      }
      var r = orig(state, title, url);
      reprefix();
      return r;
    };
  }
  oh.pushState = wrap(origPush);
  oh.replaceState = wrap(origReplace);
  window.addEventListener("popstate", function () {
    var s = stripped();
    if (s !== null) { origReplace(oh.state, "", s); reprefix(); }
  }, true);
})();
</script>"""

_ATTR_RE = re.compile(r'(\b(?:src|href)\s*=\s*")/(?!/)(?!snowluma/)')


def rewrite_html(html: str) -> str:
    """绝对资源路径加前缀，并注入 fetch/XHR/WS 路径改写脚本。"""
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


__all__ = ["PREFIX", "UPSTREAM", "rewrite_html", "rewrite_location", "rewrite_set_cookie"]
