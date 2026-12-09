"""跨域（CORS）：白名单 / 黑名单两种模式，默认关闭。

为什么需要它：把前台部署到 Cloudflare Pages 之类的静态托管后，浏览器会
从 Pages 域名去请求本站的 ``/api/*``，属于跨域请求。这里按设置决定是否
放行、以及放行哪些来源。

设置项（都在后台「站点与访问 → 跨域访问」里改）：
- ``cors_enabled``  ``1`` / ``0``，默认关（关掉时一个 CORS 头都不加）
- ``cors_mode``     ``whitelist``（只放行列表里的）/ ``blacklist``（只拦列表里的）
- ``cors_origins``  一行一个来源，支持 ``https://*.example.com`` 这种通配

配置读得比较频繁，所以带一个很短的进程内缓存，保存设置时立刻失效。
"""
from __future__ import annotations

import re
import time
from urllib.parse import urlsplit

from . import common

CACHE_TTL = 10.0
_cache: dict = {"at": 0.0, "cfg": None}

_ORIGIN_RE = re.compile(r"^(?:https?://)?(?:\*\.)?[a-z0-9.-]+(?::[0-9]{1,5})?$")


def _normalize_origin(value: str) -> str:
    """把用户填的地址收敛成小写、不带结尾斜杠的形式。"""
    raw = (value or "").strip().lower()
    if raw.startswith("http://") or raw.startswith("https://"):
        parts = urlsplit(raw)
        raw = f"{parts.scheme}://{parts.netloc}"
    return raw.rstrip("/")


def parse_origins(raw: str) -> list[str]:
    """把多行文本拆成来源列表；顺手丢掉明显不是域名的东西。"""
    items: list[str] = []
    for line in re.split(r"[\s,]+", raw or ""):
        item = _normalize_origin(line)
        if not item:
            continue
        if not _ORIGIN_RE.match(item):
            continue
        if item not in items:
            items.append(item)
        if len(items) >= 100:
            break
    return items


def load_config() -> dict:
    enabled = common.get_setting("cors_enabled", "0") == "1"
    mode = (common.get_setting("cors_mode", "whitelist") or "whitelist").strip().lower()
    if mode not in ("whitelist", "blacklist"):
        mode = "whitelist"
    origins = parse_origins(common.get_setting("cors_origins", "") or "")
    return {"enabled": enabled, "mode": mode, "origins": origins}


def snapshot() -> dict:
    now = time.monotonic()
    cfg = _cache["cfg"]
    if cfg is not None and now - _cache["at"] < CACHE_TTL:
        return cfg
    try:
        cfg = load_config()
    except Exception:  # 数据库还没就绪时按「关闭」处理，绝不让中间件崩掉
        cfg = {"enabled": False, "mode": "whitelist", "origins": []}
    _cache["cfg"] = cfg
    _cache["at"] = now
    return cfg


def invalidate_cache() -> None:
    _cache["cfg"] = None
    _cache["at"] = 0.0


def safe_origin(value: str) -> str:
    """Origin 会原样写回响应头：去掉控制字符并限长，防止头注入。"""
    raw = (value or "").strip()[:200]
    if not raw or not re.fullmatch(r"[A-Za-z0-9.:/_~%\-]+", raw):
        return ""
    return raw


def same_origin(origin: str, host: str) -> bool:
    """Origin 和当前请求的 Host 一致（含端口）就算同源，永远放行。"""
    if not origin or not host:
        return False
    try:
        return urlsplit(origin).netloc.lower() == host.strip().lower()
    except ValueError:
        return False


def _match(pattern: str, origin: str) -> bool:
    pattern = _normalize_origin(pattern)
    origin = _normalize_origin(origin)
    if not pattern or not origin:
        return False
    p_parts = urlsplit(pattern) if "://" in pattern else None
    o_parts = urlsplit(origin) if "://" in origin else None
    if o_parts is None:
        return False
    if p_parts is None:
        # 只写了域名：不挑协议，比 host（含端口）
        return pattern == o_parts.netloc.lower()
    if p_parts.scheme != o_parts.scheme:
        return False
    p_host = p_parts.netloc.lower()
    o_host = o_parts.netloc.lower()
    if p_host.startswith("*."):
        suffix = p_host[1:]  # ".example.com"
        base = p_host[2:]
        return o_host == base or o_host.endswith(suffix)
    return p_host == o_host


def origin_allowed(origin: str, cfg: dict | None = None) -> bool:
    cfg = cfg or snapshot()
    if not cfg.get("enabled"):
        return False
    patterns = cfg.get("origins") or []
    hit = any(_match(p, origin) for p in patterns)
    return hit if cfg.get("mode") == "whitelist" else not hit
