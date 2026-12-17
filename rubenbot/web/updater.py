"""WebUI 一键更新：Git 工作树快进到 origin/main，装依赖、冒烟、失败回滚。

只支持 ``git clone`` 安装：工作树必须干净（已跟踪文件无改动）、当前分支
能快进到 ``origin/main``。Docker 部署不在容器里自更新（重建会丢），
提示走 ``docker compose pull/build + up -d``；部署副本（无 .git）同样
拒绝并说明。更新成功后由调用方触发进程重启（``state.request_restart``）。
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
from pathlib import Path

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[2]
_LOCK = threading.Lock()


class UpdateError(Exception):
    """更新被拒绝或失败，message 可直接给用户看。"""


def _run(args: list[str], *, cwd: Path, timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(args, cwd=cwd, capture_output=True, text=True, timeout=timeout)


def _git(root: Path, *args: str, timeout: int = 120) -> str:
    proc = _run(["git", *args], cwd=root, timeout=timeout)
    if proc.returncode != 0:
        raise UpdateError(f"git {' '.join(args)} 失败：{(proc.stderr or proc.stdout).strip()[:300]}")
    return proc.stdout.strip()


def in_docker() -> bool:
    return Path("/.dockerenv").exists() or os.environ.get("RUBENBOT_IN_DOCKER") == "1"


def update_capability(root: Path | None = None) -> dict:
    """能不能一键更新、不能的话为什么（不联网）。"""
    root = root or ROOT
    if in_docker():
        return {"can_apply": False,
                "apply_reason": "Docker 部署不在容器内更新：宿主机执行 git pull && docker compose up -d --build"}
    if not (root / ".git").exists():
        return {"can_apply": False,
                "apply_reason": "当前不是 Git 工作树（部署副本/压缩包安装），无法一键更新；请用 git clone 安装或手动覆盖新版代码"}
    try:
        dirty = _git(root, "status", "--porcelain", "--untracked-files=no", timeout=10)
    except (UpdateError, OSError, subprocess.SubprocessError):
        return {"can_apply": False, "apply_reason": "读不到 Git 状态，无法一键更新"}
    if dirty:
        return {"can_apply": False,
                "apply_reason": "工作树有未提交改动，为免覆盖你的修改已拒绝一键更新；先提交或还原后再试"}
    return {"can_apply": True, "apply_reason": None}


def _pip_install(root: Path) -> None:
    proc = _run([sys.executable, "-m", "pip", "install", "-e", ".[webui]",
                 "--disable-pip-version-check", "-q"], cwd=root, timeout=600)
    if proc.returncode != 0:
        raise UpdateError(f"依赖安装失败：{(proc.stderr or proc.stdout).strip()[-300:]}")


def _smoke(root: Path) -> None:
    proc = _run([sys.executable, "-c",
                 "import rubenbot, rubenbot.web.app; print(rubenbot.__version__)"],
                cwd=root, timeout=60)
    if proc.returncode != 0:
        raise UpdateError(f"新版冒烟检查失败：{(proc.stderr or proc.stdout).strip()[-300:]}")


def apply_update(root: Path | None = None) -> dict:
    """拉取并应用更新；成功返回新旧提交，失败自动回滚到更新前提交。

    不负责重启进程——调用方在拿到 ok 后触发重启，避免更新中途进程被换掉。
    """
    root = root or ROOT
    if not _LOCK.acquire(blocking=False):
        raise UpdateError("已有更新正在进行，请等它结束")
    try:
        cap = update_capability(root)
        if not cap["can_apply"]:
            raise UpdateError(cap["apply_reason"])
        previous = _git(root, "rev-parse", "HEAD")
        _git(root, "fetch", "origin", "main", timeout=180)
        target = _git(root, "rev-parse", "origin/main")
        if previous == target:
            return {"ok": True, "status": "current", "previous": previous,
                    "current": target, "message": "已是最新，无需更新"}
        # 只允许快进：本地有自己的提交或已分叉时拒绝，绝不强推/重置用户代码
        ancestor = _run(["git", "merge-base", "--is-ancestor", previous, target], cwd=root)
        if ancestor.returncode != 0:
            raise UpdateError("本地提交与 origin/main 已分叉（或本地领先），无法快进；请手动 git pull 处理")
        behind = _git(root, "rev-list", "--count", f"{previous}..{target}")
        try:
            _git(root, "merge", "--ff-only", target)
            _pip_install(root)
            _smoke(root)
        except Exception as exc:
            logger.warning("一键更新失败，回滚到 %s：%s", previous[:7], exc)
            try:
                _git(root, "reset", "--hard", previous)
                _pip_install(root)
            except Exception as rollback_exc:  # noqa: BLE001 - 回滚失败必须如实报
                raise UpdateError(
                    f"更新失败且回滚未完成（{rollback_exc}）；请手动执行 git reset --hard {previous[:7]}"
                ) from exc
            raise UpdateError(f"更新失败，已回滚到 {previous[:7]}：{exc}") from exc
        logger.info("一键更新完成 %s -> %s（%s 个提交）", previous[:7], target[:7], behind)
        return {"ok": True, "status": "updated", "previous": previous, "current": target,
                "commits": int(behind), "message": f"已更新到 {target[:7]}（{behind} 个提交），正在重启"}
    finally:
        _LOCK.release()
