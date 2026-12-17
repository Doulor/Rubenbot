"""一键更新：快进、脏树拒绝、分叉拒绝、失败回滚、Docker 拒绝。"""

import subprocess

import pytest

from rubenbot.web import updater


def _git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@localhost", *args],
                   cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def repos(tmp_path):
    """origin 裸仓 + 工作克隆，origin 比克隆多一个提交。"""
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-q", "-b", "main")
    (seed / "f.txt").write_text("v1")
    _git(seed, "add", ".")
    _git(seed, "commit", "-qm", "v1")
    origin = tmp_path / "origin.git"
    _git(tmp_path, "clone", "-q", "--bare", str(seed), str(origin))
    work = tmp_path / "work"
    _git(tmp_path, "clone", "-q", str(origin), str(work))
    (seed / "f.txt").write_text("v2")
    _git(seed, "commit", "-qam", "v2")
    _git(seed, "push", "-q", str(origin), "main")
    return work


@pytest.fixture(autouse=True)
def no_pip(monkeypatch):
    monkeypatch.setattr(updater, "_pip_install", lambda root: None)
    monkeypatch.setattr(updater, "_smoke", lambda root: None)
    monkeypatch.setattr(updater, "in_docker", lambda: False)


def test_apply_fast_forwards(repos):
    result = updater.apply_update(repos)
    assert result["status"] == "updated" and result["commits"] == 1
    assert (repos / "f.txt").read_text() == "v2"
    assert updater.apply_update(repos)["status"] == "current"


def test_dirty_tree_refused(repos):
    (repos / "f.txt").write_text("改过")
    cap = updater.update_capability(repos)
    assert cap["can_apply"] is False and "未提交" in cap["apply_reason"]
    with pytest.raises(updater.UpdateError):
        updater.apply_update(repos)


def test_diverged_refused(repos):
    (repos / "local.txt").write_text("本地提交")
    _git(repos, "add", ".")
    _git(repos, "commit", "-qm", "local")
    with pytest.raises(updater.UpdateError, match="分叉"):
        updater.apply_update(repos)
    assert (repos / "f.txt").read_text() == "v1"


def test_failure_rolls_back(repos, monkeypatch):
    def boom(root):
        raise updater.UpdateError("冒烟挂了")

    monkeypatch.setattr(updater, "_smoke", boom)
    with pytest.raises(updater.UpdateError, match="已回滚"):
        updater.apply_update(repos)
    assert (repos / "f.txt").read_text() == "v1"


def test_non_git_and_docker_refused(tmp_path, monkeypatch):
    cap = updater.update_capability(tmp_path)
    assert cap["can_apply"] is False and "Git" in cap["apply_reason"]
    monkeypatch.setattr(updater, "in_docker", lambda: True)
    cap = updater.update_capability(tmp_path)
    assert cap["can_apply"] is False and "docker compose" in cap["apply_reason"]
