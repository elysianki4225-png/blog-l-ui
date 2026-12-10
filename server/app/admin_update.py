"""管理后台 API：在线更新（从 GitHub main 拉新版 → root 助手替换代码 → 自检）

安全警告（重要）：
- 该功能尚未在真实服务器上完整验证，不建议生产使用；
- 更新助手以 root 从 GitHub main 下载代码并执行 pip install，缺少 commit 签名 /
  依赖哈希校验；如果仓库、账号、PyPI 包或下载链路被篡改，存在供应链投毒风险。

设计约束：
- 生产安装是 tarball 解包，没有 .git，不能 git pull；
- 应用以 myblog 用户运行，不能自己写 /opt/myblog 代码、也不能重启自己；
- 因此面板只负责「检查版本 / 写更新请求 / 轮询状态」，真正下载、备份、替换、
  重启和回滚由 install.sh 注册的 root 助手 scripts/update_apply.sh 完成。
"""
from __future__ import annotations

import json
import os
import re
import secrets
import time
from pathlib import Path

import httpx
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from . import admin_core, common
from .config import DATA_DIR, HOME

router = APIRouter()

REPO = "elysianki4225-png/blog-l-ui"
BRANCH = "main"
COMMIT_API = f"https://api.github.com/repos/{REPO}/commits/{BRANCH}"
REPO_URL = f"https://github.com/{REPO}"

REQUEST_FILE = DATA_DIR / "update_request.json"
STATUS_FILE = DATA_DIR / "update_status.json"
COMMIT_FILE = DATA_DIR / "app_commit.json"
# 强制禁用：后台设置 + 标记文件。root 助手只认标记文件，所以两边要同步。
DISABLED_FLAG = DATA_DIR / "update_disabled"
DISABLED_SETTING = "update_disabled"

HELPER_UNITS = (
    Path("/etc/systemd/system/myblog-update.path"),
    Path("/etc/systemd/system/myblog-update.service"),
)
HELPER_BIN = Path("/usr/local/bin/myblog-update-apply")

COMMIT_RE = re.compile(r"^[0-9a-f]{7,40}$")
STATE_VALUES = {"running", "success", "failed"}


def helper_installed() -> bool:
    """root 助手是否已经由 install.sh 注册。老安装需要重跑一次 install.sh。"""
    return all(p.exists() for p in HELPER_UNITS) and HELPER_BIN.exists()


def _env_disabled() -> bool:
    """部署级硬禁用：systemd 里设置 MYBLOG_UPDATE_DISABLED=1 后，面板无法解除。"""
    return os.environ.get("MYBLOG_UPDATE_DISABLED", "").strip().lower() in {"1", "true", "yes", "on"}


def update_disabled_state() -> dict:
    """返回当前禁用状态及来源。

    只要后台设置、标记文件、环境变量任意一个生效，就拒绝检查 / 更新。
    标记文件让 root 助手也能看到同一个开关，不依赖应用进程。
    """
    by_env = _env_disabled()
    by_flag = DISABLED_FLAG.exists()
    try:
        by_setting = common.get_setting(DISABLED_SETTING, "0") == "1"
    except Exception:
        by_setting = False
    # 后台设置 / 环境变量已禁用但标记文件丢了（例如从旧版本升级）时补写，
    # 保证 root 助手也认同一个开关。
    if (by_setting or by_env) and not by_flag:
        try:
            DISABLED_FLAG.parent.mkdir(parents=True, exist_ok=True)
            DISABLED_FLAG.write_text("1\n", encoding="utf-8")
            by_flag = True
        except OSError:
            pass
    return {
        "disabled": by_env or by_flag or by_setting,
        "by_env": by_env,
        "by_flag": by_flag,
        "by_setting": by_setting,
    }


def _write_disabled_flag(disabled: bool) -> None:
    """标记文件必须由应用写、由 root 助手读；写失败就让接口报错，避免假禁用。"""
    if disabled:
        DISABLED_FLAG.parent.mkdir(parents=True, exist_ok=True)
        DISABLED_FLAG.write_text("1\n", encoding="utf-8")
    else:
        DISABLED_FLAG.unlink(missing_ok=True)


def _clear_queued_request_if_idle() -> None:
    """禁用时清掉还没被助手接手的请求；正在跑的任务不强行打断。"""
    try:
        if _read_status().get("state") != "running":
            REQUEST_FILE.unlink(missing_ok=True)
    except OSError:
        pass


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _local_commit() -> str:
    """本地代码对应的提交。

    出包安装没有 .git，所以更新成功后由 root 助手写 data/app_commit.json；
    第一次更新前没有这个文件时返回空字符串，面板会明确显示「未记录」，不会瞎猜。
    """
    commit = str(_read_json(COMMIT_FILE).get("commit") or "").strip().lower()
    if COMMIT_RE.fullmatch(commit):
        return commit
    commit = os.environ.get("MYBLOG_APP_COMMIT", "").strip().lower()
    return commit if COMMIT_RE.fullmatch(commit) else ""


def _local_state() -> dict:
    commit = _local_commit()
    return {
        "version": admin_core.APP_VERSION,
        "commit": commit,
        "short": commit[:7],
        "tracked": bool(commit),
    }


def _read_status() -> dict:
    if not STATUS_FILE.is_file():
        return {"state": "never", "detail": "还没有执行过在线更新", "step": ""}
    status = _read_json(STATUS_FILE)
    if status.get("state") not in STATE_VALUES:
        status["state"] = "unknown"
        status.setdefault("detail", "更新状态文件读取失败")
    return status


async def _latest_commit() -> dict:
    """读取 GitHub main 最新提交；网络失败时返回可读的中文错误。"""
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "myblog-update-check",
    }
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(12.0), follow_redirects=True) as client:
            resp = await client.get(COMMIT_API, headers=headers)
    except httpx.HTTPError as exc:
        raise HTTPException(
            status_code=502,
            detail=f"连不上 GitHub，无法检查更新（{type(exc).__name__}）。可能是服务器网络或代理限制；稍后再试，或在 SSH 里重跑 install.sh 手动更新。",
        ) from exc

    if resp.status_code in (403, 429):
        reset = resp.headers.get("x-ratelimit-reset", "")
        extra = ""
        if reset.isdigit():
            extra = f"，大约 {max(1, (int(reset) - int(time.time())) // 60)} 分钟后恢复"
        raise HTTPException(
            status_code=502,
            detail=f"GitHub API 暂时限流（HTTP {resp.status_code}{extra}）。稍后再点「检查更新」即可。",
        )
    if resp.status_code >= 400:
        raise HTTPException(
            status_code=502,
            detail=f"GitHub 返回 HTTP {resp.status_code}，暂时检查不了更新。确认仓库还在，或稍后再试。",
        )
    try:
        data = resp.json()
    except Exception as exc:
        raise HTTPException(status_code=502, detail="GitHub 返回的内容看不懂，稍后再试。") from exc
    if not isinstance(data, dict):
        raise HTTPException(status_code=502, detail="GitHub 返回的内容看不懂，稍后再试。")

    sha = str(data.get("sha") or "").strip().lower()
    if not COMMIT_RE.fullmatch(sha):
        raise HTTPException(status_code=502, detail="GitHub 没有返回有效的提交号，稍后再试。")
    commit = data.get("commit") or {}
    message = str((commit.get("message") if isinstance(commit, dict) else "") or "").strip()
    if message:
        message = message.splitlines()[0][:180]
    author = (commit.get("author") if isinstance(commit, dict) else None) or {}
    date = str(author.get("date") if isinstance(author, dict) else "").strip()
    return {
        "commit": sha,
        "short": sha[:7],
        "message": message or "（没有提交说明）",
        "date": date,
        "url": f"{REPO_URL}/commit/{sha}",
    }


class ApplyPayload(BaseModel):
    confirm: bool = False
    target_commit: str = Field(default="", max_length=40)


class UpdateSettingsPayload(BaseModel):
    disabled: bool


@router.put("/update/settings")
async def update_settings(payload: UpdateSettingsPayload, request: Request):
    """强制禁用 / 解除在线更新；禁用会同时写 root 助手能读到的标记文件。"""
    common.require_full_admin(request)
    state = update_disabled_state()
    if state["by_env"] and not payload.disabled:
        raise HTTPException(
            status_code=409,
            detail="环境变量 MYBLOG_UPDATE_DISABLED=1 已强制禁用在线更新，面板无法解除；请先修改 systemd 服务环境变量。",
        )
    try:
        common.set_setting(DISABLED_SETTING, "1" if payload.disabled else "0")
        _write_disabled_flag(payload.disabled)
    except OSError as exc:
        raise HTTPException(status_code=500, detail="无法写入更新禁用标记，请检查 data/ 目录权限。") from exc
    if payload.disabled:
        _clear_queued_request_if_idle()
    state = update_disabled_state()
    return {
        "ok": True,
        "disabled": state["disabled"],
        "by_env": state["by_env"],
        "detail": "在线更新已强制禁用，服务端不会再检查或执行更新。" if state["disabled"] else "已解除强制禁用；请重新评估供应链风险后再检查更新。",
    }


@router.get("/update/check")
async def check_update(request: Request):
    """检查 GitHub main 最新提交；不修改任何文件。"""
    common.require_full_admin(request)
    disabled_state = update_disabled_state()
    if disabled_state["disabled"]:
        raise HTTPException(status_code=403, detail="在线更新已被强制禁用：面板和接口都不会检查或执行更新。")
    latest = await _latest_commit()
    local = _local_state()
    return {
        "ok": True,
        "repo": REPO,
        "branch": BRANCH,
        "repo_url": REPO_URL,
        "current": local,
        "latest": latest,
        "update_available": (None if not local["commit"] else local["commit"] != latest["commit"]),
        "local_unknown": not local["commit"],
        "helper_installed": helper_installed(),
        "update_disabled": disabled_state["disabled"],
        "update_disabled_by_env": disabled_state["by_env"],
        "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


@router.get("/update/status")
async def update_status(request: Request):
    """面板轮询用：当前版本 + 最近一次更新的进度 / 失败原因 / 备份位置。"""
    common.require_full_admin(request)
    status = _read_status()
    disabled = update_disabled_state()
    return {
        "ok": True,
        "helper_installed": helper_installed(),
        "update_disabled": disabled["disabled"],
        "update_disabled_by_env": disabled["by_env"],
        "current": _local_state(),
        "status": status,
    }


@router.post("/update/apply")
async def apply_update(payload: ApplyPayload, request: Request):
    """写更新请求，交给 systemd path 触发的 root 助手执行；返回后前端轮询状态。"""
    user = common.require_full_admin(request)
    if update_disabled_state()["disabled"]:
        raise HTTPException(status_code=403, detail="在线更新已被强制禁用，本次请求没有写入。请先在「系统更新」页解除强制禁用。")
    if not payload.confirm:
        raise HTTPException(status_code=400, detail="更新会替换程序并重启服务，请先勾选确认")
    if not helper_installed():
        raise HTTPException(
            status_code=409,
            detail=f"更新助手还没安装：请在服务器执行一次 sudo bash {HOME}/install.sh（或重新跑安装命令），装好后刷新本页。现有版本不会被改动。",
        )
    status = _read_status()
    if status.get("state") == "running":
        # 助手正常会在 15 分钟内结束；状态文件很久没更新说明它已经异常退出，允许重新提交。
        try:
            stale = time.time() - STATUS_FILE.stat().st_mtime > 15 * 60
        except OSError:
            stale = True
        if not stale:
            raise HTTPException(status_code=409, detail="上一次更新还在进行，等它结束后再试；可以先刷新状态。")

    commit = (payload.target_commit or "").strip().lower()
    if commit and not COMMIT_RE.fullmatch(commit):
        raise HTTPException(status_code=400, detail="提交号格式不对，请重新点「检查更新」")
    if not commit:
        commit = (await _latest_commit())["commit"]

    request_id = time.strftime("%Y%m%d%H%M%S", time.gmtime()) + "-" + secrets.token_hex(3)
    record = {
        "id": request_id,
        "requested_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "by": user.get("username", "admin"),
        "target_commit": commit,
        "target_ref": BRANCH,
    }
    # systemd PathModified 依赖 inode；用普通 open("w") 原地重写，不能 os.replace。
    REQUEST_FILE.parent.mkdir(parents=True, exist_ok=True)
    with REQUEST_FILE.open("w", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False))
        fh.flush()
        os.fsync(fh.fileno())
    return {
        "ok": True,
        "request_id": request_id,
        "target_commit": commit,
        "target_short": commit[:7],
        "detail": "更新请求已提交。助手会先备份代码、装依赖并自检，再重启服务；后台可能短暂断开，请留在本页等结果。",
    }
