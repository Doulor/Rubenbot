"""WebUI 服务器的启动与关闭（uvicorn，可选依赖）。

由主程序在 bot 启动时按配置拉起：``start_webui(state)`` 返回一个可以
``stop()`` 的服务对象；WebUI 与 bot 共用同一个事件循环、同一进程。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import dataclass

from ..config import WebUIConfig
from .auth import BindSecurityError, check_bind_security
from .state import WebState

logger = logging.getLogger(__name__)

# uvicorn 关机时等现有连接收尾的上限。默认 None 是无限等：只要有一个
# 处理中的长请求（SnowLuma WebUI 代理、隧道里的长连接等），SIGTERM 后
# 进程就一直不退出，部署脚本停旧进程那步会超时判失败（2026-12-19 实测
# 90 秒不退、只能强杀）。5 秒足够正常请求收尾，到点强制断开。
GRACEFUL_SHUTDOWN_SECONDS = 5


def embedded_server(uvicorn_module, uv_config):
    """与 bot 同进程的 uvicorn 服务器：信号归 bot 主程序管，不截 SIGTERM。

    uvicorn 默认在 serve() 期间把 SIGTERM/SIGINT 换成自己的 handle_exit，
    只停 WebUI、bot 本体收不到停机通知；再叠加无限等连接，进程就挂死。
    嵌入时关掉它的信号捕获，由 ``__main__`` 统一收到信号后有序停机。
    """

    class _EmbeddedServer(uvicorn_module.Server):
        @contextlib.contextmanager
        def capture_signals(self):
            yield

    return _EmbeddedServer(uv_config)


@dataclass
class WebUIServer:
    """已经跑起来的 WebUI 服务句柄。"""

    host: str
    port: int
    server: object  # uvicorn.Server
    task: asyncio.Task

    async def stop(self) -> None:
        server = self.server
        server.should_exit = True  # type: ignore[attr-defined]
        try:
            await asyncio.wait_for(self.task, timeout=GRACEFUL_SHUTDOWN_SECONDS + 2)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            self.task.cancel()
        except Exception as exc:  # noqa: BLE001
            logger.warning("关闭 WebUI 异常：%s", exc)


async def start_webui(state: WebState) -> WebUIServer:
    """在后台任务里启动 uvicorn，返回句柄。

    依赖缺失时抛出 ImportError，调用方决定是否降级；绑定安全校验失败时
    抛出 :class:`BindSecurityError`，**不会**悄悄改绑本地地址。
    """
    config: WebUIConfig = state.config.webui
    check_bind_security(config)
    try:
        import uvicorn
    except ImportError as exc:  # pragma: no cover - 环境相关
        raise ImportError("WebUI 需要安装可选依赖：pip install 'rubenbot[webui]'") from exc

    from .app import create_app
    from .logbuffer import install

    install()
    app = create_app(state)
    uv_config = uvicorn.Config(
        app,
        host=config.host,
        port=int(config.port),
        log_level="warning",
        access_log=False,
        lifespan="off",
        timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_SECONDS,
    )
    server = embedded_server(uvicorn, uv_config)
    task = asyncio.create_task(server.serve(), name="rubenbot-webui")
    # 等 server 真正开始监听（或启动失败），避免调用方以为成功了
    for _ in range(200):
        if getattr(server, "started", False):
            break
        if task.done():
            exc = task.exception()
            raise RuntimeError(f"WebUI 启动失败：{exc}") from exc
        await asyncio.sleep(0.01)
    logger.info("WebUI 已启动：http://%s:%s", config.host, config.port)
    return WebUIServer(host=config.host, port=int(config.port), server=server, task=task)


async def run_webui_standalone(state: WebState) -> None:
    """只跑 WebUI（调试用），直到 Ctrl+C。"""
    try:
        import uvicorn
    except ImportError as exc:  # pragma: no cover
        raise ImportError("WebUI 需要安装可选依赖：pip install 'rubenbot[webui]'") from exc
    from .app import create_app
    from .logbuffer import install

    check_bind_security(state.config.webui)
    install()
    app = create_app(state)
    config = uvicorn.Config(
        app,
        host=state.config.webui.host,
        port=int(state.config.webui.port),
        log_level="info",
        access_log=False,
        timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_SECONDS,
    )
    await uvicorn.Server(config).serve()


__all__ = ["WebUIServer", "start_webui", "run_webui_standalone", "BindSecurityError"]
