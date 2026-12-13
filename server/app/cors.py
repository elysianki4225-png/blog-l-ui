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
    _hosts_cache["at"] = 0.0


_hosts_cache: dict = {"at": 0.0, "hosts": []}


def site_hosts() -> list[str]:
    """后台配置的博客 / 管理域名（缓存 10 秒，避免每个跨域请求都读文件）。"""
    now = time.monotonic()
    if now - _hosts_cache["at"] < CACHE_TTL:
        return _hosts_cache["hosts"]
    hosts: list[str] = []
    try:
        from . import site_config
        cfg = site_config.load()
        hosts = [h for h in (cfg.blog_host, cfg.admin_host) if h]
    except Exception:
        hosts = []
    _hosts_cache["hosts"] = hosts
    _hosts_cache["at"] = now
    return hosts


def safe_origin(value: str) -> str:
    """Origin 会原样写回响应头：去掉控制字符并限长，防止头注入。"""
    raw = (value or "").strip()[:200]
    if not raw or not re.fullmatch(r"[A-Za-z0-9.:/_~%\-]+", raw):
        return ""
    return raw


def _split_host(value: str) -> tuple[str, int | None]:
    raw = (value or "").strip().lower()
    if "://" in raw:
        parts = urlsplit(raw)
        return parts.hostname or "", parts.port
    host, _, port = raw.partition(":")
    try:
        return host, int(port) if port else None
    except ValueError:
        return host, None


def same_origin(origin: str, host: str) -> bool:
    """Origin 和本站某个 Host 指向同一台机器就算同源，永远放行。

    反向代理可能把 Host 改写成内网地址、或者去掉端口，所以这里不只比字符串：
    优先比主机名，端口只在两边都明确写了且不同时才算不同源。
    """
    if not origin or not host:
        return False
    try:
        o_host, o_port = _split_host(origin)
        h_host, h_port = _split_host(host)
    except ValueError:
        return False
    if not o_host or o_host != h_host:
        return False
    if o_port and h_port and o_port != h_port:
        return False
    return True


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
        # 只写了域名：不挑协议，比 host（含端口）。裸 wildcard 也是
        # parse_origins 支持的输入形式（例如 *.example.com），但仍只匹配
        # 子域，不包含根域。
        host = o_parts.netloc.lower()
        if pattern.startswith("*."):
            suffix = pattern[1:]
            return host.endswith(suffix) and len(host) > len(suffix)
        return pattern == host
    if p_parts.scheme != o_parts.scheme:
        return False
    p_host = p_parts.netloc.lower()
    o_host = o_parts.netloc.lower()
    if p_host.startswith("*."):
        # A wildcard subdomain must not implicitly grant the apex domain. Keep
        # the match boundary explicit so `*.example.com` allows `a.example.com`
        # but not `example.com` or `badexample.com`.
        suffix = p_host[1:]  # ".example.com"
        return o_host.endswith(suffix) and len(o_host) > len(suffix)
    return p_host == o_host


def origin_allowed(origin: str, cfg: dict | None = None) -> bool:
    cfg = cfg or snapshot()
    if not cfg.get("enabled"):
        return False
    patterns = cfg.get("origins") or []
    hit = any(_match(p, origin) for p in patterns)
    return hit if cfg.get("mode") == "whitelist" else not hit
