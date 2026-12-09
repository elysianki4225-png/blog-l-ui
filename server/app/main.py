"""我的博客 —— FastAPI 主程序
博客前台（blog host）+ 管理后台（admin host）同一进程同一端口，由 Caddy 按域名分发。
"""
from typing import Optional
import asyncio
import json
import mimetypes
import time
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

from . import admin_cf, admin_core, admin_net, admin_passkeys, admin_posts, admin_sec, admin_site, admin_storage, common, db, geo, public, security, turnstile, xray
from .config import CONFIG, CONFIG_FILE, DATA_DIR, DEV_MODE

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
    if host.startswith("admin") and not blog_host:
        return "admin"
    return "blog"


BLOCKED_PAGE = """<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>访问被拒绝</title>
<style>body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
background:#141218;color:#e6e0e9;font-family:system-ui,-apple-system,"PingFang SC","Microsoft YaHei",sans-serif}
.card{max-width:420px;padding:40px 32px;border-radius:28px;background:#1d1b20;text-align:center}
h1{font-size:22px;margin:0 0 12px}p{margin:0;color:#cac4d0;line-height:1.7;font-size:14px}</style>
</head><body><div class="card"><h1>访问被拒绝</h1><p>该地址已被加入本站的访问限制列表。如果您认为这是误封，请联系站长。</p></div></body></html>"""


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
        if path.startswith("/api") or path.startswith("/media"):
            value = b"no-store"
        elif path.startswith("/static") or path.startswith("/favicon"):
            value = b"no-cache"
        else:
            await self.app(scope, receive, send)
            return

        async def send_wrapper(message):
            if message.get("type") == "http.response.start":
                headers = [(k, v) for k, v in message.get("headers", []) if k.lower() != b"cache-control"]
                headers.append((b"cache-control", value))
                message = dict(message, headers=headers)
            await send(message)

        await self.app(scope, receive, send_wrapper)


class VisitGuardMiddleware:
    """纯 ASGI 中间件：IP 封禁拦截 + 访客日志（仅博客域名），含恶意评分与 48h 留存。
    不依赖 BaseHTTPMiddleware，内存占用低、无响应体缓冲。"""

    EXCLUDED = ("/api", "/media", "/static", "/favicon", "/robots", "/healthz")
    ADMIN_API = "/api/admin"  # 管理 API 不拦封禁，避免管理员误封自己后无法解封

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

        # 1) IP 封禁（博客侧生效；admin 域名与 /api/admin 保持可达用于自救解封）
        if scope_kind != "admin" and not path.startswith(self.ADMIN_API) and security.ip_is_blocked(ip, db.connect):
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

        # 2) 访客记录（仅博客域名，排除静态/API/媒体资源）
        if scope_kind != "blog" or path.startswith(self.EXCLUDED) or method not in ("GET", "HEAD"):
            return
        ua = headers.get("user-agent", "")[:200]
        status_code = status_holder["status"]
        score, reasons = security.score_request(path, status_code, ua)
        malicious = 1 if score >= 4 else 0
        now = security.iso_now()
        day = security.today_str()
        ip_mask = security.mask_ip(ip)
        tag = security.ip_tag(ip)
        is_page_view = (path == "/" or path.startswith("/post/")) and status_code == 200
        try:
            with db.connect() as conn:
                conn.execute(
                    "INSERT INTO visit_log(ts, day, ip_raw, ip_mask, ip_tag, ua, path, score, malicious, reasons) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (now, day, ip, ip_mask, tag, ua, path[:200], score, malicious, "; ".join(reasons)[:200]),
                )
                if is_page_view:
                    db.bump_daily_counter(conn, day, 1)
                try:
                    geo.bump_for_logged_visit(conn, day, ip, bool(malicious))
                except Exception:
                    pass
                conn.commit()
            # 3) 高危且开关开启 → 自动封禁
            if malicious and score >= 6 and common.get_setting("auto_block", "0") == "1":
                cidr = f"{ip}/{'32' if '.' in ip else '128'}"
                with db.connect() as conn:
                    conn.execute(
                        "INSERT OR IGNORE INTO ip_blocks(cidr, reason, created_at, created_by) "
                        "VALUES (?, ?, ?, 'auto')",
                        (cidr, f"自动封禁（评分 {score}：{'; '.join(reasons)}）"[:200], now),
                    )
                    conn.commit()
                security.invalidate_blocklist()
        except Exception:
            pass  # 日志失败绝不影响博客可用性


async def _send_json(send, status: int, payload: dict) -> None:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    await send({
        "type": "http.response.start",
        "status": status,
        "headers": [
            (b"content-type", b"application/json; charset=utf-8"),
            (b"content-length", str(len(body)).encode()),
            (b"cache-control", b"no-store"),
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


def _log_blocked(ip: str, headers: dict, path: str, reason: str) -> None:
    """被封的请求也写一条访客日志，方便在后台看见「为什么拦」。失败不影响响应。"""
    try:
        now = security.iso_now()
        with db.connect() as conn:
            conn.execute(
                "INSERT INTO visit_log(ts, day, ip_raw, ip_mask, ip_tag, ua, path, score, malicious, reasons) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (now, security.today_str(), ip, security.mask_ip(ip), security.ip_tag(ip),
                 (headers.get("user-agent", "") or "")[:200], path[:200], 8, 1, reason[:200]),
            )
            conn.commit()
    except Exception:
        pass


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
        if path.startswith(self.SKIP_PREFIXES) or _host_scope(headers.get("host", "")) == "admin":
            await self.app(scope, receive, send)
            return

        cfg = _risk_settings()
        reason = ""
        if cfg["scan"]:
            hit = security.detect_scanner(headers)
            if hit:
                reason = f"扫描器 UA：{hit}"
        if not reason and cfg["preview"]:
            hit = security.detect_preview(headers)
            if hit:
                reason = "微信/QQ 链接预览抓取" if hit == "tencent" else f"链接预览抓取：{hit}"
        if not reason:
            await self.app(scope, receive, send)
            return

        _log_blocked(_client_ip(scope, headers), headers, path, reason)
        await _send_blocked(send)


class TurnstileMiddleware:
    """Turnstile 服务端把关：博客入口验证 + 公开接口高频挑战。

    - 开了「博客入口验证」时，没验证过的浏览器拿到的是整页
      「正在进行安全验证」（和 Cloudflare 那种拦截页一样），验证通过后自动跳回原地址；
      直接打接口（/api/posts、/api/search）则返回 403 JSON，前端也能弹验证层。
    - 「接口高频挑战」只针对公开接口：同 IP 一分钟超过阈值且没验证 → 要求人机验证。
    - 后台域名、/api/admin 完全不拦，避免把管理员锁在外面。
    """

    GATED_PREFIXES = ("/api/posts", "/api/search")
    SKIP_HTML_PREFIXES = ("/static", "/api", "/media", "/favicon", "/robots", "/healthz")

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
        if _host_scope(headers.get("host", "")) == "admin" or path.startswith("/api/admin"):
            await self.app(scope, receive, send)
            return

        is_api = path.startswith(self.GATED_PREFIXES)
        wants_html = (
            method == "GET"
            and not path.startswith(self.SKIP_HTML_PREFIXES)
            and "text/html" in headers.get("accept", "")
        )
        if not (is_api or wants_html):
            await self.app(scope, receive, send)
            return

        cfg = turnstile.config()
        if not cfg["enabled"] or turnstile.has_blog_pass_cookie(headers.get("cookie", "")):
            await self.app(scope, receive, send)
            return

        if cfg["blog_gate"]:
            if is_api:
                await _send_json(send, 403, turnstile.gate_body(cfg["site_key"]))
                return
            query = scope.get("query_string", b"").decode("latin-1")
            next_url = path + (("?" + query) if query else "")
            html = turnstile.render_gate(
                cfg["site_key"],
                common.get_setting("site_title", "我的博客"),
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

        if is_api and cfg["api_guard"]:
            ip = _client_ip(scope, headers)
            if turnstile.api_rate_exceeded(ip, turnstile.DEFAULT_API_PER_MINUTE):
                await _send_json(send, 403, turnstile.gate_body(cfg["site_key"]))
                return
        await self.app(scope, receive, send)


def _client_ip(scope, headers: dict) -> str:
    peer = ""
    client = scope.get("client")
    if client:
        peer = client[0] if isinstance(client, (list, tuple)) else str(client)
    if peer in ("127.0.0.1", "::1"):
        xff = headers.get("x-forwarded-for", "")
        if xff:
            candidate = xff.split(",")[-1].strip()
            if candidate:
                return candidate
    return peer or "0.0.0.0"


def create_app() -> FastAPI:
    db.init_db()
    _seed_from_config()

    app = FastAPI(
        title="我的博客",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.add_middleware(VisitGuardMiddleware)
    app.add_middleware(CacheControlMiddleware)
    app.add_middleware(TurnstileMiddleware)
    app.add_middleware(RiskGuardMiddleware)

    app.include_router(public.router)
    app.include_router(turnstile.router)
    app.include_router(admin_core.router, prefix="/api/admin")
    app.include_router(admin_posts.router, prefix="/api/admin")
    app.include_router(admin_sec.router, prefix="/api/admin")
    app.include_router(admin_storage.router, prefix="/api/admin")
    app.include_router(admin_passkeys.router, prefix="/api/admin")
    app.include_router(admin_site.router, prefix="/api/admin")
    app.include_router(admin_net.router, prefix="/api/admin")
    app.include_router(admin_cf.router, prefix="/api/admin")

    @app.get("/robots.txt")
    async def robots():
        return HTMLResponse("User-agent: *\nAllow: /\n", media_type="text/plain")

    @app.get("/favicon.ico")
    async def favicon():
        icon = APP_DIR / "shared" / "icon.svg"
        if icon.is_file():
            return FileResponse(icon, media_type="image/svg+xml")
        return JSONResponse({}, status_code=204)

    @app.get("/healthz")
    async def healthz():
        return {"ok": True, "version": APP_VERSION}

    @app.on_event("startup")
    async def _startup() -> None:
        asyncio.create_task(_prune_loop())
        asyncio.create_task(_geo_loop())
        asyncio.create_task(_config_loop())
        # 可选 Xray：上次开着的会接着跑（默认没装就不会做任何事）
        asyncio.create_task(asyncio.to_thread(xray.autostart))

    @app.get("/{full_path:path}")
    async def spa(full_path: str, request: Request):
        return serve_spa(full_path, request)

    return app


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
    """每 10 秒重读 config.json：站点域名由 root 助手应用成功后即可无重启生效。"""
    while True:
        try:
            if CONFIG_FILE.is_file():
                data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
                for key in ("blog_host", "admin_host"):
                    if key in data:
                        CONFIG[key] = (data.get(key) or "").strip()
                if "https" in data:
                    CONFIG["https"] = bool(data["https"])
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


async def _prune_loop() -> None:
    while True:
        try:
            db.prune_visit_log(days=2)
            with db.connect() as conn:
                conn.execute("DELETE FROM sessions WHERE expires_at < ?", (security.iso_now(),))
                conn.commit()
        except Exception:
            pass
        await asyncio.sleep(1800)


def serve_spa(full_path: str, request: Request):
    host = request.headers.get("host", "")
    scope = _host_scope(host)
    rel = full_path.lstrip("/")

    admin_host = (CONFIG.get("admin_host") or "").strip()
    # /admin 路径：仅在未配置独立管理域名（或开发模式）时作为管理端入口；
    # 生产环境配置了 admin_host 后，博客域名上的 /admin/* 永久重定向到管理域名（严格分域）
    if scope != "admin" and admin_host and not DEV_MODE and (rel == "admin" or rel.startswith("admin/")):
        from fastapi.responses import RedirectResponse
        scheme = "https" if CONFIG.get("https", True) else "http"
        return RedirectResponse(url=f"{scheme}://{admin_host}/", status_code=301)
    if scope != "admin" and (not admin_host or DEV_MODE) and (rel == "admin" or rel.startswith("admin/")):
        scope = "admin"
        rel = rel[len("admin"):].lstrip("/")

    # /static/* 静态资源（找不到一律 404，绝不回退 SPA）
    if rel == "static" or rel.startswith("static/"):
        candidate = _safe_join(APP_DIR, rel[len("static"):].lstrip("/"))
        if candidate is None:
            return HTMLResponse("Not Found", status_code=404)
        media_type, _ = mimetypes.guess_type(str(candidate))
        return FileResponse(candidate, media_type=media_type or "application/octet-stream")

    base = ADMIN_DIR if scope == "admin" else BLOG_DIR
    candidate = _safe_join(base, rel)
    if candidate is not None:
        media_type, _ = mimetypes.guess_type(str(candidate))
        return FileResponse(candidate, media_type=media_type or "application/octet-stream")
    index = base / "index.html"
    if not index.is_file():
        return HTMLResponse("<h1>前端资源缺失</h1>", status_code=500)
    return FileResponse(index, media_type="text/html", headers={"Cache-Control": "no-cache"})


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
    except OSError:
        pass
    return None


app = create_app()
