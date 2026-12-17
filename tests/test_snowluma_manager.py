"""SnowLuma 本体托管：假 Docker runner，不碰真容器。"""

from __future__ import annotations

import subprocess

import pytest

from rubenbot.snowluma_manager import CONTAINER, IMAGE, SnowLumaManager


class FakeDocker:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.installed = False
        self.running = False

    def __call__(self, args, timeout):
        self.calls.append(args)
        cmd = args[1:]
        if cmd[:2] == ["image", "inspect"]:
            return subprocess.CompletedProcess(args, 0 if self.installed else 1, "sha256:x", "")
        if cmd[0] == "inspect":
            if not self.installed:
                return subprocess.CompletedProcess(args, 1, "", "no such container")
            state = "running" if self.running else "exited"
            return subprocess.CompletedProcess(args, 0, f"{str(self.running).lower()} {state}\n", "")
        if cmd[0] == "pull":
            return subprocess.CompletedProcess(args, 0, "pulled", "")
        if cmd[0] == "create":
            self.installed = True
            return subprocess.CompletedProcess(args, 0, "container-id", "")
        if cmd[0] == "start":
            self.running = True
            return subprocess.CompletedProcess(args, 0, CONTAINER, "")
        if cmd[0] == "stop":
            self.running = False
            return subprocess.CompletedProcess(args, 0, CONTAINER, "")
        if cmd[0] == "logs":
            return subprocess.CompletedProcess(args, 0, "line1\nline2\n", "")
        return subprocess.CompletedProcess(args, 1, "", "unknown")


def manager(tmp_path, fake):
    return SnowLumaManager(data_dir=tmp_path / "snowluma", runner=fake, docker="docker")


def test_install_requires_eula(tmp_path):
    fake = FakeDocker()
    with pytest.raises(ValueError):
        manager(tmp_path, fake).install(accept_eula=False)
    assert not any(call[1] == "pull" for call in fake.calls)


def test_install_start_stop_logs(tmp_path):
    fake = FakeDocker()
    mgr = manager(tmp_path, fake)
    assert mgr.status()["installed"] is False
    result = mgr.install(accept_eula=True)
    assert result["installed"] is True
    pull = next(call for call in fake.calls if call[1] == "pull")
    assert pull[-1] == IMAGE
    create = next(call for call in fake.calls if call[1] == "create")
    joined = " ".join(create)
    assert CONTAINER in joined
    assert "127.0.0.1:5099:5099" in joined
    assert "127.0.0.1:3000:3000" in joined
    assert "127.0.0.1:3001:3001" in joined
    assert "SNOWLUMA_ACCEPT_EULA=1" in joined
    assert mgr.start()["running"] is True
    assert mgr.logs()["lines"] == ["line1", "line2"]
    assert mgr.stop()["running"] is False
    # 重复安装不重复创建
    creates = [call for call in fake.calls if call[1] == "create"]
    mgr.install(accept_eula=True)
    assert [call for call in fake.calls if call[1] == "create"] == creates


def test_no_docker_status(tmp_path):
    mgr = SnowLumaManager(data_dir=tmp_path, runner=FakeDocker(), docker="")
    status = mgr.status()
    assert status["docker_available"] is False
    assert status["installed"] is False
