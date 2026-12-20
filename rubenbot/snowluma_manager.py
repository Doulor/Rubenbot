"""SnowLuma 本体托管：经 Docker 一键安装 / 启停 / 状态 / 日志。

SnowLuma 本体需要 QQ 客户端会话，裸发行包（win/linux tarball）只含运行时，
仍要宿主机装 QQ 并登录；上游维护的 Docker 镜像 ``motricseven7/snowluma``
自带 Linux QQ + VNC + WebUI，是唯一能一键装完的路径。因此托管走 Docker：
bot 核心负责拉镜像、建容器、启停与看日志，容器名固定 ``rubenbot-snowluma``，
端口只绑 127.0.0.1（WebUI 5099 / OneBot HTTP 3000 / WS 3001 / noVNC 6081），
数据卷落在 ``data/snowluma/`` 下，删容器不丢登录态。

许可：SnowLuma 是源码可见非商业许可（非 OSI 开源），安装前必须由用户
在 WebUI 明确确认接受其 EULA / 隐私条款，接口层强制 ``accept_eula``。
本模块不分发 SnowLuma 本体，只在用户机器上从上游镜像仓库拉取。
"""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

IMAGE = "motricseven7/snowluma:latest"
CONTAINER = "rubenbot-snowluma"
PORTS = {"webui": 5099, "http": 3000, "ws": 3001, "vnc": 6081}

Runner = Callable[..., subprocess.CompletedProcess[str]]


def _default_runner(args: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout)


@dataclass
class SnowLumaManager:
    """Docker 托管的 SnowLuma 本体。``runner`` 可注入，测试不碰真 Docker。"""

    data_dir: Path = Path("data/snowluma")
    runner: Runner = field(default=_default_runner)
    docker: str | None = None  # None = 自动探测 PATH

    def _docker(self) -> str | None:
        if self.docker is not None:
            return self.docker or None
        return shutil.which("docker")

    def _run(self, args: list[str], timeout: float = 30.0) -> subprocess.CompletedProcess[str]:
        docker = self._docker()
        if not docker:
            raise RuntimeError("未找到 docker 命令，无法托管 SnowLuma 本体")
        return self.runner([docker, *args], timeout)

    def status(self) -> dict[str, Any]:
        """本体状态：docker 可用性、镜像/容器存在与运行、端口口径。"""
        result: dict[str, Any] = {
            "docker_available": bool(self._docker()),
            "image": IMAGE,
            "container": CONTAINER,
            "managed": False,
            "external": False,
            "image_present": False,
            "installed": False,
            "running": False,
            "ports": dict(PORTS),
            "webui_url": f"http://127.0.0.1:{PORTS['webui']}",
        }
        if not result["docker_available"]:
            result["detail"] = "宿主机没有 Docker；可手动下载 SnowLuma 发行包运行，再填上方连接参数"
            return result
        try:
            image = self._run(["image", "inspect", IMAGE, "--format", "{{.Id}}"], timeout=15)
            result["image_present"] = image.returncode == 0
            inspect = self._run(
                ["inspect", CONTAINER, "--format", "{{.State.Running}} {{.State.Status}}"],
                timeout=15,
            )
            if inspect.returncode == 0:
                result["installed"] = True
                result["managed"] = True
                running, _, state = inspect.stdout.strip().partition(" ")
                result["running"] = running == "true"
                result["state"] = state
            else:
                self._detect_external(result)
        except (OSError, subprocess.TimeoutExpired) as exc:
            result["detail"] = f"Docker 查询失败：{exc}"
        return result

    def _detect_external(self, result: dict[str, Any]) -> None:
        """托管容器不存在时，认已有外部 SnowLuma 容器（同镜像/同名）。

        家里云这类先手动部署的 snowluma 容器不是 RubenBot 创建的，
        显示「外部托管」而非「未安装」；启停不归 bot 管，只看状态与日志。
        """
        ps = self._run(
            ["ps", "-a", "--format", "{{.Names}}\t{{.Image}}\t{{.State}}\t{{.Status}}"],
            timeout=15,
        )
        if ps.returncode != 0:
            return
        candidates = []
        for line in ps.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) < 3:
                continue
            name, image, state = parts[0].strip(), parts[1].strip(), parts[2].strip()
            if name == CONTAINER:
                continue
            if "snowluma" in image.lower() or "snowluma" in name.lower():
                candidates.append((name, state))
        if not candidates:
            return
        # 优先运行中的
        candidates.sort(key=lambda item: item[1] != "running")
        name, state = candidates[0]
        result.update(
            installed=True,
            external=True,
            container=name,
            running=state == "running",
            state=state,
            detail="外部托管（非 RubenBot 创建），启停请在原部署处操作",
        )

    def install(self, *, accept_eula: bool) -> dict[str, Any]:
        """拉镜像并建容器（不自动启动登录，启动后去 VNC 扫码登录 QQ）。"""
        if not accept_eula:
            raise ValueError("安装前需确认接受 SnowLuma 的 EULA 与非商业许可")
        current = self.status()
        if current["installed"]:
            message = (
                "已有外部托管的 SnowLuma，未重复创建"
                if current.get("external")
                else "已安装，未重复创建"
            )
            return {**current, "message": message}
        pull = self._run(["pull", IMAGE], timeout=1800)
        if pull.returncode != 0:
            raise RuntimeError(f"拉取镜像失败：{(pull.stderr or pull.stdout).strip()[-500:]}")
        for sub in ("data", "config", "local"):
            (self.data_dir / sub).mkdir(parents=True, exist_ok=True)
        base = self.data_dir.resolve()
        create = self._run(
            [
                "create",
                "--name", CONTAINER,
                "--restart", "unless-stopped",
                "--shm-size=1g",
                "--cap-add=SYS_PTRACE",
                "--security-opt", "seccomp=unconfined",
                "-e", "SNOWLUMA_ACCEPT_EULA=1",
                "-e", "SNOWLUMA_ACCEPT_PRIVACY=1",
                "-p", f"127.0.0.1:{PORTS['webui']}:5099",
                "-p", f"127.0.0.1:{PORTS['http']}:3000",
                "-p", f"127.0.0.1:{PORTS['ws']}:3001",
                "-p", f"127.0.0.1:{PORTS['vnc']}:6081",
                "-v", f"{base / 'data'}:/app/data",
                "-v", f"{base / 'config'}:/app/.config",
                "-v", f"{base / 'local'}:/app/.local/share",
                IMAGE,
            ],
            timeout=120,
        )
        if create.returncode != 0:
            raise RuntimeError(f"创建容器失败：{(create.stderr or create.stdout).strip()[-500:]}")
        return {**self.status(), "message": "安装完成，点启动后打开 VNC 登录 QQ，再到 SnowLuma WebUI 配 OneBot"}

    def start(self) -> dict[str, Any]:
        current = self.status()
        if current.get("external"):
            raise RuntimeError("外部托管的 SnowLuma 不归 RubenBot 启停，请在原部署处操作")
        if not current["installed"]:
            raise RuntimeError("尚未安装，先点一键安装")
        proc = self._run(["start", CONTAINER], timeout=120)
        if proc.returncode != 0:
            raise RuntimeError(f"启动失败：{(proc.stderr or proc.stdout).strip()[-500:]}")
        return {**self.status(), "message": "已启动，打开 VNC 登录 QQ，再到 SnowLuma WebUI 配 OneBot"}

    def stop(self) -> dict[str, Any]:
        current = self.status()
        if current.get("external"):
            raise RuntimeError("外部托管的 SnowLuma 不归 RubenBot 启停，请在原部署处操作")
        if not current["installed"]:
            raise RuntimeError("尚未安装")
        proc = self._run(["stop", CONTAINER], timeout=120)
        if proc.returncode != 0:
            raise RuntimeError(f"停止失败：{(proc.stderr or proc.stdout).strip()[-500:]}")
        return {**self.status(), "message": "已停止"}

    def logs(self, tail: int = 100) -> dict[str, Any]:
        tail = max(1, min(int(tail), 500))
        current = self.status()
        if not current["installed"]:
            return {"ok": True, "lines": [], "detail": "尚未安装"}
        proc = self._run(["logs", "--tail", str(tail), current["container"]], timeout=30)
        text = (proc.stdout or "") + (proc.stderr or "")
        return {"ok": True, "lines": text.splitlines()[-tail:]}
