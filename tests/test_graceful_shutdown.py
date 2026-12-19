"""停机信号回归测试（2026-12-19 部署时 bot 收 SIGTERM 90 秒不退）。

根因：嵌入式 uvicorn 在 serve() 期间截走 SIGTERM/SIGINT，只停 WebUI，
bot 本体收不到停机通知；且 uvicorn 关机默认无限等现有连接收尾，只要
有一个处理中的长请求进程就挂死。修法：信号归主程序统一管，uvicorn
关机等待设上限。
"""

import asyncio
import os
import signal

import pytest

from rubenbot.__main__ import install_stop_handlers
from rubenbot.web.server import GRACEFUL_SHUTDOWN_SECONDS, embedded_server


def test_stop_handler_sets_event_on_signal():
    async def scenario():
        stop = asyncio.Event()
        remove = install_stop_handlers(
            asyncio.get_running_loop(), stop, signals=(signal.SIGUSR1,)
        )
        try:
            os.kill(os.getpid(), signal.SIGUSR1)
            await asyncio.wait_for(stop.wait(), timeout=2)
        finally:
            remove()

    asyncio.run(scenario())


def test_embedded_uvicorn_does_not_capture_signals():
    uvicorn = pytest.importorskip("uvicorn")

    async def app(scope, receive, send):  # pragma: no cover - 不真正起服务
        pass

    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=0,
        lifespan="off",
        timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_SECONDS,
    )
    server = embedded_server(uvicorn, config)
    before = signal.getsignal(signal.SIGTERM)
    with server.capture_signals():
        assert signal.getsignal(signal.SIGTERM) is before
    assert config.timeout_graceful_shutdown == GRACEFUL_SHUTDOWN_SECONDS
    assert 0 < GRACEFUL_SHUTDOWN_SECONDS <= 10
