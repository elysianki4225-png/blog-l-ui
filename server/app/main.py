"""我的博客 —— FastAPI 主程序
博客前台（blog host）+ 管理后台（admin host）同一进程同一端口，由 Caddy 按域名分发。
"""
from typing import Optional
import asyncio
import collections
import hashlib
import html as _html
import ipaddress
import json
import logging
import mimetypes
import re
import threading
import time
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from starlette.datastructures import Headers, MutableHeaders
from urllib.parse import urlparse

from . import admin_cf, admin_core, admin_health, admin_net, admin_passkeys, admin_posts, admin_sec, admin_site, admin_storage, archive_sync, cloudflare, comments, common, community, cors, db, geo, media_store, public, request_limits, security, site_config, site_guard, turnstile, xray
from .config import CONFIG, DEV_MODE, refresh as refresh_config
from .image_types import is_display_image_mime
from .limits import ExpiringSet

APP_DIR = Path(__file__).resolve().parent.parent / "static"
BLOG_DIR = APP_DIR / "blog"
ADMIN_DIR = APP_DIR / "admin"

APP_VERSION = admin_core.APP_VERSION


def _host_scope(host: str) -> str:
    host = (host or "").split(":")[0].lower()
    admin_host = (CONFIG.get("admin_host") or "").lower()
    blog_host = (CONFIG.get("blog_host") or "").lower()
    if admin_host and host == admin_host:
        return "admin"
    if blog_host and host == blog_host:
        return "blog"
    # 两个域名都没配置（开发 / 端口直连）时，只把 admin. 开头的子域当后台入口。
    # 不能用 startswith("admin")：adminx.example.com、administrator.example.com
    # 会被误判成后台域名，进而跳过博客侧的封禁 / 维护 / 风控闸门，还会把后台
    # 面板页面暴露在任意主机名下。配置了任一域名时一律精确匹配，不做前缀猜测。
    if not admin_host and not blog_host and host.startswith("admin."):
        return "admin"
    return "blog"


def _public_data_api(path: str) -> bool:
    """/api 下的公开数据接口（文章 / 搜索 / 标签 / 统计 / 留言 / 相册 / 友链等）。

    这些接口在任何域名上都要受封禁 / 维护 / 风控 / Turnstile 约束——管理域名
    只是后台操作面（面板页面、静态与媒体资源、/api/admin、/api/turnstile），
    不能成为绕过博客侧闸门读内容、发留言的通道。TurnstileMiddleware 早已按
    这个策略执行（见其类注释），本函数让封禁 / 维护 / 风控闸门与其保持一致。
    """
    return path.startswith("/api/") and not (
        path.startswith("/api/admin") or path.startswith("/api/turnstile")
    )


def _is_loopback_host(host: str) -> bool:
    """只把真正的本机 Host 当作应急入口，避免公网博客域名继续提供后台页面。"""
    try:
        name = (urlparse(f"//{host or ''}").hostname or "").lower()
    except ValueError:
        return False
    return name in ("localhost", "127.0.0.1", "::1")


BLOCKED_PAGE = """<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>访问被拒绝</title>
<style>body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
background:#141218;color:#e6e0e9;font-family:system-ui,-apple-system,"PingFang SC","Microsoft YaHei",sans-serif}
.card{max-width:420px;padding:40px 32px;border-radius:28px;background:#1d1b20;text-align:center}
h1{font-size:22px;margin:0 0 12px}p{margin:0;color:#cac4d0;line-height:1.7;font-size:14px}</style>
</head><body><div class="card"><h1>访问被拒绝</h1><p>该地址已被加入本站的访问限制列表。如果您认为这是误封，请联系管理员。</p></div></body></html>"""


BLOG_CSP = (
    "default-src 'self'; "
    # 文章可嵌入外站图片/视频；脚本只允许本站与 Cloudflare Turnstile。
    "img-src 'self' data: blob: http: https:; "
    "media-src 'self' http: https: blob:; "
    "style-src 'self' 'unsafe-inline'; "
    # unsafe-eval 仅用于文章自定义 JS 的 new Function 沙箱；不允许任意 https 脚本。
    "script-src 'self' 'unsafe-inline' 'unsafe-eval' https://challenges.cloudflare.com; "
    "connect-src 'self' https://challenges.cloudflare.com; "
    "font-src 'self' data:; "
    # 文章里可能嵌 B 站 / YouTube 播放器；iframe 只允许 https，脚本仍只允许本站与 Turnstile。
    "frame-src 'self' https:; child-src 'self' https:; "
    "frame-ancestors 'self'; base-uri 'self'; form-action 'self'"
)


ADMIN_CSP = (
    "default-src 'self'; "
    # 登录失败较多时后台会加载 Cloudflare Turnstile；它的脚本、iframe 和回调都不在本站
    "img-src 'self' data: blob: https: https://challenges.cloudflare.com; "
    "media-src 'self' https: blob:; "
    "style-src 'self' 'unsafe-inline'; "
    "script-src 'self' 'unsafe-inline' https://challenges.cloudflare.com; "
    "connect-src 'self' https://challenges.cloudflare.com; "
    "font-src 'self' data:; "
    "frame-src https://challenges.cloudflare.com; "
    "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
)


def _trusted_cloudflare_scheme(scope, headers: Headers) -> str:
    """从经验证的 Cloudflare 代理请求读取访客协议（Flexible 模式会用到）。

    Cloudflare Flexible 会以 HTTP 回源，即使浏览器到 Cloudflare 的连接是 HTTPS；
    Caddy 因此把 X-Forwarded-Proto 设为 http。只在代理链末端确实是 Cloudflare
    网段、且 CF-Connecting-IP / CF-Visitor 格式有效时才采信外部协议，避免客户端
    直接伪造这些头来绕过 CSRF 同源校验。
    """
    client = scope.get("client")
    peer = str(client[0] if isinstance(client, (list, tuple)) else client or "").strip()
    xff = (headers.get("x-forwarded-for", "") or "").split(",")
    last_hop = xff[-1].strip() if xff else ""
    try:
        peer_is_loopback = ipaddress.ip_address(peer).is_loopback
    except ValueError:
        peer_is_loopback = False
    # XFF is only trustworthy here when the direct peer is our local Caddy; otherwise
    # accept a peer already rewritten by Uvicorn only if that peer is itself Cloudflare.
    through_cloudflare = common._is_cf_ip(peer) or (
        peer_is_loopback and common._is_cf_ip(last_hop)
    )
    if not through_cloudflare:
        return ""

    # CF-Connecting-IP is expected on proxied requests; require a valid IP as an
    # additional sanity check before trusting CF-Visitor's scheme field.
    try:
        ipaddress.ip_address((headers.get("cf-connecting-ip", "") or "").strip())
        visitor = json.loads(headers.get("cf-visitor", "") or "")
    except (ValueError, TypeError, json.JSONDecodeError):
        return ""
    scheme = visitor.get("scheme") if isinstance(visitor, dict) else ""
    return scheme.lower() if scheme in ("http", "https") else ""


def _origin_ok(scope) -> bool:
    """CSRF 兜底：带 Origin/Referer 的写请求必须是自己的域名。

    curl / 脚本没有这两个头，直接放行（它们本来也不带 cookie 域限制问题）；
    浏览器跨站提交表单 / fetch 时一定会带 Origin，对不上就 403。
    """
    headers = Headers(scope=scope)
    raw = headers.get("origin") or headers.get("referer") or ""
    if not raw:
        return True
    try:
        parsed = urlparse(raw)
        scheme = (parsed.scheme or "").lower()
        if scheme not in ("http", "https") or parsed.username or parsed.password:
            return False
        host = (parsed.hostname or "").lower().rstrip(".")
        port = parsed.port or (443 if scheme == "https" else 80)
    except (TypeError, ValueError):
        return False
    if not host:
        return False

    # Origin equality includes scheme and effective port, not just hostname. Cookies
    # are not port-scoped, so treating https://admin.example:8443 as the same origin
    # as https://admin.example would let a service on the alternate port forge writes.
    req_host_raw = (headers.get("host", "") or "").strip()
    try:
        req_parts = urlparse("//" + req_host_raw)
        req_host = (req_parts.hostname or "").lower().rstrip(".")
        req_port = req_parts.port
    except ValueError:
        return False
    forwarded_proto = (headers.get("x-forwarded-proto") or "").split(",", 1)[0].strip().lower()
    req_scheme = forwarded_proto if forwarded_proto in ("http", "https") else (scope.get("scheme") or "http").lower()
    if host == req_host and scheme != req_scheme:
        # Cloudflare Flexible：浏览器是 HTTPS，Cloudflare 到 Caddy / 应用却是 HTTP。
        # 仅对已由代理链 IP 验证的 Cloudflare 请求采信 CF-Visitor，普通请求仍按
        # 实际 scheme 严格校验，不能通过伪造 X-Forwarded-Proto / CF 头绕过 CSRF。
        cf_scheme = _trusted_cloudflare_scheme(scope, headers)
        if cf_scheme == scheme:
            req_scheme = cf_scheme
    req_effective_port = req_port or (443 if req_scheme == "https" else 80)
    if host == req_host and scheme == req_scheme and port == req_effective_port:
        return True

    # 只有反代把 Host 改成回环地址时才退回配置里的域名；仍按配置的外部
    # TLS 模式与端口精确匹配，不能把博客域名或另一个端口当成管理员 Origin。
    if req_host in ("127.0.0.1", "localhost", "::1"):
        try:
            cfg = site_config.load()
            # This helper is only used for admin pages and /api/admin writes. A
            # blog-domain Origin must never be accepted as a fallback for admin CSRF.
            domain = cfg.admin
            if domain.host == host:
                external_scheme = "http" if domain.tls_mode == "off" else "https"
                external_port = domain.http_port if external_scheme == "http" else domain.https_port
                if scheme == external_scheme and port == external_port:
                    return True
        except Exception:
            pass
    return False


def _safe_header_list(raw: Optional[str]) -> bytes:
    """把预检里的 header 名单收敛成字母、数字、逗号、连字符，防止头注入。"""
    text = (raw or "content-type, authorization").lower()
    text = "".join(ch for ch in text if ch.isalnum() or ch in ", -_")[:300]
    return (text or "content-type, authorization").encode()


class CorsMiddleware:
    """API 跨域：按白名单 / 黑名单放行其它域名（默认关闭）。

    只对前台接口（``/api/*``，不含 ``/api/admin/*``）生效：静态资源与媒体不
    经过这里；后台接口永远不开放跨域，避免把管理数据暴露给别的站点。
    同源请求一律直接放行，不受名单影响。
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "") or ""
        if not path.startswith("/api/") or path.startswith("/api/admin"):
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        origin = cors.safe_origin(headers.get("origin", ""))
        if not origin:
            await self.app(scope, receive, send)
            return
        cfg = cors.snapshot()
        if not cfg.get("enabled"):
            await self.app(scope, receive, send)
            return
        # 本站永远放行真正同源的请求。不能采信 X-Forwarded-Host：浏览器跨站
        # 请求可以自带这个头。反代改写 Host 时，再用站点配置中的完整公开 Origin
        # 兜底；scheme 与有效端口必须完全相同，避免其他端口的服务绕过跨域策略。
        request_scheme = _trusted_cloudflare_scheme(scope, headers) or (scope.get("scheme") or "http")
        targets = []
        request_host = headers.get("host", "")
        if request_host:
            targets.append(f"{request_scheme}://{request_host}")
            # Only use configured public names when a local reverse proxy rewrote Host.
            # Treating both configured domains as interchangeable would silently exempt
            # a genuinely cross-origin request from the CORS policy.
            try:
                request_hostname = urlparse("//" + request_host).hostname or ""
                local_host = request_hostname.lower() == "localhost"
                if request_hostname:
                    local_host = local_host or ipaddress.ip_address(request_hostname).is_loopback
            except (TypeError, ValueError):
                local_host = False
            if local_host:
                targets.extend(cors.site_origins())
        if any(cors.same_origin(origin, target) for target in targets):
            await self.app(scope, receive, send)
            return
        if not cors.origin_allowed(origin, cfg):
            reason = "这个来源不在跨域白名单里" if cfg.get("mode") == "whitelist" else "这个来源已被跨域黑名单拦截"
            body = json.dumps({"detail": reason + "（可在后台「站点与访问 → 跨域访问」里调整）"}, ensure_ascii=False).encode()
            await send({"type": "http.response.start", "status": 403,
                        "headers": [(b"content-type", b"application/json; charset=utf-8"),
                                    (b"content-length", str(len(body)).encode()),
                                    (b"cache-control", b"no-store"),
                                    (b"vary", b"Origin")]})
            await send({"type": "http.response.body", "body": body})
            return

        is_preflight = scope.get("method") == "OPTIONS" and bool(headers.get("access-control-request-method"))
        if is_preflight:
            await send({"type": "http.response.start", "status": 204, "headers": [
                (b"access-control-allow-origin", origin.encode()),
                (b"access-control-allow-credentials", b"true"),
                (b"access-control-allow-methods", b"GET, POST, PUT, PATCH, DELETE, OPTIONS"),
                (b"access-control-allow-headers", _safe_header_list(headers.get("access-control-request-headers"))),
                (b"access-control-max-age", b"600"),
                (b"vary", b"Origin"),
                (b"content-length", b"0"),
            ]})
            await send({"type": "http.response.body", "body": b""})
            return

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                out = MutableHeaders(scope=message)
                out["Access-Control-Allow-Origin"] = origin
                out["Access-Control-Allow-Credentials"] = "true"
                out["Access-Control-Expose-Headers"] = "Content-Disposition"
                existing = out.get("Vary")
                out["Vary"] = f"{existing}, Origin" if existing and "origin" not in existing.lower() else "Origin"
            await send(message)

        await self.app(scope, receive, send_wrapper)


class AdminSecurityMiddleware:
    """管理后台加固：CSRF 同源校验 + 安全响应头（禁止被嵌套 / 禁止缓存 / CSP）。"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "") or ""
        is_admin = path == "/admin" or path.startswith("/admin/") or path.startswith("/api/admin")
        if not is_admin:
            await self.app(scope, receive, send)
            return
        if path.startswith("/api/admin") and scope.get("method") in ("POST", "PUT", "PATCH", "DELETE"):
            if not _origin_ok(scope):
                body = '{"detail":"跨站请求被拒绝（Origin 不匹配）"}'.encode()
                await send({"type": "http.response.start", "status": 403,
                            "headers": [(b"content-type", b"application/json; charset=utf-8"),
                                        (b"content-length", str(len(body)).encode())]})
                await send({"type": "http.response.body", "body": body})
                return

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["X-Frame-Options"] = "DENY"
                headers["X-Content-Type-Options"] = "nosniff"
                headers["Referrer-Policy"] = "no-referrer"
                headers["X-Robots-Tag"] = "noindex, nofollow"
                headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
                if not path.startswith("/api/admin"):
                    headers["Cache-Control"] = "no-store"
                ctype = (headers.get("content-type") or "").lower()
                if "text/html" in ctype:
                    headers["Content-Security-Policy"] = ADMIN_CSP
            await send(message)

        await self.app(scope, receive, send_wrapper)


class BlogSecurityMiddleware:
    """博客前台安全头：补齐应用层 CSP / 点击劫持 / 嗅探 / 权限策略。

    后台由 AdminSecurityMiddleware 单独处理；这里只给非后台 HTML 响应加头，
    静态资源与媒体仍由 CacheControlMiddleware 管缓存。
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "") or ""
        if (path == "/admin" or path.startswith("/admin/")
                or path.startswith("/api/admin")):
            await self.app(scope, receive, send)
            return

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                ctype = (headers.get("content-type") or "").lower()
                def _setdefault(name: str, value: str) -> None:
                    if not headers.get(name):
                        headers[name] = value

                if "text/html" in ctype:
                    _setdefault("X-Frame-Options", "SAMEORIGIN")
                    _setdefault("X-Content-Type-Options", "nosniff")
                    _setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
                    _setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
                    _setdefault("Content-Security-Policy", BLOG_CSP)
            await send(message)

        await self.app(scope, receive, send_wrapper)


class CacheControlMiddleware:
    """统一缓存策略：/api 与 /media（用户数据）一律 no-store；
    静态资源 no-cache（仍可走 ETag 304 快路径）——杜绝浏览器/中间代理
    （如部分手机省流代理、企业网络代理）把 API 或旧版 JS/CSS 缓存住。"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        # /media 的成功响应（原图 / Range / 缩略图）自己带了精确的缓存策略：
        # 原图 public、后台缩略图 private。这里只在处理器没写 Cache-Control 时兜底，
        # 不能像 API 那样无条件覆盖，否则所有媒体都会退化成 no-store、每次播放都回源。
        media_cache = path.startswith("/media")
        if path.startswith("/api"):
            value = b"no-store"
        elif media_cache:
            value = b"no-store"
        elif path.startswith("/static") or path.startswith("/favicon"):
            value = b"no-cache"
        else:
            await self.app(scope, receive, send)
            return

        async def send_wrapper(message):
            if message.get("type") == "http.response.start":
                existing = [(k, v) for k, v in message.get("headers", []) if k.lower() == b"cache-control"]
                if media_cache and existing:
                    await send(message)
                    return
                headers = [(k, v) for k, v in message.get("headers", []) if k.lower() != b"cache-control"]
                headers.append((b"cache-control", value))
                message = dict(message, headers=headers)
            await send(message)

        await self.app(scope, receive, send_wrapper)


# ---------- 访客日志异步批量落库 ----------
# 每次博客页面浏览原本都在请求路径上同步写 visit_log + 日计数器 + geo 聚合，在 SQLite
# 单写者锁下会把所有请求串行化（实测并发吞吐不升反降）。这里把写入缓冲到内存队列，
# 由后台循环每 2 秒在线程池批量提交一次；队列超过阈值时也在线程池触发刷盘，
# 保证即便后台循环没起来（例如未触发 lifespan 的测试）也不会在请求线程同步写库。
_visit_queue: "collections.deque" = collections.deque()
_visit_queue_lock = threading.Lock()
_VISIT_FLUSH_THRESHOLD = 500
def _browser_fingerprint(headers: dict) -> str:
    """Shared bounded header profile; retained here for visitor-log call sites."""
    return security.browser_fingerprint(headers)


def _enqueue_visit(rec: dict) -> None:
    with _visit_queue_lock:
        _visit_queue.append(rec)
        over = len(_visit_queue) >= _VISIT_FLUSH_THRESHOLD
        if over:
            batch = list(_visit_queue)
            _visit_queue.clear()
        else:
            batch = None
    if over:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            # 无运行中的事件循环时只可能出现在同步运维/测试调用里，兜底保证数据落库。
            _flush_visits(batch)
        else:
            _spawn_background(asyncio.to_thread(_flush_visits, batch))


def _flush_visits(batch: "list | None" = None) -> None:
    if batch is None:
        with _visit_queue_lock:
            batch = list(_visit_queue)
            _visit_queue.clear()
    if not batch:
        return
    try:
        with db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.executemany(
                "INSERT INTO visit_log(ts, day, ip_raw, ip_mask, ip_tag, ua, fingerprint, path, score, malicious, reasons) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [(r["now"], r["day"], r["ip"], r["ip_mask"], r["ip_tag"], r["ua"],
                  r.get("fingerprint", "{}"), r["path"], r["score"], r["malicious"], r["reasons"]) for r in batch],
            )
            per_day: dict[str, int] = {}
            for r in batch:
                if r["is_page_view"]:
                    per_day[r["day"]] = per_day.get(r["day"], 0) + 1
            for day, n in per_day.items():
                db.bump_daily_counter(conn, day, n)
            for r in batch:
                try:
                    geo.bump_for_logged_visit(conn, r["day"], r["ip"], bool(r["malicious"]))
                except Exception:
                    pass
            conn.commit()
    except Exception:
        # 与原实现「单次写失败只影响该次日志，之后请求继续写」一致，同时把批次放回队首重试。
        # 避免临时 SQLITE_BUSY / 磁盘抖动直接永久丢弃整批访问记录。
        with _visit_queue_lock:
            _visit_queue.extendleft(reversed(batch))
        logging.getLogger("myblog").exception("批量写入访客日志失败；已保留队列等待重试")


async def _visit_flush_loop() -> None:
    while True:
        try:
            await asyncio.sleep(2)
        except asyncio.CancelledError:
            break
        await asyncio.to_thread(_flush_visits)


def _process_auto_block(ip: str, now: str, malicious: int) -> None:
    """自动封禁的配置读取、画像检查与 SQLite 写入均在线程池执行。"""
    if common.get_setting("auto_block", "0") != "1":
        return
    verdict = security.assess_ip(ip)
    # 可疑 IP 顺手补查机房 / 代理画像；本次判定先用已有缓存，
    # 下一次判定就能把机房特征算进去。脚本探测 / 大量 4xx 不一定
    # 达到单请求的 malicious 阈值，所以这里用聚合信号触发。
    if (malicious or verdict.get("sensitive") or verdict.get("script")
            or verdict.get("errors", 0) >= 3):
        try:
            geo.request_profile(ip)
        except Exception:
            pass
    if verdict.get("block"):
        cidr = security.normalize_ip_or_cidr(ip)
        if cidr:
            with db.connect() as conn:
                conn.execute(
                    "INSERT OR IGNORE INTO ip_blocks(cidr, reason, created_at, created_by) "
                    "VALUES (?, ?, ?, 'auto')",
                    (cidr, security.auto_block_reason(verdict), now),
                )
                conn.commit()
            security.invalidate_blocklist()


class VisitGuardMiddleware:
    """纯 ASGI 中间件：IP 封禁拦截 + 访客日志（仅博客域名），含恶意评分；留存时长由后台设置。
    不依赖 BaseHTTPMiddleware，内存占用低、无响应体缓冲。"""

    EXCLUDED = ("/api", "/media", "/static", "/favicon", "/robots", "/healthz")
    # 管理 API 和 /admin 应急入口都不拦封禁，避免管理员误封自己后无法解封
    ADMIN_PATHS = ("/api/admin", "/admin")

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        method = scope.get("method", "GET")
        headers = {}
        for k, v in scope.get("headers", []):
            try:
                headers[k.decode("latin-1").lower()] = v.decode("latin-1")
            except Exception:
                continue
        host = headers.get("host", "")
        scope_kind = _host_scope(host)
        ip = _client_ip(scope, headers)

        # 1) IP 封禁（博客侧生效；/api/admin 与 /admin 应急入口保持可达用于自救解封）。
        # 本机 / 内网地址直接放行：否则自检、Caddy 健康检查或误封会把自己锁在门外。
        # 管理域名上的后台操作面（面板页面 / 静态 / 媒体）同样放行，误封自己的管理员
        # 仍能登录解封；但公开数据接口在任何域名上都要拦——被封 IP 不能借管理域名
        # 继续读文章、搜内容或发留言。
        is_self = security.is_self_ip(ip)
        admin_surface = any(path == p or path.startswith(p + "/") for p in self.ADMIN_PATHS)
        if (not is_self and not admin_surface
                and (scope_kind != "admin" or _public_data_api(path))
                and security.ip_is_blocked(ip, db.connect)):
            body = BLOCKED_PAGE.encode("utf-8")
            await send({
                "type": "http.response.start",
                "status": 403,
                "headers": [(b"content-type", b"text/html; charset=utf-8"),
                            (b"content-length", str(len(body)).encode())],
            })
            await send({"type": "http.response.body", "body": body})
            return

        status_holder = {"status": 200}

        async def send_wrapper(message):
            if message.get("type") == "http.response.start":
                status_holder["status"] = message.get("status", 200)
            await send(message)

        await self.app(scope, receive, send_wrapper)

        # 2) 访客记录（仅博客域名，排除静态/API/媒体资源；本机 / 内网 IP 不算访客）
        if (is_self or scope_kind != "blog" or path.startswith(self.EXCLUDED)
                or path == "/admin" or path.startswith("/admin/")
                or method not in ("GET", "HEAD")):
            return
        ua = headers.get("user-agent", "")[:200]
        status_code = status_holder["status"]
        score, reasons = security.score_request(path, status_code, ua)
        malicious = 1 if score >= 4 else 0
        now = security.iso_now()
        day = security.today_str()
        ip_mask = security.mask_ip(ip)
        tag = security.ip_tag(ip)
        # HEAD 只用于探测 / 预取，不能算一次阅读（否则监控和爬虫会把 PV 刷高）
        is_page_view = (method == "GET" and (path == "/" or path.startswith("/post/"))
                        and status_code == 200)
        try:
            # 访客日志改为缓冲后由后台循环批量落库（见 _visit_flush_loop），
            # 避免每次页面浏览都在请求路径上同步写 SQLite，把并发请求串行化在单写者锁上。
            _enqueue_visit({
                "now": now,
                "day": day,
                "ip": ip,
                "ip_mask": ip_mask,
                "ip_tag": tag,
                "ua": ua,
                "fingerprint": _browser_fingerprint(headers),
                "path": path[:200],
                "score": score,
                "malicious": malicious,
                "reasons": "; ".join(reasons)[:200],
                "is_page_view": is_page_view,
            })
                # 3) 智能自动封禁：按 IP 维度聚合最近 15 分钟的访问，而不是单请求评分。
            #    进程内先数请求（便宜），达到最少请求数才触发一次线程池判定；同一 IP 最多 5 秒判一次。
            #    开关默认关闭；本机 / 内网永远不参与。
            if not is_self and security.auto_block_due(ip):
                await asyncio.to_thread(_process_auto_block, ip, now, malicious)
        except Exception:
            pass  # 日志失败绝不影响博客可用性


async def _send_json(send, status: int, payload: dict, extra_headers=()) -> None:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    await send({
        "type": "http.response.start",
        "status": status,
        "headers": [
            (b"content-type", b"application/json; charset=utf-8"),
            (b"content-length", str(len(body)).encode()),
            (b"cache-control", b"no-store"),
            *extra_headers,
        ],
    })
    await send({"type": "http.response.body", "body": body})


async def _send_blocked(send) -> None:
    body = BLOCKED_PAGE.encode("utf-8")
    await send({
        "type": "http.response.start",
        "status": 403,
        "headers": [(b"content-type", b"text/html; charset=utf-8"),
                    (b"content-length", str(len(body)).encode()),
                    (b"cache-control", b"no-store")],
    })
    await send({"type": "http.response.body", "body": body})


_risk_cache = {"ts": 0.0, "cfg": None}


def _risk_settings() -> dict:
    """风控两个开关：5 秒缓存，避免每个请求都打库。默认拦扫描器、不拦预览。"""
    now = time.time()
    if _risk_cache["cfg"] is not None and now - _risk_cache["ts"] < 5:
        return _risk_cache["cfg"]
    vals = common.get_settings_dict(["risk_scan_block", "risk_preview_block"])
    cfg = {
        "scan": (vals["risk_scan_block"] or "1") == "1",
        "preview": (vals["risk_preview_block"] or "0") == "1",
    }
    _risk_cache["cfg"] = cfg
    _risk_cache["ts"] = now
    return cfg


# 被拦日志去重：5 秒 TTL + 固定容量。原实现超过 5000 个 IP 就整表清空，
# 扫描器可以靠不停换 IP 让去重失效、把 visit_log 刷爆；这里改成精确过期。
_block_log_seen = ExpiringSet(ttl=5.0, max_keys=8192)


def _log_blocked(ip: str, headers: dict, path: str, reason: str) -> None:
    """被封的请求也写一条访客日志，方便在后台看见「为什么拦」。失败不影响响应。

    静态资源和媒体不记，避免盗链或扫描把日志表刷爆；同一 IP 最多 5 秒记一条。
    本机 / 内网地址也不记：服务器自检、Caddy 健康检查、内网监控本来就不是访客。
    """
    if path.startswith(("/static/", "/media/")) or security.is_self_ip(ip):
        return
    if _block_log_seen.seen(ip):
        return
    _block_log_seen.add(ip)
    try:
        now = security.iso_now()
        with db.connect() as conn:
            conn.execute(
                "INSERT INTO visit_log(ts, day, ip_raw, ip_mask, ip_tag, ua, fingerprint, path, score, malicious, reasons) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (now, security.today_str(), ip, security.mask_ip(ip), security.ip_tag(ip),
                 (headers.get("user-agent", "") or "")[:200], _browser_fingerprint(headers),
                 path[:200], 8, 1, reason[:200]),
            )
            conn.commit()
    except Exception:
        # 日志失败不能影响拦截本身，但也不能静默：留下一次告警便于排查磁盘 / 锁问题。
        logging.getLogger("myblog").warning("写入拦截日志失败", exc_info=True)


class SiteGuardMiddleware:
    """博客侧总闸：先看维护模式，再做防扒站（搜索引擎 / 互联网档案馆放行）。

    /admin、/api/admin 与管理域名上的后台操作面（面板 / 静态 / 媒体）永远放行，
    保证熔断时管理员还能进后台关掉；公开数据接口在任何域名上都受闸门约束。
    """

    SKIP_PATHS = ("/healthz",)

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        # root 助手改完 config.json 不会重启进程；这里按 mtime 热加载域名 / HTTPS 设置
        refresh_config()
        path = scope.get("path", "") or ""
        headers = {}
        for k, v in scope.get("headers", []):
            try:
                headers[k.decode("latin-1").lower()] = v.decode("latin-1")
            except Exception:
                continue
        host_scope = _host_scope(headers.get("host", ""))
        # Turnstile 是后台登录可能用到的组件；单域名部署时它不在 /api/admin 下面，
        # 维护模式必须放行，否则开启人机验证后管理员会被锁在登录页外面。
        turnstile_api = path.startswith("/api/turnstile/")
        admin_surface = (
            path == "/admin" or path.startswith("/admin/")
            or path.startswith("/api/admin") or turnstile_api
        )
        # 同机部署时后台也走 /static/shared，维护模式下要保证后台还能正常显示
        admin_asset = path.startswith("/static/admin/") or path.startswith("/static/shared/")
        if admin_surface or path in self.SKIP_PATHS:
            await self.app(scope, receive, send)
            return
        # 管理域名是后台操作面：面板页面 / 静态 / 媒体资源不受维护模式与防扒站
        # 影响，保证熔断时管理员还能进后台关掉。但公开数据接口必须继续受闸门
        # 约束，不能借管理域名读走博客内容（与 Turnstile 的后台域名策略一致）。
        if host_scope == "admin" and not _public_data_api(path):
            await self.app(scope, receive, send)
            return

        cfg = site_guard.snapshot()
        if cfg["maintenance"] and not admin_asset:
            title = common.get_setting("site_title", "我的博客")
            if path.startswith("/api/"):
                await _send_json(send, 503, {"detail": cfg["message"], "maintenance": True}, ((b"retry-after", b"3600"),))
            else:
                body = site_guard.render_maintenance(title, cfg["message"]).encode("utf-8")
                await send({
                    "type": "http.response.start",
                    "status": 503,
                    "headers": [
                        (b"content-type", b"text/html; charset=utf-8"),
                        (b"content-length", str(len(body)).encode()),
                        (b"cache-control", b"no-store"),
                        (b"retry-after", b"3600"),
                        (b"x-robots-tag", b"noindex, nofollow"),
                    ],
                })
                await send({"type": "http.response.body", "body": body})
            return

        if not cfg["antiscrape"]:
            await self.app(scope, receive, send)
            return

        ua = headers.get("user-agent", "")
        kind = site_guard.bot_kind(ua)
        ip = _client_ip(scope, headers)
        from_archive = kind == "archive" or site_guard.is_archive_ip(ip)
        blocked_reason = ""
        # 本机 / 内网自检（curl、httpx、监控探针）不按抓取工具拦，也不记日志
        if not security.is_self_ip(ip):
            if kind == "scraper" and not from_archive:
                blocked_reason = "防扒站：常见镜像 / 抓取工具"
            elif kind not in ("archive", "search") and not from_archive and site_guard.cross_site_source(path, headers):
                blocked_reason = "防扒站：站外盗链前端资源"

        if blocked_reason:
            _log_blocked(ip, headers, path, blocked_reason)
            if path.startswith("/api/"):
                await _send_json(send, 403, {"detail": "本站不允许批量抓取，请用正常浏览器访问"})
            else:
                title = common.get_setting("site_title", "我的博客")
                body = site_guard.render_scrape_blocked(title).encode("utf-8")
                await send({
                    "type": "http.response.start",
                    "status": 403,
                    "headers": [
                        (b"content-type", b"text/html; charset=utf-8"),
                        (b"content-length", str(len(body)).encode()),
                        (b"cache-control", b"no-store"),
                        (b"vary", b"User-Agent, Referer, Sec-Fetch-Site"),
                    ],
                })
                await send({"type": "http.response.body", "body": body})
            return

        async def send_wrapper(message):
            if message.get("type") == "http.response.start":
                out = MutableHeaders(scope=message)
                out["Vary"] = "User-Agent, Referer, Sec-Fetch-Site"
                if path.startswith("/static/blog/") or path.startswith("/static/shared/"):
                    out["Cross-Origin-Resource-Policy"] = "same-origin"
            await send(message)

        await self.app(scope, receive, send_wrapper)


class RiskGuardMiddleware:
    """风控拦截：高精度识别扫描器 / 链接预览抓取，命中直接 403（两个开关都在后台）。"""

    SKIP_PREFIXES = ("/static", "/media", "/favicon", "/healthz", "/robots", "/api/admin")

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        headers = {}
        for k, v in scope.get("headers", []):
            try:
                headers[k.decode("latin-1").lower()] = v.decode("latin-1")
            except Exception:
                continue
        if (path.startswith(self.SKIP_PREFIXES)
                or path == "/admin" or path.startswith("/admin/")):
            await self.app(scope, receive, send)
            return
        # 管理域名上的后台操作面（面板页面 / 静态 / 媒体）不拦；公开数据接口
        # 照常受扫描器 / 预览抓取拦截，不能借管理域名绕过（与 Turnstile 策略一致）。
        if _host_scope(headers.get("host", "")) == "admin" and not _public_data_api(path):
            await self.app(scope, receive, send)
            return

        cfg = _risk_settings()
        reason = ""
        if cfg["scan"]:
            hit = security.detect_scanner(headers)
            if hit:
                reason = f"扫描器 UA：{hit}"
            else:
                # 扫描器可以给微信/QQ/钉钉等预览 UA 补上 Cookie、Accept-Language
                # 来绕过「一次性预览」判断。UA 家族 + 扫描路径仍能识别出来。
                spoofed = security.detect_inapp_scanner(headers, path)
                if spoofed:
                    reason = f"扫描器 UA：伪装{spoofed}访问敏感路径"
        if not reason and cfg["preview"]:
            hit = security.detect_preview(headers)
            if hit:
                if hit == "tencent":
                    reason = "微信/QQ 链接预览抓取"
                else:
                    label = security.PREVIEW_LABELS.get(hit, hit)
                    reason = f"链接预览抓取：{label}"
        if not reason:
            await self.app(scope, receive, send)
            return

        ip = _client_ip(scope, headers)
        if security.is_self_ip(ip):
            await self.app(scope, receive, send)
            return
        _log_blocked(ip, headers, path, reason)
        await _send_blocked(send)


class TurnstileMiddleware:
    """Turnstile 服务端把关：博客入口验证 + 公开接口高频挑战。

    - 开了「博客入口验证」时，没验证过的浏览器拿到的是整页
      「正在进行安全验证」（和 Cloudflare 那种拦截页一样），验证通过后自动跳回原地址；
      直接打公开数据接口（/api/posts、/api/tags、/api/stats、/api/site/meta 等）
      则返回 403 JSON，前端也能弹验证层。
    - 「接口高频挑战」只针对公开接口：同 IP 一分钟超过阈值且没验证 → 要求人机验证。
    - 后台页面和 /api/admin 不拦；但后台域名上的公开数据接口仍受入口验证，
      避免用 Host 头或管理域名绕过验证直接读文章 / 标签 / 统计。
    """

    # 文章、搜索、标签、统计、站点元信息都是访客数据；开了入口验证就一起挡住，
    # 否则没验证的脚本仍能直接读标签 / 统计 / 站点资料。
    GATED_PREFIXES = ("/api/posts", "/api/search", "/api/tags", "/api/stats", "/api/site/meta", "/api/friends", "/api/albums", "/api/album", "/api/comments")
    SKIP_HTML_PREFIXES = ("/static", "/api", "/media")
    SKIP_HTML_EXACT = ("/favicon.ico", "/robots.txt", "/healthz")
    # 相册缩略图是页面上的图片资源，不是公开数据接口。一个相册页有几十张图，
    # 若把每张 thumb 都算进「接口高频挑战」，未验证访客看半页就会裂图。
    THUMB_RE = re.compile(r"^/api/album/\d+/thumb$")

    def __init__(self, app):
        self.app = app

    @staticmethod
    def _under(path: str, prefixes) -> bool:
        """按路径段匹配，避免 /apiary 这种前缀碰巧相同的东西绕过验证。"""
        return any(path == p or path.startswith(p + "/") for p in prefixes)

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        method = scope.get("method", "GET")
        headers = {}
        for k, v in scope.get("headers", []):
            try:
                headers[k.decode("latin-1").lower()] = v.decode("latin-1")
            except Exception:
                continue
        is_api = self._under(path, self.GATED_PREFIXES)
        admin_host = _host_scope(headers.get("host", "")) == "admin"
        # 后台页面 / 后台接口，以及后台域名上的同源静态与媒体资源直接放行；
        # 独立管理域名的面板入口是该域名根路径（及其 SPA 子路由），不能只认 /admin。
        # 公开数据 API 仍不豁免，避免通过管理域名读取绕过访客入口验证。
        admin_page = path == "/admin" or path.startswith("/admin/")
        admin_api = self._under(path, ("/api/admin",))
        admin_frontend_page = admin_host and method in ("GET", "HEAD") and not (
            self._under(path, ("/api", "/static", "/media")) or path in self.SKIP_HTML_EXACT
        )
        admin_asset = admin_host and method in ("GET", "HEAD") and (
            self._under(path, ("/static", "/media")) or path in self.SKIP_HTML_EXACT
        )
        # 登录端点属于 admin API，但配置了登录 Turnstile 且密钥缺失时必须在
        # admin_api 通用放行前 fail-closed；原本放在下方的检查会被 admin_api 提前
        # return 永远跳过。只对这个端点额外读取配置，不给普通后台 API 增加开销。
        if path == "/api/admin/login":
            try:
                login_cfg = turnstile.config()
            except Exception:
                logging.getLogger("myblog").exception("读取登录 Turnstile 配置失败，暂按 fail-closed 处理")
                await _send_json(send, 503, {"detail": "后台登录人机验证配置暂时不可用，请稍后重试"})
                return
            if login_cfg["login"] and not login_cfg["configured"]:
                await _send_json(send, 503, {"detail": "后台登录人机验证已开启，但 Site Key / Secret Key 未配置，请先完成站点设置"})
                return

        if admin_page or admin_api or admin_frontend_page or admin_asset:
            await self.app(scope, receive, send)
            return

        # 页面请求不再看 Accept：curl / 脚本发 */* 或空 Accept 时也必须看到验证页，
        # 不能绕过入口验证直接拿到 SPA 首页。
        wants_html = (
            method == "GET"
            and path not in self.SKIP_HTML_EXACT
            and not self._under(path, self.SKIP_HTML_PREFIXES)
        )
        if not (is_api or wants_html):
            await self.app(scope, receive, send)
            return

        try:
            cfg = turnstile.config()
        except Exception:
            # 不能把「读不到配置」当成「没开启」：否则数据库抖动会短暂绕过入口验证。
            logging.getLogger("myblog").exception("读取 Turnstile 配置失败，暂按 fail-closed 处理")
            await _send_json(send, 503, {"detail": "人机验证配置暂时不可用，请稍后重试"})
            return
        if not cfg["enabled"] or turnstile.has_blog_pass_cookie(headers.get("cookie", "")):
            await self.app(scope, receive, send)
            return

        # 开启了入口/API 验证但缺少 Site/Secret Key：明确报配置错误，
        # 不能让访客在无感的情况下绕过验证。admin 登录保护的 fail-closed 由
        # verify_token 的「未配置 Secret」分支负责。
        if (cfg["blog_gate"] or cfg["api_guard"]) and not cfg["configured"]:
            detail = "人机验证已开启，但还没有配置 Site Key / Secret Key，请管理员先完成配置"
            if is_api:
                await _send_json(send, 503, {"detail": detail})
            else:
                body = f"<!DOCTYPE html><html lang=\"zh-CN\"><meta charset=\"utf-8\"><title>配置不完整</title><p>{detail}</p></html>".encode("utf-8")
                await send({"type": "http.response.start", "status": 503, "headers": [
                    (b"content-type", b"text/html; charset=utf-8"),
                    (b"content-length", str(len(body)).encode()),
                    (b"cache-control", b"no-store"),
                ]})
                await send({"type": "http.response.body", "body": body})
            return

        if cfg["blog_gate"]:
            if is_api:
                await _send_json(send, 403, turnstile.gate_body(cfg["site_key"]))
                return
            query = scope.get("query_string", b"").decode("latin-1")
            next_url = _safe_next_path(path, query)
            try:
                site_name = common.get_setting("site_title", "我的博客")
            except Exception:
                site_name = "我的博客"
            html = turnstile.render_gate(
                cfg["site_key"],
                site_name,
                next_url,
            )
            body = html.encode("utf-8")
            await send({
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    (b"content-type", b"text/html; charset=utf-8"),
                    (b"content-length", str(len(body)).encode()),
                    (b"cache-control", b"no-store"),
                    (b"x-robots-tag", b"noindex, nofollow"),
                ],
            })
            await send({"type": "http.response.body", "body": body})
            return

        if is_api and cfg["api_guard"] and not self.THUMB_RE.match(path):
            ip = _client_ip(scope, headers)
            if turnstile.api_rate_exceeded(ip, turnstile.DEFAULT_API_PER_MINUTE):
                await _send_json(send, 403, turnstile.gate_body(cfg["site_key"]))
                return
        await self.app(scope, receive, send)


def _safe_next_path(path: str, query: str = "") -> str:
    """验证通过后的回跳地址：只允许站内单斜杠路径，挡住 //evil.com 这类开放重定向。"""
    path = path or "/"
    if (not path.startswith("/") or path.startswith("//") or "\\" in path
            or any(ord(ch) < 32 for ch in path)):
        path = "/"
    if any(ord(ch) < 32 for ch in (query or "")):
        query = ""
    return path + (("?" + query) if query else "")


def _client_ip(scope, headers: dict) -> str:
    client = scope.get("client")
    peer = client[0] if isinstance(client, (list, tuple)) else (str(client) if client else "")
    return common.client_ip_from_parts(peer, headers)


def create_app() -> FastAPI:
    db.init_db()
    _seed_from_config()

    app = FastAPI(
        title="我的博客",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    # ---------- 统一的「人话」错误 ----------
    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, exc: StarletteHTTPException):
        detail = exc.detail
        if not isinstance(detail, str) or not detail.strip():
            detail = {
                400: "请求的内容不完整",
                401: "请先登录",
                403: "没有权限做这件事",
                404: "找不到这个内容",
                405: "这个操作不被支持",
                409: "内容有冲突，刷新后再试",
                413: "文件太大了",
                429: "操作太频繁，稍后再试",
                500: "服务器出了点问题，请稍后再试",
            }.get(exc.status_code, "请求没有成功，请稍后再试")
        return JSONResponse({"detail": detail}, status_code=exc.status_code,
                            headers=getattr(exc, "headers", None))

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, exc: RequestValidationError):
        fields: list[str] = []
        for err in exc.errors()[:3]:
            loc = [str(x) for x in (err.get("loc") or []) if x not in ("body", "query", "path")]
            if loc:
                fields.append(".".join(loc))
        hint = "填写的内容格式不对"
        if fields:
            hint += "：" + "、".join(fields) + " 需要检查一下"
        return JSONResponse({"detail": hint}, status_code=422)

    @app.exception_handler(OverflowError)
    async def _number_too_large(request: Request, exc: OverflowError):
        # 路径 / 查询参数里的整数（媒体 ID、文章 ID 等）没有上限，
        # 超过 SQLite INTEGER 范围时会在绑定参数阶段抛 OverflowError。
        # 这是客户端传了非法数字，返回 400，不要让中间件兜底成 500。
        return JSONResponse({"detail": "数字太大了，请换一个合理的值"}, status_code=400)

    @app.exception_handler(Exception)
    async def _unhandled_error(request: Request, exc: Exception):
        logging.getLogger("myblog").exception("未处理的异常：%s %s", request.method, request.url.path)
        return JSONResponse({"detail": "服务器出了点问题，请稍后再试；如果一直这样，看一眼服务日志"},
                            status_code=500)

    app.add_middleware(AdminSecurityMiddleware)
    app.add_middleware(BlogSecurityMiddleware)
    app.add_middleware(VisitGuardMiddleware)
    app.add_middleware(CacheControlMiddleware)
    app.add_middleware(TurnstileMiddleware)
    app.add_middleware(RiskGuardMiddleware)
    app.add_middleware(SiteGuardMiddleware)
    app.add_middleware(CorsMiddleware)
    # 必须放在中间件栈最外层：在 FastAPI 解析 File/UploadFile 之前限制请求流。
    app.add_middleware(request_limits.RequestBodyLimitMiddleware)

    app.include_router(public.router)
    app.include_router(community.router)
    app.include_router(comments.router)
    app.include_router(turnstile.router)
    app.include_router(admin_core.router, prefix="/api/admin")
    app.include_router(admin_posts.router, prefix="/api/admin")
    app.include_router(admin_sec.router, prefix="/api/admin")
    app.include_router(admin_storage.router, prefix="/api/admin")
    app.include_router(admin_passkeys.router, prefix="/api/admin")
    app.include_router(admin_site.router, prefix="/api/admin")
    app.include_router(admin_net.router, prefix="/api/admin")
    app.include_router(admin_cf.router, prefix="/api/admin")
    app.include_router(admin_health.router, prefix="/api/admin")

    @app.get("/robots.txt")
    async def robots():
        return HTMLResponse("User-agent: *\nAllow: /\n", media_type="text/plain")

    @app.get("/favicon.ico")
    async def favicon():
        # 后台可上传自定义站点图标；存成 /media/<id>（也兼容 /static/ 和 http(s)）
        custom = (common.get_setting("favicon_url", "") or "").strip()
        target = ""
        if re.fullmatch(r"/media/\d+", custom):
            media_id = common.safe_row_id(custom.rsplit("/", 1)[1])
            with db.connect() as conn:
                row = conn.execute(
                    "SELECT mime FROM media WHERE id = ?",
                    (media_id,),
                ).fetchone() if media_id else None
            # 旧设置里可能存着 SVG / TIFF：/media 会按附件下载，重定向过去
            # 只会让标签页图标变成裂图；这种情况退回内置图标。
            if row is not None and is_display_image_mime(row["mime"]):
                target = custom
        elif custom.startswith("/static/") or custom.startswith("http://") or custom.startswith("https://"):
            target = custom
        if target:
            from fastapi.responses import RedirectResponse
            return RedirectResponse(target, status_code=302, headers={"Cache-Control": "no-cache"})
        icon = APP_DIR / "shared" / "icon.svg"
        if icon.is_file():
            return FileResponse(icon, media_type="image/svg+xml")
        return JSONResponse({}, status_code=204)

    @app.get("/healthz")
    async def healthz():
        return {"ok": True, "version": APP_VERSION}

    @app.on_event("startup")
    async def _startup() -> None:
        # 持住任务引用：asyncio 只保存弱引用，循环任务被 GC 会在无日志的情况下
        # 悄悄停掉（尤其是 CPython 在内存压力下）。done 回调负责消费异常并移除。
        _spawn_background(_prune_loop())
        _spawn_background(_self_identity_loop())
        _spawn_background(_geo_loop())
        _spawn_background(_archive_loop())
        _spawn_background(_config_loop())
        _spawn_background(_visit_flush_loop())
        # 可选 Xray：上次开着的会接着跑（默认没装就不会做任何事）
        _spawn_background(asyncio.to_thread(xray.autostart))

    @app.on_event("shutdown")
    async def _shutdown() -> None:
        """退出时取消后台循环，避免测试 / 热重载时残留任务与连接。"""
        # 先把缓冲的访客日志落库，再取消后台任务。
        try:
            await asyncio.to_thread(_flush_visits)
        except Exception:
            pass
        tasks = list(_BACKGROUND_TASKS)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        _BACKGROUND_TASKS.clear()

    @app.get("/{full_path:path}")
    async def spa(full_path: str, request: Request):
        return serve_spa(full_path, request)

    return app


_BACKGROUND_TASKS: set[asyncio.Task] = set()


def _forget_task(task: asyncio.Task) -> None:
    _BACKGROUND_TASKS.discard(task)
    # 取一次 exception() 防止「Task exception was never retrieved」；被取消不算错误。
    try:
        task.exception()
    except (asyncio.CancelledError, Exception):
        pass


def _spawn_background(coro) -> asyncio.Task:
    task = asyncio.create_task(coro)
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_forget_task)
    return task


def _seed_from_config() -> None:
    """安装脚本可在 config.json 预置 Telegram 凭据，首次启动时落库。"""
    token = (CONFIG.get("telegram_bot_token") or "").strip()
    chat = (CONFIG.get("telegram_chat_id") or "").strip()
    if token and not common.get_setting("tg_bot_token"):
        common.set_setting("tg_bot_token", token)
    if chat and not common.get_setting("tg_chat_id"):
        common.set_setting("tg_chat_id", chat)
    if not common.get_setting("site_title"):
        common.set_setting("site_title", "我的博客")


async def _config_loop() -> None:
    """每 3 秒检查一次 config.json：root 助手应用成功后无重启生效，后台任务也能看到新域名。"""
    while True:
        try:
            refresh_config()
        except Exception:
            pass
        await asyncio.sleep(3)


async def _geo_loop() -> None:
    """每 2 分钟识别一批未出境查询过的 IP（结果缓存，同一 IP 只查一次）。"""
    await asyncio.sleep(5)
    while True:
        try:
            await asyncio.to_thread(geo.resolve_pending, 15)
        except Exception:
            pass
        await asyncio.sleep(120)


async def _archive_loop() -> None:
    """每 5 分钟看一次是否到点；真正同步成功与否都不会影响博客响应。"""
    await asyncio.sleep(45)
    while True:
        try:
            await archive_sync.sync_if_due()
        except Exception:
            pass
        await asyncio.sleep(300)


async def _self_identity_loop() -> None:
    """启动后确认「服务器自己是谁」：探测公网出口 IP 并清掉历史误记的本机 / 内网日志。

    本机网卡地址、回环、私网在 security 里始终算自己；公网 IP 每次启动都重新
    探测一次（换 VPS / 换出口 IP 后不会残留旧地址），探测失败就沿用上次记录，
    不影响博客。
    """
    await asyncio.sleep(3)
    try:
        if not DEV_MODE:
            await cloudflare.detect_public_ip()
    except Exception:
        pass
    try:
        await asyncio.to_thread(security.purge_self_visits)
    except Exception:
        pass


async def _prune_loop() -> None:
    while True:
        try:
            # 保留时长由后台设置，默认 48 小时；改小后下一次循环就会清掉旧明细
            db.prune_visit_log(hours=site_guard.log_retention_hours())
            with db.connect() as conn:
                conn.execute("DELETE FROM sessions WHERE expires_at < ?", (security.iso_now(),))
                conn.commit()
            # 清掉上传后没有成功写进留言的评论图片（超过 1 小时才动，避开正在提交的请求）。
            await media_store.cleanup_orphan_comment_media(hours=1)
        except Exception:
            logging.getLogger("myblog").exception("后台清理循环失败（会话 / 访客日志）")
        await asyncio.sleep(1800)


def serve_spa(full_path: str, request: Request):
    host = request.headers.get("host", "")
    scope = _host_scope(host)
    rel = full_path.lstrip("/")

    # /admin 是管理后台的应急入口：单域名部署直接提供后台页面；配置了独立管理
    # 域名时，博客域名上的 /admin 跳转到管理域名，避免后台页面在公网博客域名上
    # 形成第二个入口。只有本机 Host（SSH 隧道 / 127.0.0.1）保留应急直达，防止
    # 管理域名 DNS / 证书异常时完全进不去。
    if rel == "admin" or rel.startswith("admin/"):
        admin_host = (CONFIG.get("admin_host") or "").strip()
        if admin_host and scope != "admin" and not _is_loopback_host(host):
            try:
                admin_base = site_config.public_url(site_config.load(), "admin", host=admin_host)
            except Exception:
                admin_base = ""
            if admin_base:
                target = admin_base.rstrip("/") + "/" + rel
                if request.url.query:
                    target += "?" + request.url.query
                return RedirectResponse(target, status_code=307)
        scope = "admin"
        rel = rel[len("admin"):].lstrip("/")

    # 未匹配到的 /api/* 一律 404，不能把首页 HTML 当成接口返回（否则前端等 JSON 会莫名其妙失败）
    if rel == "api" or rel.startswith("api/"):
        from fastapi.responses import JSONResponse
        return JSONResponse({"detail": "接口不存在"}, status_code=404)

    # /static/* 静态资源（找不到一律 404，绝不回退 SPA）
    if rel == "static" or rel.startswith("static/"):
        candidate = _safe_join(APP_DIR, rel[len("static"):].lstrip("/"))
        if candidate is None:
            return HTMLResponse("Not Found", status_code=404)
        media_type, _ = mimetypes.guess_type(str(candidate))
        return FileResponse(candidate, media_type=media_type or "application/octet-stream")

    base = ADMIN_DIR if scope == "admin" else BLOG_DIR
    if base == ADMIN_DIR and rel in ("", "index.html"):
        return render_admin_index()
    candidate = _safe_join(base, rel)
    if candidate is not None:
        media_type, _ = mimetypes.guess_type(str(candidate))
        return FileResponse(candidate, media_type=media_type or "application/octet-stream")
    index = base / "index.html"
    if not index.is_file():
        return HTMLResponse("<h1>前端资源缺失</h1>", status_code=500)
    if base == BLOG_DIR:
        # 首页直接带出管理员资料 / 头像 / 头像框 / 备案号：首帧就是对的，
        # 不会再出现「先看到默认头像，过几秒才换成真的」那种闪烁。
        return render_blog_index()
    # 后台首帧也写入真实站点名：刷新时不会先闪回 HTML 里写死的「我的博客」。
    return render_admin_index()


_blog_tpl = {"mtime": 0.0, "text": ""}
_HOME_HTML_CACHE_TTL = 2.0
_home_html_cache = {"expires": 0.0, "template_mtime": 0.0, "settings_version": -1, "page": ""}
_home_html_cache_lock = threading.Lock()


def _blog_template() -> str:
    path = BLOG_DIR / "index.html"
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return ""
    if _blog_tpl["mtime"] != mtime or not _blog_tpl["text"]:
        _blog_tpl["text"] = path.read_text(encoding="utf-8")
        _blog_tpl["mtime"] = mtime
    return _blog_tpl["text"]


def _admin_template() -> str:
    path = ADMIN_DIR / "index.html"
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return ""
    if _admin_tpl["mtime"] != mtime or not _admin_tpl["text"]:
        _admin_tpl["text"] = path.read_text(encoding="utf-8")
        _admin_tpl["mtime"] = mtime
    return _admin_tpl["text"]


def render_admin_index() -> HTMLResponse:
    """把站点名渲染进后台首帧（标题 / 登录页 / 侧栏品牌），避免刷新时闪回默认名。"""
    tpl = _admin_template()
    if not tpl:
        return HTMLResponse("<h1>前端资源缺失</h1>", status_code=500)
    title = _html.escape(public.get_site_title())
    page = tpl.replace("我的博客", title)
    return HTMLResponse(page, headers={"Cache-Control": "no-cache"})


_admin_tpl = {"mtime": 0.0, "text": ""}


def render_blog_index() -> HTMLResponse:
    """把管理员资料 / 备案信息直接渲染进首页（无闪烁），其余保持原静态页。"""
    tpl = _blog_template()
    if not tpl:
        return HTMLResponse("<h1>前端资源缺失</h1>", status_code=500)
    template_mtime = _blog_tpl["mtime"]
    settings_version = common.settings_cache_version()
    now_mono = time.monotonic()
    with _home_html_cache_lock:
        cached_page = _home_html_cache["page"]
        if (cached_page and now_mono < _home_html_cache["expires"]
                and template_mtime == _home_html_cache["template_mtime"]
                and settings_version == _home_html_cache["settings_version"]):
            return HTMLResponse(cached_page, headers={"Cache-Control": "no-cache"})
    home = public.get_home_boot_data()
    profile = home["author"]
    icp = home["icp"]
    title = home["site_title"]
    name_plain = (profile.get("name") or public.DEFAULT_AUTHOR_NAME).strip() or public.DEFAULT_AUTHOR_NAME
    name = _html.escape(name_plain)
    bio = _html.escape(profile.get("bio") or "")
    avatar = _html.escape(profile.get("avatar") or public.DEFAULT_AUTHOR_AVATAR)
    gender_label = _html.escape((profile.get("gender_label") or "").strip())
    announcement = home["announcement"]
    announcement_text = _html.escape(announcement["text"]) if announcement["enabled"] else ""
    frame = profile.get("frame") or {}
    frame_id = _html.escape(str(frame.get("id") or "none"))
    frame_css = frame.get("css") or ""
    page = tpl
    page = page.replace("<title>我的博客</title>", f"<title>{_html.escape(title)}</title>", 1)
    page = page.replace("data-site-name>我的博客<", f"data-site-name>{_html.escape(title)}<")
    page = re.sub(r'(id="authorName">)[^<]*(<)', lambda m, b=name: m.group(1) + b + m.group(2), page, count=1)
    page = re.sub(r'(id="aboutName">)[^<]*(<)', lambda m, b=name: m.group(1) + b + m.group(2), page, count=1)
    # 性别与公告也直接渲染进首屏：JS 只负责后续刷新，不会先藏后显示
    gender_attr = " hidden" if not gender_label else ""
    page = page.replace(
        '<span class="profile-gender" id="authorGender" hidden></span>',
        f'<span class="profile-gender" id="authorGender"{gender_attr}>{gender_label}</span>',
    )
    page = page.replace(
        '<span class="profile-gender about-gender" id="aboutGender" hidden></span>',
        f'<span class="profile-gender about-gender" id="aboutGender"{gender_attr}>{gender_label}</span>',
    )
    if announcement["enabled"]:
        announcement_html = (
            '<div class="announcement glass" id="announcement" role="status" aria-label="站点公告">'
            '<span class="announcement-icon" data-icon="megaphone"></span>'
            '<div class="announcement-body"><b class="announcement-label">公告</b>'
            f'<p class="announcement-text" id="announcementText">{announcement_text}</p></div>'
            '<button type="button" class="icon-btn small announcement-close" id="announcementClose" aria-label="关闭公告">'
            '<span data-icon="close" data-icon-class="sm"></span></button></div>'
        )
        page = page.replace(
            '      <div class="search-wrap">',
            '      ' + announcement_html + '\n\n      <div class="search-wrap">',
            1,
        )
    # 简介不再写死文案比较（改一次模板就失效），按 id 直接替换标签里的内容
    for el_id in ("authorBio", "aboutBio"):
        page = re.sub(rf'(id="{el_id}">)[^<]*(<)', lambda m, b=bio: m.group(1) + b + m.group(2), page, count=1)
    page = page.replace('src="/static/shared/avatar-placeholder.jpg"', f'src="{avatar}"')
    page = page.replace('data-avatar-frame="none"', f'data-avatar-frame="{frame_id}"')
    extra = ""
    if frame_id == "custom" and frame_css:
        extra += f'<style id="avatar-frame-custom-style">{frame_css}</style>'
    boot = {
        "site_title": title,
        "author": profile,
        "icp": icp,
        "announcement": announcement,
        # 友链首帧带上；相册只带计数，侧栏「最近照片」已移除，不再生成预览。
        "friends": home["friends"],
        "albums": home["albums"],
        "album": home["album"],
        # 广告也首帧带上：不用等 /api/site/meta 回来才出现，减少“过一会才显示”
        "ads": home["ads"],
    }
    # Inline script data must never contain a literal '<': HTML parses script end
    # tags case-insensitively, so escaping only lowercase '</' is bypassable with
    # values such as '</ScRiPt><script>…'. JavaScript decodes these JSON escapes.
    boot_json = json.dumps(boot, ensure_ascii=False).replace("<", "\\u003c")
    extra += f'<script>window.__SITE_BOOT__ = {boot_json};</script>'
    page = page.replace("</head>", extra + "\n</head>", 1)
    # 自定义站点图标：按地址生成版本号破缓存；最终仍由 /favicon.ico 决定实际图标
    favicon_url = (home.get("favicon_url") or "").strip()
    if favicon_url.startswith(("/media/", "/static/", "http://", "https://")):
        # 仍走 /favicon.ico，媒体被删时后端会退回默认图标；版本号只用来破缓存
        ver = hashlib.sha1(favicon_url.encode("utf-8"), usedforsecurity=False).hexdigest()[:10]
        page = page.replace(
            '<link rel="icon" href="/favicon.ico">',
            f'<link rel="icon" href="/favicon.ico?v={ver}">',
            1,
        )
    if icp.get("enabled"):
        link = (f'<a class="footer-icp-link" id="siteIcp" href="{public.ICP_LINK}" '
                f'target="_blank" rel="noopener noreferrer nofollow">{_html.escape(icp["number"])}</a>')
        # 不能依赖页脚里的站点名还是默认值：上面的 data-site-name 已经统一替换成
        # 当前站点标题了，按固定「我的博客」匹配会在自定义标题时静默失效，导致
        # 首屏没有备案号（只能等 JS 拉 meta 再补）。这里直接匹配页脚结构。
        page = re.sub(
            r'(<span>© <span id="footYear">\d{4}</span> <b data-site-name>[^<]*</b>)(</span>)',
            lambda m: m.group(1) + f'<span class="footer-icp"> · {link}</span>' + m.group(2),
            page,
            count=1,
        )
    # 页面首帧注入数据带短 TTL：保留后台修改后的快速可见性，同时避免热点首页反复读库和渲染。
    with _home_html_cache_lock:
        _home_html_cache["page"] = page
        _home_html_cache["expires"] = time.monotonic() + _HOME_HTML_CACHE_TTL
        _home_html_cache["template_mtime"] = template_mtime
        _home_html_cache["settings_version"] = settings_version
    return HTMLResponse(page, headers={"Cache-Control": "no-cache"})


def _safe_join(base: Path, rel: str) -> Optional[Path]:
    """把 rel 安全解析到 base 之内；越界或非文件返回 None。"""
    rel = rel.strip("/")
    if not rel:
        return None
    try:
        root = base.resolve()
        candidate = (root / rel).resolve()
        if candidate == root or root in candidate.parents:
            if candidate.is_file():
                return candidate
    except (OSError, ValueError):
        # 路径里有 NUL / 非法字符时 Path.resolve 会抛 ValueError；按「找不到」处理，
        # 不要冒成 500。
        pass
    return None


app = create_app()
