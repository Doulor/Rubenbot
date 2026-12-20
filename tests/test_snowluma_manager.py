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
        self.external = False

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
        if cmd[0] == "ps":
            lines = "magpie\tmagpie:latest\trunning\tUp 2 days\n"
            if self.external:
                lines += f"snowluma\t{IMAGE}\trunning\tUp 4 weeks\n"
            return subprocess.CompletedProcess(args, 0, lines, "")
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


def test_external_container_detected(tmp_path):
    fake = FakeDocker()
    fake.external = True
    mgr = manager(tmp_path, fake)
    status = mgr.status()
    assert status["installed"] is True
    assert status["external"] is True
    assert status["managed"] is False
    assert status["running"] is True
    assert status["container"] == "snowluma"
    # 外部托管不重复安装、不归 bot 启停，日志可看
    assert "外部托管" in mgr.install(accept_eula=True)["message"]
    assert not any(call[1] == "create" for call in fake.calls)
    with pytest.raises(RuntimeError):
        mgr.start()
    with pytest.raises(RuntimeError):
        mgr.stop()
    assert mgr.logs()["lines"] == ["line1", "line2"]
    logs_call = next(call for call in fake.calls if call[1] == "logs")
    assert logs_call[-1] == "snowluma"


def test_no_docker_status(tmp_path):
    mgr = SnowLumaManager(data_dir=tmp_path, runner=FakeDocker(), docker="")
    status = mgr.status()
    assert status["docker_available"] is False
    assert status["installed"] is False


def test_install_maps_vnc_port(tmp_path):
    fake = FakeDocker()
    result = manager(tmp_path, fake).install(accept_eula=True)
    assert result["ports"]["vnc"] == 6081
    create = next(c for c in fake.calls if c[1] == "create")
    assert "127.0.0.1:6081:6081" in create
