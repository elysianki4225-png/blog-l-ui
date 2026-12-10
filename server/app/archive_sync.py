"""定时把站点提交给互联网档案馆（Wayback Machine Save Page Now）。

域名每次都从 site_config 重新解析，所以换域名、换端口之后不需要改这里，
下一轮会自动使用新地址。所有失败都只记一行结果，不影响博客本身。
"""
from __future__ import annotations

import asyncio
import ipaddress
from datetime import datetime, timezone
from urllib.parse import quote

import httpx

from . import common, db, security, site_config
from .config import CONFIG

DEFAULT_INTERVAL_HOURS = 24
MIN_INTERVAL_HOURS = 1
MAX_INTERVAL_HOURS = 720
SPN_ENDPOINT = "https://web.archive.org/save/"
MAX_PAGES = 3  # 首页 + 最近两篇；再多容易被 IA 限流
_lock = asyncio.Lock()


def interval_hours(raw=None) -> int:
    if raw is None:
        raw = common.get_setting("archive_interval_hours", str(DEFAULT_INTERVAL_HOURS))
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = DEFAULT_INTERVAL_HOURS
    return min(MAX_INTERVAL_HOURS, max(MIN_INTERVAL_HOURS, value))


def public_base() -> str:
    """当前对外访问地址：换域名后自动跟着变。"""
    cfg = site_config.load()
    host = site_config.clean_host(cfg.blog_host or CONFIG.get("blog_host") or "")
    if not host:
        return ""
    if host in ("localhost",) or host.endswith(".local"):
        return ""
    try:
        addr = ipaddress.ip_address(host)
        if addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_unspecified:
            return ""
    except ValueError:
        pass
    https = bool(cfg.cf_proxy) or (bool(CONFIG.get("https", True)) and (cfg.tls_mode or "auto") != "off")
    port = cfg.https_port if https else cfg.http_port
    default_port = 443 if https else 80
    authority = host
    try:
        if int(port) != default_port:
            authority = f"{host}:{int(port)}"
    except (TypeError, ValueError):
        pass
    return f"{'https' if https else 'http'}://{authority}"


def recent_targets(base: str) -> list[str]:
    """首页 + 最近两篇已发布文章；文章用 /post/<slug> 干净路径，前台会打开对应正文。"""
    targets = [base + "/"]
    try:
        with db.connect() as conn:
            rows = conn.execute(
                "SELECT slug FROM posts WHERE status = 'published' "
                "ORDER BY COALESCE(published_at, created_at) DESC LIMIT ?",
                (MAX_PAGES - 1,),
            ).fetchall()
        for row in rows:
            slug = str(row["slug"] or "").strip()
            if slug:
                targets.append(f"{base}/post/{quote(slug, safe='')}")
    except Exception:
        pass
    return targets


def _due(last_at: str, hours: int) -> bool:
    if not last_at:
        return True
    try:
        last = datetime.fromisoformat(last_at.replace("Z", "+00:00"))
        if last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
    except ValueError:
        return True
    return (security.utcnow() - last).total_seconds() >= hours * 3600


def _record(result: str, target: str = "") -> dict:
    common.set_setting("archive_last_at", security.iso_now())
    common.set_setting("archive_last_result", result[:300])
    if target:
        common.set_setting("archive_last_target", target[:500])
    return {
        "ok": result.startswith("已提交"),
        "result": result,
        "target": target,
        "last_at": security.iso_now(),
    }


async def sync_once() -> dict:
    """提交一次；调用方负责决定是定时触发还是手动触发。"""
    if _lock.locked():
        return {"ok": False, "result": "上一次同步还没结束，稍等一会儿", "target": "", "last_at": ""}
    async with _lock:
        if common.get_setting("maintenance_enabled", "0") == "1":
            return {"ok": False, "result": "维护模式开着，先关掉再同步", "target": "", "last_at": ""}
        base = public_base()
        if not base:
            return {"ok": False, "result": "还没配置博客域名，暂时不能同步；配好域名后会自动使用新域名", "target": "", "last_at": ""}
        targets = recent_targets(base)
        ok_count = 0
        last_note = ""
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(45.0, connect=15.0),
            follow_redirects=False,
            headers={
                "User-Agent": "MyBlogArchive/1.0 (blog archive sync)",
                "Accept": "text/html,application/xhtml+xml",
            },
        ) as client:
            for index, target in enumerate(targets):
                try:
                    res = await client.get(SPN_ENDPOINT + target)
                    if res.status_code < 400:
                        ok_count += 1
                    elif res.status_code == 429:
                        last_note = "Internet Archive 说请求太频繁，把间隔调长一点再试"
                    else:
                        last_note = f"Internet Archive 返回 HTTP {res.status_code}"
                except httpx.TimeoutException:
                    last_note = "连接 Internet Archive 超时，检查服务器出网"
                except Exception:
                    last_note = "连不上 Internet Archive，检查服务器出网"
                if index < len(targets) - 1:
                    await asyncio.sleep(2)
        if not ok_count:
            return _record(last_note or "提交失败，稍后再试", base)
        if ok_count < len(targets):
            return _record(f"已提交 {ok_count}/{len(targets)} 个地址，其余失败：{last_note}", base)
        return _record(f"已提交 {ok_count} 个地址到互联网档案馆", base)


_task: asyncio.Task | None = None


def running() -> bool:
    return _lock.locked() or bool(_task and not _task.done())


def start_background() -> bool:
    """后台手动同步：接口立刻返回，前端轮询状态，避免请求挂两分钟。"""
    global _task
    if running():
        return False
    _task = asyncio.create_task(sync_once())
    def _consume(task):
        try:
            task.exception()
        except (asyncio.CancelledError, Exception):
            pass
    _task.add_done_callback(_consume)
    return True


async def sync_if_due() -> dict | None:
    if running():
        return None
    s = common.get_settings_dict((
        "archive_enabled", "archive_interval_hours", "archive_last_at",
    ))
    if (s["archive_enabled"] or "0") != "1":
        return None
    if common.get_setting("maintenance_enabled", "0") == "1":
        return None
    hours = interval_hours(s["archive_interval_hours"])
    if not _due(s["archive_last_at"] or "", hours):
        return None
    return await sync_once()
