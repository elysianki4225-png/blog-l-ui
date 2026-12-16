"""站点防护：防扒站过滤 + 维护模式（熔断）。

防扒站只能挡住常见镜像工具、脚本和站外盗链，不可能让浏览器看不到前端源码：
网页必须下载到浏览器才能显示。这里做的是把「批量扒站」的成本抬高，同时给
搜索引擎和互联网档案馆留正常入口。
"""
from __future__ import annotations

import html
import ipaddress
import time
from urllib.parse import urlsplit

from . import common

DEFAULT_MAINTENANCE_TEXT = "站点正在维护，请稍后再来。"
DEFAULT_LOG_RETENTION_HOURS = 48
MAX_LOG_RETENTION_HOURS = 24 * 365

# 常见下载/镜像/脚本客户端；只做 UA 层面的拦截，正常浏览器不受影响
SCRAPER_TOKENS = (
    "curl/", "wget/", "wget ", "python-requests", "python-urllib", "aiohttp",
    "httpx/", "scrapy", "httrack", "webcopier", "teleport", "sitesucker",
    "aria2", "libwww-perl", "go-http-client", "java/", "okhttp", "node-fetch",
    "undici", "axios/", "headlesschrome", "phantomjs", "puppeteer", "playwright",
    "selenium", "postmanruntime", "insomnia", "zgrab", "masscan", "nuclei",
    "sqlmap", "nikto", "acunetix", "wpscan", "lftp", "axel", "httpie",
)

# 正常收录的搜索引擎：防扒站不能把它们一起挡掉，否则站点会从搜索结果里消失
SEARCH_BOT_TOKENS = (
    "googlebot", "bingbot", "baiduspider", "yandexbot", "duckduckbot",
    "applebot", "sogou", "360spider", "haosouspider", "yisouspider",
    "petalbot", "toutiaospider", "quarkbot", "kuaishouspider",
)

# 互联网档案馆（Wayback Machine / Save Page Now）
ARCHIVE_BOT_TOKENS = (
    "ia_archiver", "archive.org_bot", "internetarchive", "wayback",
    "web.archive.org",
)
# 互联网档案馆抓取节点（UA 被伪装时兜底）；只影响放行，不会误伤普通访客
ARCHIVE_NETS = tuple(ipaddress.ip_network(cidr) for cidr in (
    "207.241.224.0/20",
    "208.70.24.0/21",
))

_cache = {"ts": 0.0, "ver": -1, "cfg": None}


def invalidate_cache() -> None:
    _cache["ts"] = 0.0
    _cache["ver"] = -1
    _cache["cfg"] = None


def snapshot() -> dict:
    """5 秒缓存 + 设置版本号联动，后台保存/导入/恢复后会立即失效。"""
    now = time.time()
    ver = common.settings_cache_version()
    if _cache["cfg"] is not None and _cache["ver"] == ver and now - _cache["ts"] < 5:
        return _cache["cfg"]
    s = common.get_settings_dict((
        "antiscrape_enabled", "maintenance_enabled", "maintenance_message",
    ))
    message = (s["maintenance_message"] or "").strip()[:300] or DEFAULT_MAINTENANCE_TEXT
    cfg = {
        "antiscrape": (s["antiscrape_enabled"] or "1") == "1",
        "maintenance": (s["maintenance_enabled"] or "0") == "1",
        "message": message,
    }
    _cache["cfg"] = cfg
    _cache["ver"] = ver
    _cache["ts"] = now
    return cfg


def log_retention_hours() -> int:
    try:
        raw = common.get_setting("log_retention_hours", str(DEFAULT_LOG_RETENTION_HOURS))
        value = int(raw.strip() if isinstance(raw, str) else raw) if str(raw or "").strip() else DEFAULT_LOG_RETENTION_HOURS
    except (TypeError, ValueError):
        value = DEFAULT_LOG_RETENTION_HOURS
    return min(MAX_LOG_RETENTION_HOURS, max(1, value))


def bot_kind(user_agent: str) -> str:
    ua = (user_agent or "").strip().lower()
    if not ua:
        return ""
    if any(token in ua for token in ARCHIVE_BOT_TOKENS):
        return "archive"
    if any(token in ua for token in SEARCH_BOT_TOKENS):
        return "search"
    if any(token in ua for token in SCRAPER_TOKENS):
        return "scraper"
    return ""


def is_archive_ip(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address((ip or "").strip())
    except ValueError:
        return False
    return any(addr in net for net in ARCHIVE_NETS if addr.version == net.version)


def cross_site_source(path: str, headers: dict) -> bool:
    """站外盗链 CSS/JS：只放行同源页面或直接打开，不给别的站点当素材库。"""
    if not (path.startswith("/static/blog/") or path.startswith("/static/shared/")):
        return False
    if (headers.get("sec-fetch-site", "") or "").lower() == "cross-site":
        return True
    referer = headers.get("referer", "") or ""
    if not referer:
        return False
    try:
        ref_host = (urlsplit(referer).hostname or "").lower()
        req_host = (urlsplit("//" + headers.get("host", "")).hostname or "").lower()
    except ValueError:
        return False
    return bool(ref_host and req_host and ref_host != req_host)


def render_maintenance(title: str, message: str) -> str:
    safe_title = html.escape(title or "站点维护")
    safe_message = html.escape(message or DEFAULT_MAINTENANCE_TEXT).replace("\n", "<br>")
    return f"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow">
<title>{safe_title} · 维护中</title>
<style>
body{{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;padding:24px;
background:#141218;color:#e6e0e9;font-family:system-ui,-apple-system,"PingFang SC","Microsoft YaHei",sans-serif}}
.card{{max-width:460px;width:100%;padding:40px 34px;border-radius:24px;background:#1d1b20;
border:1px solid #322f35;text-align:center}}
h1{{font-size:22px;margin:0 0 14px}}p{{margin:0;color:#cac4d0;line-height:1.9;font-size:14px}}
</style></head><body><div class="card"><h1>{safe_title}</h1><p>{safe_message}</p></div></body></html>"""


def render_scrape_blocked(site_title: str) -> str:
    safe_title = html.escape(site_title or "我的博客")
    return f"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow">
<title>访问被拒绝</title>
<style>
body{{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;padding:24px;
background:#141218;color:#e6e0e9;font-family:system-ui,-apple-system,"PingFang SC","Microsoft YaHei",sans-serif}}
.card{{max-width:440px;width:100%;padding:38px 32px;border-radius:24px;background:#1d1b20;
border:1px solid #322f35;text-align:center}}
h1{{font-size:21px;margin:0 0 12px}}p{{margin:0;color:#cac4d0;line-height:1.9;font-size:14px}}
</style></head><body><div class="card"><h1>本站不允许镜像或批量抓取</h1>
<p>{safe_title} 只对正常浏览器、搜索引擎和互联网档案馆开放。如果你是在做备份或研究，请先联系管理员。</p>
</div></body></html>"""
