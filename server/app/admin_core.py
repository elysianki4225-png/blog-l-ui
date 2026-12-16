"""管理后台 API（一）：状态/首次设置/登录/仪表盘/站点与 Telegram 设置/备份到 Telegram"""
from typing import Optional
import asyncio
import hmac
import json
import logging
import os
import re
import secrets
from datetime import timedelta

from fastapi import APIRouter, File, HTTPException, Request, Response, UploadFile
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from . import ads, archive_sync, common, community, cors, db, parts as parts_mod, public, security, site_guard, thumbs, turnstile
from .image_types import DISPLAY_IMAGE_MIMES_SQL, display_image_url_ok
from .config import CONFIG, DEV_MODE, PROXY_CACHE_DIR, safe_local_media_path
from .shared_limits import SharedWindow
from .telegram import TelegramClient, TelegramError

router = APIRouter()
APP_VERSION = "1.0.0"


def _safe_int(value, default: int = 0) -> int:
    """把数据库/备份里的数字设置收敛成 int：脏数据不能让整个设置页 500。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default

# ---------- 登录限流（SQLite 固定窗口，跨进程共享） ----------
# 不再放进程内：多 worker 时每个进程各算一份，登录阈值会被成倍放大。
# 固定窗口在边界处可能瞬时放宽到 2 倍，作为防撞库闸门可以接受。
_login_attempts = SharedWindow()
LOGIN_ATTEMPT_WINDOW = 300.0
LOGIN_ATTEMPT_LIMIT = 12
# Eight-digit bootstrap codes are convenient to type but need a strict online
# guessing limit. Track setup attempts separately so login failures don't consume it.
_setup_attempts = SharedWindow()
SETUP_ATTEMPT_WINDOW = 300.0
SETUP_ATTEMPT_LIMIT = 12

# 整站备份的导入上限。导出没有 20MB 限制，旧实现却硬编码 20MB：
# 一个 22MB 的合法备份（约 11 篇 2MB 正文）下载后会被自己的导入接口拒绝。
# 默认放到 64MB，仍保留内存保护；更大的站点可以用环境变量调高。
MAX_BACKUP_IMPORT_MB = max(1, min(512, _safe_int(os.environ.get("MYBLOG_MAX_BACKUP_MB", "64"), 64)))
MAX_BACKUP_IMPORT_BYTES = MAX_BACKUP_IMPORT_MB * 1024 * 1024
# Bound json.loads amplification from backups containing huge numbers of tiny values or
# pathological nesting. Large deployments can tune this alongside the byte limit.
MAX_BACKUP_JSON_TOKENS = max(10_000, min(5_000_000,
    _safe_int(os.environ.get("MYBLOG_MAX_BACKUP_JSON_TOKENS", "1000000"), 1_000_000)))
MAX_BACKUP_JSON_DEPTH = max(16, min(256,
    _safe_int(os.environ.get("MYBLOG_MAX_BACKUP_JSON_DEPTH", "128"), 128)))


def _rate_limited(ip: str) -> bool:
    # 只读取，不记录：真正失败时由 _record_fail 记一次，避免一次请求算两次。
    return _login_attempts.count(ip, window=LOGIN_ATTEMPT_WINDOW) >= LOGIN_ATTEMPT_LIMIT


def _record_fail(ip: str) -> None:
    _login_attempts.hit(ip, window=LOGIN_ATTEMPT_WINDOW)


def _clear_attempts(ip: str) -> None:
    _login_attempts.clear(ip)


def _fail_count(ip: str) -> int:
    return _login_attempts.count(ip, window=LOGIN_ATTEMPT_WINDOW)


# ---------- 登录审计 + 账号级锁定 ----------
LOGIN_FAIL_WINDOW_MIN = 15
LOGIN_FAIL_LIMIT = 6  # 同一 IP + 账号 15 分钟内失败 6 次 → 锁 15 分钟


def _normalize_login_name(username: str) -> str:
    """审计 / 锁定用的用户名归一化。

    数据库里的 username 是 ``COLLATE NOCASE``，登录查询不区分大小写；如果
    失败记录按原始大小写比较，攻击者只要把 Admin / ADMIN 轮着试，就能绕过
    「同一账号 15 分钟失败 6 次锁定」。
    """
    return (username or "").strip().casefold()[:64]


def _audit_login(username: str, ip: str, ua: str, ok: bool, reason: str = "") -> None:
    """记录每次后台登录尝试（成功 / 失败 / 被锁），安全页可查最近记录。"""
    try:
        with db.connect() as conn:
            conn.execute(
                "INSERT INTO admin_login_log(ts, username, ip, ok, reason, ua) VALUES (?, ?, ?, ?, ?, ?)",
                (security.iso_now(), _normalize_login_name(username), (ip or "")[:64], 1 if ok else 0,
                 (reason or "")[:120], (ua or "")[:200]),
            )
            # 只留最近 500 条，避免无限增长
            conn.execute(
                "DELETE FROM admin_login_log WHERE id <= (SELECT MAX(id) - 500 FROM admin_login_log)"
            )
            conn.commit()
    except Exception:
        # Do not fail the login response because of an audit-table outage, but never
        # silently lose the security event.
        logging.getLogger("myblog").warning("记录后台登录审计失败", exc_info=True)


def _recent_failures(username: str, ip: str) -> int:
    """统计同一「IP + 账号」最近的失败次数。

    只统计「上一次成功登录之后」的失败：否则用户前面输错几次、随后成功登录，
    15 分钟内再手滑一次就会被锁定，明明密码是对的却进不去。
    """
    name = _normalize_login_name(username)
    ip = (ip or "")[:64]
    with db.connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS c FROM admin_login_log f "
            "WHERE f.ok = 0 AND f.username = ? COLLATE NOCASE AND f.ip = ? "
            "AND f.reason NOT IN ('账号锁定中', 'IP 尝试过于频繁') "
            "AND replace(f.ts, 'T', ' ') >= datetime('now', ?) "
            "AND f.id > COALESCE(("
            "  SELECT MAX(s.id) FROM admin_login_log s "
            "  WHERE s.ok = 1 AND s.username = ? COLLATE NOCASE AND s.ip = ?"
            "), 0)",
            (name, ip, f"-{LOGIN_FAIL_WINDOW_MIN} minutes", name, ip),
        ).fetchone()
    return int(row["c"] if row else 0)


class SetupPayload(BaseModel):
    username: str = Field(min_length=2, max_length=32)
    password: str = Field(min_length=common.MIN_PASSWORD_LEN, max_length=256)
    setup_token: str = Field(default="", max_length=128)


class LoginPayload(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)
    remember: bool = False  # “保持登录”：30 天免登录（cookie + 服务端会话同步 30 天）
    turnstile_token: Optional[str] = Field(default=None, max_length=2048)


_username_re = re.compile(r"^[A-Za-z0-9_.\-一-龥]{2,32}$")


@router.get("/status")
async def status():
    return {
        "setup_done": common.setup_done(),
        # Never disclose the secret itself; production installs must present the
        # one-time code printed by install.sh before creating the first admin.
        "setup_token_required": bool(CONFIG.get("setup_token")) or not DEV_MODE,
        "version": APP_VERSION,
        "fts_mode": db.fts_mode(),
        "blog_host": CONFIG.get("blog_host", ""),
        "admin_host": CONFIG.get("admin_host", ""),
        # 后台首帧就能拿到站点名：刷新后不会先显示「我的博客」再等 /settings 才变回来。
        "site_title": common.get_setting("site_title", "我的博客") or "我的博客",
    }


@router.post("/setup")
async def setup(payload: SetupPayload, request: Request, response: Response):
    if common.setup_done():
        raise HTTPException(status_code=409, detail="系统已完成初始化")
    ip = common.client_ip(request)
    if _setup_attempts.hit(f"setup:{ip}", window=SETUP_ATTEMPT_WINDOW) > SETUP_ATTEMPT_LIMIT:
        raise HTTPException(status_code=429, detail="首次设置尝试过于频繁，请 5 分钟后再试")
    setup_token = str(CONFIG.get("setup_token") or "")
    if setup_token:
        if not hmac.compare_digest(payload.setup_token.encode("utf-8"), setup_token.encode("utf-8")):
            raise HTTPException(status_code=403, detail="首次初始化授权码不正确")
    elif not DEV_MODE:
        # Fail closed if a production deployment did not receive its bootstrap token.
        raise HTTPException(status_code=503, detail="缺少首次初始化授权码，请重新运行 install.sh 或联系服务器管理员")
    username = payload.username.strip()
    if not _username_re.match(username):
        raise HTTPException(status_code=400, detail="用户名需为 2-32 位字母、数字、-_. 或中文")
    # PBKDF2（21 万轮）是纯 CPU 操作：放线程池跑，别在事件循环上卡整个进程；
    # 也算在写事务之外——拿着 BEGIN IMMEDIATE 的写锁去等哈希会让其它写入全部排队。
    pw_hash = await asyncio.to_thread(security.hash_password, payload.password)
    with db.connect() as conn:
        # 必须在同一个写事务里「重查 + 插入 + 写 setup_done」，否则两个并发
        # setup 会同时看到空表并各插入一个管理员（SQLite 只串行写，不串行
        # 读后写）。BEGIN IMMEDIATE 立刻拿写锁，后续 SELECT 也在同一事务里。
        conn.execute("BEGIN IMMEDIATE")
        done = conn.execute(
            "SELECT 1 FROM settings WHERE key = 'setup_done' AND value = '1'"
        ).fetchone()
        existing = conn.execute("SELECT id FROM admin_users LIMIT 1").fetchone()
        if done is not None or existing is not None:
            conn.rollback()
            raise HTTPException(status_code=409, detail="已存在管理员账号")
        cur = conn.execute(
            "INSERT INTO admin_users(username, password_hash, role, disabled, created_at) VALUES (?, ?, 'admin', 0, ?)",
            (username, pw_hash, security.iso_now()),
        )
        token, _ = common.make_session(conn, cur.lastrowid, common.ua_of(request), ip=common.client_ip(request))
        conn.execute(
            "INSERT INTO settings(key, value, updated_at) VALUES ('setup_done', '1', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (security.iso_now(),),
        )
        conn.commit()
    _set_session_cookie(response, token, request)
    return {"ok": True, **common.user_payload({"username": username, "role": "admin"})}


@router.post("/login")
async def login(payload: LoginPayload, request: Request, response: Response):
    ip = common.client_ip(request)
    ua = common.ua_of(request)
    username = (payload.username or "").strip()
    # 同一 IP + 账号连续失败太多：先锁一段时间（防止慢速撞库，也不给别人锁死管理员）
    if username and _recent_failures(username, ip) >= LOGIN_FAIL_LIMIT:
        _audit_login(username, ip, ua, False, "账号锁定中")
        raise HTTPException(
            status_code=429,
            detail=f"这个账号连续登录失败太多次，请 {LOGIN_FAIL_WINDOW_MIN} 分钟后再试（或换个网络）",
        )
    if _rate_limited(ip):
        _audit_login(username, ip, ua, False, "IP 尝试过于频繁")
        raise HTTPException(status_code=429, detail="尝试过于频繁，请 5 分钟后再试")

    # 登录失败累计到阈值 → 必须过 Cloudflare Turnstile（可在后台关闭）
    ts = turnstile.config()
    if ts["enabled"] and ts["login"] and _fail_count(ip) >= ts["login_threshold"]:
        ok_ts, ts_err = await turnstile.verify_token(payload.turnstile_token or "", ip)
        if not ok_ts:
            return JSONResponse(
                status_code=428,
                content={
                    "detail": ts_err or "登录尝试较多，请先完成人机验证",
                    "turnstile_required": True,
                    "site_key": ts["site_key"],
                },
            )

    with db.connect() as conn:
        row = conn.execute(
            "SELECT id, username, password_hash, role, disabled FROM admin_users WHERE username = ?",
            (username,),
        ).fetchone()
        # 用户名不存在时也跑一次同等成本的 PBKDF2，避免用响应时间判断
        # 哪个管理员账号存在（原先 `row is None or ...` 会直接短路）。
        # 同样放线程池：撞库脚本批量打登录接口时不能把事件循环卡死。
        stored_hash = row["password_hash"] if row is not None else security.dummy_password_hash()
        password_ok = await asyncio.to_thread(security.verify_password, payload.password, stored_hash)
        if row is None or not password_ok:
            _record_fail(ip)
            _audit_login(username, ip, ua, False, "用户名或密码错误")
            raise HTTPException(status_code=401, detail="用户名或密码错误")
        if row["disabled"]:
            _audit_login(username, ip, ua, False, "账号已被禁用")
            raise HTTPException(status_code=403, detail="该账号已被禁用")
        session_days = 30 if payload.remember else 7
        token, _ = common.make_session(conn, row["id"], ua, days=session_days, ip=ip)
        conn.commit()
    _clear_attempts(ip)
    _audit_login(username, ip, ua, True, "")
    _set_session_cookie(response, token, request, remember=payload.remember)
    return {"ok": True, **common.user_payload({"username": row["username"], "role": row["role"]})}


def _cookie_secure(request: Request) -> bool:
    """按浏览器实际看到的连接决定 Secure 属性。

    修复历史 bug：配置里 https=True 但站点实际通过 HTTP 访问（例如 nip.io 证书签发失败、
    或反代层异常）时，浏览器会拒收 Secure cookie → 登录后每个 API 都 401 →
    被弹回登录页，表现为“退出一次后怎么也登不进去”。
    优先信任 Origin/Referer（浏览器永远能如实报告地址栏协议），其次 forwarded 头，
    最后回退到 request.url.scheme / 配置。"""
    origin = (request.headers.get("origin") or request.headers.get("referer") or "").lower()
    if origin.startswith("http"):
        return origin.startswith("https://")
    proto = (request.headers.get("x-forwarded-proto") or "").lower()
    if proto:
        return proto == "https"
    if request.url.scheme:
        return request.url.scheme == "https"
    return common.session_cookie_secure()


def _set_session_cookie(response: Response, token: str, request: Request,
                        remember: bool = False) -> None:
    secure = _cookie_secure(request)
    # 先清掉「另一形态」的旧 cookie：浏览器把同名 Secure / 非 Secure cookie
    # 当成两个条目（cookie shadowing），只覆盖当前形态会留下一个失效的旧会话
    # cookie 抢在前面，表现为「登录成功又立刻弹回登录页」。删除在前、写入在后，
    # 浏览器按顺序处理，最终留下的就是本次的新会话。
    response.delete_cookie(
        common.COOKIE_NAME, path="/", secure=not secure, httponly=True, samesite="lax",
    )
    kwargs = dict(
        httponly=True,
        samesite="lax",
        secure=secure,
        path="/",
    )
    if remember:
        kwargs["max_age"] = 30 * 86400
    # 不勾选“保持登录”：不下发 Max-Age → 浏览器会话 cookie（关浏览器即失效），
    # 服务端会话仍保留 7 天兜底
    response.set_cookie(common.COOKIE_NAME, token, **kwargs)


@router.post("/logout")
async def logout(request: Request, response: Response):
    # 同名 cookie 可能有多条影子条目，逐个把对应的会话都清掉
    tokens = common.session_tokens(request)
    if tokens:
        with db.connect() as conn:
            for token in tokens:
                conn.execute("DELETE FROM sessions WHERE token_hash = ?", (security.session_token_hash(token),))
            conn.commit()
    # 两种形态都删一遍：浏览器可能同时存着同名的 Secure / 非 Secure 条目
    # （cookie shadowing），只删一种会留下失效旧 cookie 抢在前面，
    # 下次登录后所有请求都按旧 token 判 401。
    for secure in (False, True):
        response.delete_cookie(
            common.COOKIE_NAME,
            path="/",
            secure=secure,
            httponly=True,
            samesite="lax",
        )
    return {"ok": True}


@router.get("/me")
async def me(request: Request):
    user = common.current_admin(request)
    return common.user_payload(user)


# ---------- 仪表盘 ----------
@router.get("/dashboard")
async def dashboard(request: Request):
    common.require_admin(request)
    days = []
    # stats_daily / counters 都按 UTC 记日期（security.today_str），后台图表也必须用
    # UTC，否则服务器在 UTC+8 时，凌晨 0–8 点的访问会被算到「昨天」，出现图表与
    # 仪表盘数字对不上的情况。
    today = security.utcnow().date()
    with db.connect() as conn:
        row = conn.execute("SELECT"
                           " (SELECT COUNT(*) FROM posts WHERE status='published') AS published,"
                           " (SELECT COUNT(*) FROM posts WHERE status='draft') AS drafts,"
                           " (SELECT COUNT(*) FROM media) AS media_count,"
                           " (SELECT COALESCE(SUM(size),0) FROM media) AS media_bytes,"
                           " (SELECT COUNT(*) FROM visit_log WHERE malicious=1) AS malicious_recent,"
                           " (SELECT COUNT(*) FROM visit_log) AS visits_recent,"
                           " (SELECT COUNT(*) FROM ip_blocks) AS blocked"
                           ).fetchone()
        chart_rows = conn.execute(
            "SELECT day, visits FROM stats_daily WHERE day >= ?", ((today - timedelta(days=13)).isoformat(),)
        ).fetchall()
        chart_map = {r["day"]: r["visits"] for r in chart_rows}
        total = conn.execute("SELECT value FROM counters WHERE key='total_visits'").fetchone()
        today_row = conn.execute("SELECT visits FROM stats_daily WHERE day = ?", (today.isoformat(),)).fetchone()
    for i in range(13, -1, -1):
        d = (today - timedelta(days=i)).isoformat()
        days.append({"day": d, "visits": max(0, _safe_int(chart_map.get(d, 0)))})
    tg = common.get_settings_dict(["tg_bot_token", "tg_chat_id", "auto_backup", "proxy_cache_mb", "auto_block", "site_title"])
    return {
        "published": row["published"],
        "drafts": row["drafts"],
        "media_count": row["media_count"],
        "media_bytes": row["media_bytes"],
        "malicious_recent": row["malicious_recent"],
        "visits_recent": row["visits_recent"],
        "blocked": row["blocked"],
        "total_visits": max(0, _safe_int(total["value"])) if total else 0,
        "today_visits": max(0, _safe_int(today_row["visits"])) if today_row else 0,
        "chart": days,
        "telegram_configured": bool(tg["tg_bot_token"] and tg["tg_chat_id"]),
        "proxy_cache_mb": max(0, min(2048, _safe_int(tg["proxy_cache_mb"] or 64, 64))),
        "retention_hours": site_guard.log_retention_hours(),
        "maintenance_enabled": common.get_setting("maintenance_enabled", "0") == "1",
    }


# ---------- 站点 / Telegram 设置 ----------
FRAME_ID_RE = re.compile(r"^[a-z0-9_-]{1,32}$")
FRAME_CSS_MAX = 4000


def clean_frame_css(css: str) -> str:
    """清洗自定义头像框 CSS：只允许纯 CSS，必须限定在头像框作用域内。

    前端还会再校验一次（为了即时提示），这里是真正的兜底：
    长度上限、禁止 </、禁止 @import、花括号必须配平、必须自己限定作用域；
    只额外放行 my-frame-* 的 @keyframes。
    """
    css = (css or "").strip()
    if not css:
        return ""
    if len(css) > FRAME_CSS_MAX:
        raise HTTPException(status_code=400, detail=f"自定义头像框 CSS 最多 {FRAME_CSS_MAX} 个字符")
    if "</" in css.lower():
        raise HTTPException(status_code=400, detail="CSS 里不能出现 HTML 结束标签")
    if "@import" in css.lower():
        raise HTTPException(status_code=400, detail="不支持 @import，请把样式直接写在下面")
    depth, bad = common.css_brace_scan(css)
    if bad is not None:
        raise HTTPException(status_code=400, detail="花括号不匹配：多了一个 }")
    if depth != 0:
        raise HTTPException(status_code=400, detail=f"花括号不匹配：还差 {depth} 个 }}")
    if not common.css_scope_ok(css):
        raise HTTPException(
            status_code=400,
            detail='每条选择器都必须以 .avatar-frame-host 开头（例如 .avatar-frame-host[data-avatar-frame="custom"]::before）；只允许 my-frame-* 的 @keyframes，不支持 @media 等整站规则',
        )
    return css


def _safe_avatar_url(url: str) -> bool:
    """头像只允许本站媒体/静态路径或 http(s) 链接，避免 javascript: 之类的怪东西。"""
    if url.startswith("/media/") or url.startswith("/static/"):
        return True
    return url.startswith("http://") or url.startswith("https://")


def _media_mime_lookup(media_id: int):
    """给 display_image_url_ok 用的 mime 查询；找不到返回 None。"""
    with db.connect() as conn:
        row = conn.execute("SELECT mime FROM media WHERE id = ?", (media_id,)).fetchone()
    return row["mime"] if row else None


class SettingsPayload(BaseModel):
    telegram_bot_token: Optional[str] = None
    telegram_chat_id: Optional[str] = None
    auto_backup: Optional[bool] = None
    proxy_cache_mb: Optional[int] = None
    auto_block: Optional[bool] = None
    ip_mask_enabled: Optional[bool] = None
    site_title: Optional[str] = None
    author_name: Optional[str] = None
    author_bio: Optional[str] = None
    author_avatar: Optional[str] = None
    favicon_url: Optional[str] = None
    author_gender: Optional[str] = None
    author_gender_custom: Optional[str] = None
    author_frame: Optional[str] = None
    author_frame_css: Optional[str] = None
    # ---- 关于页补充信息 ----
    about_bio: Optional[str] = None
    about_email: Optional[str] = None
    about_website: Optional[str] = None
    about_social: Optional[str] = None
    turnstile_enabled: Optional[bool] = None
    turnstile_login: Optional[bool] = None
    turnstile_blog_gate: Optional[bool] = None
    turnstile_api_guard: Optional[bool] = None
    turnstile_site_key: Optional[str] = None
    turnstile_secret: Optional[str] = None
    turnstile_secret_clear: Optional[bool] = None
    turnstile_login_threshold: Optional[int] = None
    turnstile_pass_minutes: Optional[int] = None
    risk_scan_block: Optional[bool] = None
    risk_preview_block: Optional[bool] = None
    media_storage: Optional[str] = None  # auto | telegram | local
    # ---- 侧边栏留言板 ----
    comments_enabled: Optional[bool] = None
    comments_turnstile: Optional[bool] = None
    comments_rate_limit: Optional[int] = None
    comments_rate_window_minutes: Optional[int] = None
    # 两套内置留言敏感词库（海外法规 / 中国大陆），独立开关。
    comments_sw_overseas: Optional[bool] = None
    comments_sw_cn: Optional[bool] = None
    # ---- 备案信息（中国大陆部署时显示在页脚） ----
    icp_enabled: Optional[bool] = None
    icp_number: Optional[str] = None
    # ---- 首页公告 ----
    announcement_enabled: Optional[bool] = None
    announcement_text: Optional[str] = None
    # ---- 博客广告 ----
    ads_enabled: Optional[bool] = None
    ads_slot_top: Optional[str] = None     # 首页列表顶部（自定义 HTML / 第三方广告位代码）
    ads_slot_post: Optional[str] = None    # 文章正文下方
    ads_script: Optional[str] = None       # 全站第三方脚本（如 AdSense loader）
    ads_home: Optional[list] = None        # 首页结构化广告（图片 / 文字，可多条轮换）
    ads_post: Optional[list] = None        # 文章页结构化广告
    ads_rotate_seconds: Optional[int] = None
    adblock_block: Optional[bool] = None   # 检测到广告拦截器时阻止阅读
    # ---- 站点防护 / 归档 / 维护 ----
    antiscrape_enabled: Optional[bool] = None
    archive_enabled: Optional[bool] = None
    archive_interval_hours: Optional[int] = None
    log_retention_hours: Optional[int] = None
    maintenance_enabled: Optional[bool] = None
    maintenance_message: Optional[str] = None
    # ---- 跨域（CORS）----
    cors_enabled: Optional[bool] = None
    cors_mode: Optional[str] = None        # whitelist | blacklist
    cors_origins: Optional[str] = None     # 一行一个来源
    verify: bool = True  # 校验 token 是否可连接；失败时前端可带 verify=false 强制保存


def _mark_missing_ad_images(items: list) -> None:
    """后台编辑时标出“图片已从媒体库删除”的卡片，避免用户以为广告没生效。"""
    ids = []
    for item in items:
        if isinstance(item, dict) and item.get("kind") == "image":
            try:
                mid = int(item.get("media_id") or 0)
            except (TypeError, ValueError):
                mid = 0
            if mid:
                ids.append(mid)
    if not ids:
        return
    good = set()
    with db.connect() as conn:
        placeholders = ",".join("?" * len(set(ids)))
        for row in conn.execute(
            f"SELECT id FROM media WHERE id IN ({placeholders}) "
            f"AND LOWER(mime) IN {DISPLAY_IMAGE_MIMES_SQL}",
            tuple(set(ids)),
        ).fetchall():
            good.add(int(row["id"]))
    for item in items:
        if not isinstance(item, dict) or item.get("kind") != "image":
            continue
        try:
            mid = int(item.get("media_id") or 0)
        except (TypeError, ValueError):
            mid = 0
        if mid and mid not in good:
            item["missing"] = True


@router.get("/settings")
async def get_settings(request: Request):
    common.require_cap(request, "settings")
    s = common.get_settings_dict([
        "tg_bot_token", "tg_chat_id", "auto_backup", "proxy_cache_mb", "auto_block",
        "ip_mask_enabled", "site_title", "setup_done", "media_storage",
        "comments_enabled", "comments_turnstile", "comments_rate_limit", "comments_rate_window_minutes",
        "comments_sw_overseas", "comments_sw_cn",
        "author_name", "author_bio", "author_avatar", "favicon_url", "author_gender", "author_gender_custom",
        "author_frame", "author_frame_css",
        "about_bio", "about_email", "about_website", "about_social",
        "turnstile_enabled", "turnstile_login", "turnstile_blog_gate", "turnstile_api_guard",
        "turnstile_site_key", "turnstile_secret", "turnstile_login_threshold", "turnstile_pass_minutes",
        "risk_scan_block", "risk_preview_block",
        "tg_backup_file_id", "tg_backup_at", "tg_backup_name",
        "icp_enabled", "icp_number",
        "announcement_enabled", "announcement_text",
        "ads_enabled", "ads_slot_top", "ads_slot_post", "ads_script", "adblock_block",
        "ads_home", "ads_post", "ads_rotate_seconds",
        "antiscrape_enabled", "archive_enabled", "archive_interval_hours",
        "archive_last_at", "archive_last_result", "archive_last_target",
        "log_retention_hours", "maintenance_enabled", "maintenance_message",
        "cors_enabled", "cors_mode", "cors_origins",
    ])
    home_ads = ads.load_stored(s["ads_home"])
    post_ads = ads.load_stored(s["ads_post"])
    _mark_missing_ad_images(home_ads)
    _mark_missing_ad_images(post_ads)
    return {
        "telegram_bot_token_masked": common.mask_token(s["tg_bot_token"]),
        "telegram_configured": bool(s["tg_bot_token"] and s["tg_chat_id"]),
        "telegram_chat_id": s["tg_chat_id"],
        "auto_backup": s["auto_backup"] == "1",
        "proxy_cache_mb": max(0, min(2048, _safe_int(s["proxy_cache_mb"] or 64, 64))),
        "auto_block": s["auto_block"] == "1",
        "ip_mask_enabled": (s["ip_mask_enabled"] or "1") == "1",
        "site_title": s["site_title"] or "我的博客",
        "author_name": s["author_name"] or "",
        "author_bio": s["author_bio"] or "",
        "author_avatar": s["author_avatar"] or "",
        "favicon_url": s["favicon_url"] or "",
        "author_gender": public.normalize_gender(s["author_gender"]),
        "author_gender_custom": public.normalize_gender_custom(s["author_gender_custom"]),
        "author_frame": s["author_frame"] or "none",
        "author_frame_css": s["author_frame_css"] or "",
        "about_bio": s["about_bio"] or "",
        "about_email": s["about_email"] or "",
        "about_website": s["about_website"] or "",
        "about_social": s["about_social"] or "",
        "turnstile_enabled": s["turnstile_enabled"] == "1",
        "turnstile_login": s["turnstile_login"] == "1",
        "turnstile_blog_gate": s["turnstile_blog_gate"] == "1",
        "turnstile_api_guard": s["turnstile_api_guard"] == "1",
        "turnstile_site_key": s["turnstile_site_key"] or "",
        "turnstile_secret_set": bool(s["turnstile_secret"]),
        "turnstile_secret_masked": common.mask_token(s["turnstile_secret"] or ""),
        "turnstile_login_threshold": max(1, min(20, _safe_int(s["turnstile_login_threshold"] or 3, 3))),
        "turnstile_pass_minutes": max(5, min(1440, _safe_int(s["turnstile_pass_minutes"] or 120, 120))),
        "risk_scan_block": (s["risk_scan_block"] or "1") == "1",
        "risk_preview_block": s["risk_preview_block"] == "1",
        "tg_backup_at": s["tg_backup_at"] or "",
        "tg_backup_name": s["tg_backup_name"] or "",
        "tg_backup_available": bool(s["tg_backup_file_id"]),
        "media_storage": s["media_storage"] or "auto",
        "comments_enabled": (s["comments_enabled"] or "1") == "1",
        "comments_turnstile": (s["comments_turnstile"] or "0") == "1",
        "comments_rate_limit": max(0, min(100, _safe_int(s["comments_rate_limit"] or 5, 5))),
        "comments_rate_window_minutes": max(1, min(1440, _safe_int(s["comments_rate_window_minutes"] or 10, 10))),
        "comments_sw_overseas": (s["comments_sw_overseas"] or "0") == "1",
        "comments_sw_cn": (s["comments_sw_cn"] or "0") == "1",
        "icp_enabled": s["icp_enabled"] == "1",
        "icp_number": s["icp_number"] or "",
        "announcement_enabled": s["announcement_enabled"] == "1",
        "announcement_text": s["announcement_text"] or "",
        "ads_enabled": s["ads_enabled"] == "1",
        "ads_slot_top": s["ads_slot_top"] or "",
        "ads_slot_post": s["ads_slot_post"] or "",
        "ads_script": s["ads_script"] or "",
        "ads_home": home_ads,
        "ads_post": post_ads,
        "ads_rotate_seconds": ads.rotate_seconds(s["ads_rotate_seconds"] or ads.DEFAULT_ROTATE),
        "adblock_block": s["adblock_block"] == "1",
        "antiscrape_enabled": (s["antiscrape_enabled"] or "1") == "1",
        "archive_enabled": s["archive_enabled"] == "1",
        "archive_interval_hours": archive_sync.interval_hours(s["archive_interval_hours"]),
        "archive_last_at": s["archive_last_at"] or "",
        "archive_last_result": s["archive_last_result"] or "",
        "archive_target": archive_sync.public_base(),
        "archive_running": archive_sync.running(),
        "log_retention_hours": site_guard.log_retention_hours(),
        "maintenance_enabled": s["maintenance_enabled"] == "1",
        "maintenance_message": s["maintenance_message"] or site_guard.DEFAULT_MAINTENANCE_TEXT,
        "cors_enabled": s["cors_enabled"] == "1",
        "cors_mode": s["cors_mode"] or "whitelist",
        "cors_origins": s["cors_origins"] or "",
        "blog_host": CONFIG.get("blog_host", ""),
        "admin_host": CONFIG.get("admin_host", ""),
    }


@router.put("/settings")
async def put_settings(payload: SettingsPayload, request: Request):
    common.require_cap(request, "settings")
    # 所有字段先校验、收集，最后一次事务写入。否则中途某个字段报 400 时，
    # 前面的 Telegram / 站点资料已经落库，留下半套配置。
    updates: dict[str, str] = {}
    turnstile_changed = False
    guard_changed = False
    log_retention_hours = None
    if payload.telegram_bot_token is not None:
        token = payload.telegram_bot_token.strip()[:200]
        if token:
            if payload.verify:
                try:
                    client = TelegramClient(token)
                    me_info = await client.get_me()
                    if not me_info.get("ok", True):
                        raise TelegramError("Token 无效")
                except TelegramError as e:
                    raise HTTPException(status_code=400, detail=f"Telegram 连接失败：{e}。也可选择“仍然保存”。")
            updates["tg_bot_token"] = token
        else:
            updates["tg_bot_token"] = ""
    if payload.telegram_chat_id is not None:
        updates["tg_chat_id"] = payload.telegram_chat_id.strip()[:100]
    if payload.auto_backup is not None:
        updates["auto_backup"] = "1" if payload.auto_backup else "0"
    if payload.proxy_cache_mb is not None:
        cap = min(2048, max(0, payload.proxy_cache_mb))
        updates["proxy_cache_mb"] = str(cap)
    if payload.auto_block is not None:
        updates["auto_block"] = "1" if payload.auto_block else "0"
    if payload.ip_mask_enabled is not None:
        updates["ip_mask_enabled"] = "1" if payload.ip_mask_enabled else "0"
    if payload.site_title is not None:
        updates["site_title"] = payload.site_title.strip()[:80]
    if payload.author_name is not None:
        updates["author_name"] = payload.author_name.strip()[:40]
    if payload.author_bio is not None:
        updates["author_bio"] = payload.author_bio.strip()[:300]
    if payload.author_gender is not None:
        gender = payload.author_gender.strip().lower()
        if gender not in public.GENDER_LABELS:
            raise HTTPException(status_code=400, detail="性别选项无效")
        updates["author_gender"] = gender
    if payload.author_gender_custom is not None:
        updates["author_gender_custom"] = public.normalize_gender_custom(payload.author_gender_custom)
    if payload.author_avatar is not None:
        url = payload.author_avatar.strip()[:500]
        if url and not _safe_avatar_url(url):
            raise HTTPException(status_code=400, detail="头像地址无效：请上传图片，或填写 /media/… 、/static/… 或 http(s) 链接")
        # /media 里可能是 SVG / TIFF / HEIC：这些地址 <img> 显示不出来，不能存成头像。
        if url and not display_image_url_ok(url, _media_mime_lookup):
            raise HTTPException(status_code=400, detail="头像只支持浏览器能显示的位图（PNG / JPG / WebP / GIF / AVIF / BMP / ICO）")
        updates["author_avatar"] = url
    if payload.favicon_url is not None:
        url = payload.favicon_url.strip()[:500]
        if url and not _safe_avatar_url(url):
            raise HTTPException(status_code=400, detail="站点图标地址无效：请上传图片，或填写 /media/… 、/static/… 或 http(s) 链接")
        # /favicon.ico 会把 /media/<id> 直接 302 过去；SVG 在 /media 是附件下载，
        # 标签页只会得到裂图，所以这里必须挡掉。
        if url and not display_image_url_ok(url, _media_mime_lookup):
            raise HTTPException(status_code=400, detail="站点图标只支持 PNG / JPG / WebP / GIF / AVIF / ICO；SVG 可以填写外部 https:// 地址")
        updates["favicon_url"] = url
    if payload.author_frame is not None:
        frame = payload.author_frame.strip().lower()
        if frame not in ("none", "custom") and not FRAME_ID_RE.match(frame):
            raise HTTPException(status_code=400, detail="头像框 id 无效（只能是小写字母、数字、- 和 _）")
        updates["author_frame"] = frame or "none"
    if payload.author_frame_css is not None:
        updates["author_frame_css"] = clean_frame_css(payload.author_frame_css)
    # ---- 关于页补充信息 ----
    if payload.about_bio is not None:
        updates["about_bio"] = payload.about_bio.strip()[:2000]
    if payload.about_email is not None:
        email = payload.about_email.strip()[:120]
        if email and not re.fullmatch(r"[^@\s]{1,64}@[^@\s]{1,120}", email):
            raise HTTPException(status_code=400, detail="邮箱格式不对")
        updates["about_email"] = email
    if payload.about_website is not None:
        website = payload.about_website.strip()[:500]
        if website and not website.lower().startswith(("http://", "https://")):
            raise HTTPException(status_code=400, detail="个人网站必须以 http:// 或 https:// 开头")
        updates["about_website"] = website
    if payload.about_social is not None:
        updates["about_social"] = public.normalize_social_links(payload.about_social)[:2000]
    # ---- Cloudflare Turnstile ----
    if payload.turnstile_site_key is not None:
        key = payload.turnstile_site_key.strip()[:100]
        if key and not re.fullmatch(r"[A-Za-z0-9_-]{10,100}", key):
            raise HTTPException(status_code=400, detail="Site Key 格式不对（应为 0x4AAAA… 这类字符）")
        updates["turnstile_site_key"] = key
    if payload.turnstile_secret_clear:
        updates["turnstile_secret"] = ""
    if payload.turnstile_secret is not None:
        secret = payload.turnstile_secret.strip()[:200]
        if secret and not re.fullmatch(r"[A-Za-z0-9_-]{10,200}", secret):
            raise HTTPException(status_code=400, detail="Secret Key 格式不对（应为 0x4AAAA… 这类字符）")
        if secret:
            updates["turnstile_secret"] = secret
    for field, key in (
        ("turnstile_enabled", "turnstile_enabled"),
        ("turnstile_login", "turnstile_login"),
        ("turnstile_blog_gate", "turnstile_blog_gate"),
        ("turnstile_api_guard", "turnstile_api_guard"),
        ("risk_scan_block", "risk_scan_block"),
        ("risk_preview_block", "risk_preview_block"),
    ):
        value = getattr(payload, field)
        if value is not None:
            updates[key] = "1" if value else "0"
    if payload.turnstile_login_threshold is not None:
        updates["turnstile_login_threshold"] = str(min(20, max(1, payload.turnstile_login_threshold)))
    if payload.turnstile_pass_minutes is not None:
        updates["turnstile_pass_minutes"] = str(min(1440, max(5, payload.turnstile_pass_minutes)))
    if any(v is not None for v in (
        payload.turnstile_enabled, payload.turnstile_login, payload.turnstile_blog_gate,
        payload.turnstile_api_guard, payload.turnstile_site_key, payload.turnstile_secret,
        payload.turnstile_secret_clear, payload.turnstile_login_threshold, payload.turnstile_pass_minutes,
        payload.risk_scan_block, payload.risk_preview_block,
    )):
        turnstile_changed = True
    if payload.media_storage is not None:
        pref = payload.media_storage.strip().lower()
        if pref not in ("auto", "telegram", "local"):
            raise HTTPException(status_code=400, detail="media_storage 必须是 auto / telegram / local")
        updates["media_storage"] = pref
    # ---- 侧边栏留言板 ----
    for field, key in (
        ("comments_enabled", "comments_enabled"),
        ("comments_turnstile", "comments_turnstile"),
        ("comments_sw_overseas", "comments_sw_overseas"),
        ("comments_sw_cn", "comments_sw_cn"),
    ):
        value = getattr(payload, field)
        if value is not None:
            updates[key] = "1" if value else "0"
    if payload.comments_rate_limit is not None:
        updates["comments_rate_limit"] = str(min(100, max(0, payload.comments_rate_limit)))
    if payload.comments_rate_window_minutes is not None:
        updates["comments_rate_window_minutes"] = str(min(1440, max(1, payload.comments_rate_window_minutes)))
    # ---- 备案信息 ----
    # 只有涉及备案字段时才校验，避免历史数据把「保存站点名」等其他操作也卡住；
    # 真正开启显示时必须有一个格式完全合规的备案号。
    if payload.icp_number is not None or payload.icp_enabled is not None:
        number_new = (
            payload.icp_number.strip()[:60]
            if payload.icp_number is not None
            else (common.get_setting("icp_number", "") or "").strip()
        )
        enabled_new = (
            payload.icp_enabled
            if payload.icp_enabled is not None
            else common.get_setting("icp_enabled", "") == "1"
        )
        if number_new and not public.is_valid_icp_number(number_new):
            raise HTTPException(
                status_code=400,
                detail=f"备案号格式不对：{public.ICP_FORMAT_HINT}",
            )
        if enabled_new and not number_new:
            raise HTTPException(status_code=400, detail="显示备案号前，请先填写备案号")
        if payload.icp_number is not None:
            updates["icp_number"] = number_new
        if payload.icp_enabled is not None:
            updates["icp_enabled"] = "1" if enabled_new else "0"
    # ---- 首页公告 ----
    announcement_text = None
    if payload.announcement_text is not None:
        announcement_text = payload.announcement_text.strip()[:200]
    if payload.announcement_enabled:
        current_text = announcement_text if announcement_text is not None else common.get_setting("announcement_text", "")
        if not (current_text or "").strip():
            raise HTTPException(status_code=400, detail="请先填写公告内容，再打开公开开关")
    if announcement_text is not None:
        updates["announcement_text"] = announcement_text
    if payload.announcement_enabled is not None:
        updates["announcement_enabled"] = "1" if payload.announcement_enabled else "0"
    # ---- 博客广告 ----
    # 所有广告字段先校验/收敛，最后在一个事务里写入：避免首页存成功、
    # 文章页或第三方脚本报错时留下半套配置。
    ad_updates = {}
    cleaned_ads = {}
    with db.connect() as conn:
        def _ad_image_ok(media_id: int) -> bool:
            row = conn.execute("SELECT mime FROM media WHERE id = ?", (media_id,)).fetchone()
            return bool(row and ads.image_mime_ok(row["mime"]))

        for field, key, label in (
            ("ads_home", "ads_home", "首页广告"),
            ("ads_post", "ads_post", "文章页广告"),
        ):
            value = getattr(payload, field)
            if value is None:
                continue
            try:
                cleaned_ads[key] = ads.clean_items(value, image_ok=_ad_image_ok)
            except ads.AdError as e:
                raise HTTPException(status_code=400, detail=f"{label}：{e}") from e

    for field, key, label in (
        ("ads_slot_top", "ads_slot_top", "列表广告代码"),
        ("ads_slot_post", "ads_slot_post", "文章广告代码"),
    ):
        value = getattr(payload, field)
        if value is None:
            continue
        code = value.strip()
        if len(code) > 8000:
            raise HTTPException(status_code=400, detail=f"{label}最多 8000 个字符")
        ad_updates[key] = code
    if payload.ads_script is not None:
        script = payload.ads_script.strip()
        if len(script) > 8000:
            raise HTTPException(status_code=400, detail="第三方脚本最多 8000 个字符")
        ad_updates["ads_script"] = script
    if payload.ads_rotate_seconds is not None:
        ad_updates["ads_rotate_seconds"] = str(ads.rotate_seconds(payload.ads_rotate_seconds))
    if payload.ads_enabled is not None:
        ad_updates["ads_enabled"] = "1" if payload.ads_enabled else "0"
    if payload.adblock_block is not None:
        ad_updates["adblock_block"] = "1" if payload.adblock_block else "0"
    for key, items in cleaned_ads.items():
        ad_updates[key] = ads.serialize(items)
    updates.update(ad_updates)
    # ---- 防扒站 / 归档 / 日志保留 / 维护模式 ----
    if payload.antiscrape_enabled is not None:
        updates["antiscrape_enabled"] = "1" if payload.antiscrape_enabled else "0"
        guard_changed = True
    if payload.archive_enabled is not None:
        updates["archive_enabled"] = "1" if payload.archive_enabled else "0"
    if payload.archive_interval_hours is not None:
        updates["archive_interval_hours"] = str(archive_sync.interval_hours(payload.archive_interval_hours))
    if payload.log_retention_hours is not None:
        log_retention_hours = min(site_guard.MAX_LOG_RETENTION_HOURS, max(1, int(payload.log_retention_hours)))
        updates["log_retention_hours"] = str(log_retention_hours)
    if payload.maintenance_enabled is not None:
        updates["maintenance_enabled"] = "1" if payload.maintenance_enabled else "0"
        guard_changed = True
    if payload.maintenance_message is not None:
        message = payload.maintenance_message.strip()[:300]
        updates["maintenance_message"] = message or site_guard.DEFAULT_MAINTENANCE_TEXT
        guard_changed = True
    # ---- 跨域 ----
    if payload.cors_mode is not None:
        mode = payload.cors_mode.strip().lower()
        if mode not in ("whitelist", "blacklist"):
            raise HTTPException(status_code=400, detail="跨域模式只能是 whitelist 或 blacklist")
        updates["cors_mode"] = mode
    if payload.cors_origins is not None:
        raw = payload.cors_origins.strip()[:4000]
        parsed = cors.parse_origins(raw)
        if raw and not parsed:
            raise HTTPException(status_code=400, detail="来源格式不对：一行一个域名，例如 https://blog.example.com 或 https://*.pages.dev")
        updates["cors_origins"] = "\n".join(parsed)
    if payload.cors_enabled is not None:
        updates["cors_enabled"] = "1" if payload.cors_enabled else "0"
    # 校验最终生效的组合配置，避免 Turnstile 被启用但缺密钥导致前台 503。
    current_ts = common.get_settings_dict(["turnstile_enabled", "turnstile_login", "turnstile_blog_gate", "turnstile_api_guard", "turnstile_site_key", "turnstile_secret"])
    effective_ts = {**current_ts, **updates}
    ts_required = any(effective_ts.get(k) == "1" for k in ("turnstile_enabled", "turnstile_login", "turnstile_blog_gate", "turnstile_api_guard"))
    ts_touched = any(k in updates for k in ("turnstile_enabled", "turnstile_login", "turnstile_blog_gate", "turnstile_api_guard", "turnstile_site_key", "turnstile_secret"))
    if ts_touched and ts_required and not (effective_ts.get("turnstile_site_key") and effective_ts.get("turnstile_secret")):
        raise HTTPException(status_code=400, detail="Turnstile 已启用但密钥不完整；请填写 Site Key 与 Secret Key，或先关闭所有 Turnstile 开关。")
    # 所有校验通过后一次性落库；任何一项失败都不会留下半套配置。
    common.set_settings(updates)
    if turnstile_changed:
        turnstile.invalidate_cache()
    if guard_changed:
        site_guard.invalidate_cache()
    if log_retention_hours is not None:
        try:
            db.prune_visit_log(hours=log_retention_hours)
        except Exception:
            logging.getLogger("myblog").warning("保存日志留存期后清理旧访客记录失败", exc_info=True)
    if any(v is not None for v in (payload.cors_enabled, payload.cors_mode, payload.cors_origins)):
        cors.invalidate_cache()
    return {"ok": True}


@router.post("/settings/test-telegram")
async def test_telegram(request: Request):
    common.require_cap(request, "settings")
    s = common.get_settings_dict(["tg_bot_token", "tg_chat_id"])
    if not s["tg_bot_token"]:
        return {"ok": False, "detail": "尚未配置 Bot Token"}
    client = TelegramClient(s["tg_bot_token"])
    try:
        me_info = await client.get_me()
    except TelegramError as e:
        return {"ok": False, "detail": str(e)}
    result = {
        "ok": True,
        "bot_username": me_info.get("username", ""),
        "bot_name": me_info.get("first_name", ""),
    }
    if s["tg_chat_id"]:
        try:
            chat = await client.get_chat(s["tg_chat_id"])
            result["chat_title"] = chat.get("title") or chat.get("username") or chat.get("id", "")
            result["chat_type"] = chat.get("type", "")
        except TelegramError as e:
            result["ok"] = False
            result["detail"] = f"Bot 已连接，但无法访问存储会话：{e}（请确认 Bot 已被加入该频道/群并设为管理员）"
    else:
        result["ok"] = False
        result["detail"] = "Bot 已连接；尚未填写“媒体存储 Chat ID / 频道”"
    return result


# ---------- 备份到 Telegram ----------
def build_backup_payload() -> bytes:
    """导出全站数据（文章 / 媒体索引 / 站点设置 / 统计 / 封禁），不含任何密码与 Token。"""
    safe_settings = [
        "site_title", "author_name", "author_bio", "author_avatar", "favicon_url", "author_gender", "author_gender_custom",
        "author_frame", "author_frame_css",
        "about_bio", "about_email", "about_website", "about_social",
        "announcement_enabled", "announcement_text",
        "media_storage", "auto_backup", "proxy_cache_mb", "auto_block",
        "ip_mask_enabled", "turnstile_enabled", "turnstile_login", "turnstile_blog_gate", "turnstile_api_guard",
        "turnstile_site_key", "turnstile_login_threshold", "turnstile_pass_minutes",
        "risk_scan_block", "risk_preview_block",
        "ads_enabled", "ads_slot_top", "ads_slot_post", "ads_script", "adblock_block",
        "ads_home", "ads_post", "ads_rotate_seconds",
        # 留言板的开关 / 限流 / 人机验证也属于站点行为，换机恢复时必须一起回来。
        # 这些键没有任何密钥，漏掉会让整站备份恢复后留言配置静默回默认值。
        "comments_enabled", "comments_turnstile",
        "comments_rate_limit", "comments_rate_window_minutes",
        # 两套敏感词库开关同样随整站备份走；默认关，空值恢复成 0 即可。
        "comments_sw_overseas", "comments_sw_cn",
        "antiscrape_enabled", "archive_enabled", "archive_interval_hours",
        "log_retention_hours", "maintenance_enabled", "maintenance_message",
        # 备案号和跨域属于站点行为；整站备份漏掉它们的话，换机恢复后页脚
        # 备案信息消失、静态托管 Pages 也会突然拿不到接口数据。
        "icp_enabled", "icp_number",
        "cors_enabled", "cors_mode", "cors_origins",
    ]
    settings = common.get_settings_dict(safe_settings)
    # comments_enabled 的默认值是「开」，而备份里的空字符串在恢复时会被
    # _sanitize_setting 收敛成 0。把未设置过的值写成显式默认，避免一份
    # 默认配置的整站备份恢复后把留言板关掉。
    if not str(settings.get("comments_enabled") or "").strip():
        settings["comments_enabled"] = "1"
    # ip_mask_enabled 默认是「开」；空字符串在恢复时会被开关清洗成 0。
    # 备份一份默认配置再恢复时，不能把「默认脱敏」悄悄变成「显示完整 IP」。
    if not str(settings.get("ip_mask_enabled") or "").strip():
        settings["ip_mask_enabled"] = "1"
    with db.connect() as conn:
        posts = [dict(r) for r in conn.execute(
            "SELECT id, title, slug, content_md, excerpt, status, cover_media_id, post_css, post_js, "
            "view_count, created_at, updated_at, published_at, pinned_at FROM posts"
        ).fetchall()]
        tag_map = {}
        for r in conn.execute("SELECT post_id, tag FROM post_tags ORDER BY tag").fetchall():
            tag_map.setdefault(r["post_id"], []).append(r["tag"])
        for post in posts:
            post["tags"] = tag_map.get(post["id"], [])
        media = [dict(r) for r in conn.execute(
            "SELECT id, kind, filename, mime, size, storage, tg_file_id, tg_file_unique_id, "
            "tg_message_id, local_path, purpose, created_at FROM media"
        ).fetchall()]
        # 大文件在 TG 里是分片的；只备份 media 主表会丢掉 media_parts，
        # 恢复后这些媒体永远 502（找不到 tg_file_id）。分片 ID 很小，一起带上。
        parts_map: dict[int, list] = {}
        for r in conn.execute(
            "SELECT media_id, seq, tg_file_id, tg_file_unique_id, size, message_id "
            "FROM media_parts ORDER BY media_id, seq"
        ).fetchall():
            parts_map.setdefault(r["media_id"], []).append(dict(r))
        for item in media:
            item["parts"] = parts_map.get(item["id"], [])
        counters = [dict(r) for r in conn.execute("SELECT key, value FROM counters").fetchall()]
        stats_daily = [dict(r) for r in conn.execute(
            "SELECT day, visits FROM stats_daily"
        ).fetchall()]
        ip_blocks = [dict(r) for r in conn.execute(
            "SELECT cidr, reason, created_at, created_by FROM ip_blocks"
        ).fetchall()]
        friend_links = community.export_friends(conn)
        albums = community.export_albums(conn)
        album_photos = community.export_album(conn)
        comments = [dict(r) for r in conn.execute(
            "SELECT id, name, email, content, images, reply, visible, ip_mask, ua, created_at, replied_at "
            "FROM comments ORDER BY id"
        ).fetchall()]
    doc = {
        "format": "myblog-backup",
        "version": 2,
        "app_version": APP_VERSION,
        "exported_at": security.iso_now(),
        "counts": {
            "posts": len(posts), "published": sum(1 for p in posts if p["status"] == "published"),
            "media": len(media), "blocks": len(ip_blocks),
            "friends": len(friend_links), "albums": len(albums), "album": len(album_photos),
            "comments": len(comments),
        },
        "settings": settings,
        "posts": posts,
        "media": media,
        "counters": counters,
        "stats_daily": stats_daily,
        "ip_blocks": ip_blocks,
        "friend_links": friend_links,
        "albums": albums,
        "album_photos": album_photos,
        "comments": comments,
    }
    return json.dumps(doc, ensure_ascii=False, indent=2).encode("utf-8")


def _snapshot_db_file() -> str:
    """导入前先把当前数据库完整备份一份（回滚用），返回文件名。"""
    import sqlite3 as _sqlite3
    from datetime import datetime as _dt
    from .config import DATA_DIR

    backup_dir = DATA_DIR / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        backup_dir.chmod(0o700)
    except OSError:
        pass
    name = f"pre-import-{_dt.utcnow().strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(4)}.db"
    target = backup_dir / name
    # Create the sensitive snapshot with restrictive permissions from the first byte,
    # and O_EXCL prevents concurrent imports from sharing the same timestamped file.
    fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
    os.close(fd)
    src = None
    try:
        src = _sqlite3.connect(db.DB_PATH, timeout=15)
        dst = _sqlite3.connect(target)
        try:
            src.backup(dst)
        finally:
            dst.close()
    except BaseException:
        target.unlink(missing_ok=True)
        raise
    finally:
        if src is not None:
            src.close()
    try:
        target.chmod(0o600)
    except OSError:
        pass
    # 小磁盘 VPS：只保留最近 2 份导入前快照（整库备份文件可能很大）
    try:
        snaps = sorted(backup_dir.glob("pre-import-*.db"), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in snaps[2:]:
            old.unlink(missing_ok=True)
    except OSError:
        pass
    return name


# 导入时永远不覆盖的键：装好站点的状态、机器人凭据、Turnstile 密钥，以及可执行 Xray 二进制的下载源。
IMPORT_PROTECTED = {"setup_done", "tg_bot_token", "tg_chat_id", "turnstile_secret", "tg_backup_file_id",
                    "tg_backup_at", "cf_api_token", "xray_download_url"}


def _safe_import_post_css(raw) -> str:
    """导入备份时的文章 CSS 清洗：与后台保存使用同一组硬规则。

    备份文件是上传的，不能因为它是 JSON 就绕过 ``_clean_post_css``。
    这里不抛异常（单篇 CSS 不合法不应该让整包导入失败），直接丢弃该字段。
    """
    css = str(raw or "").strip()[:8000]
    if not css:
        return ""
    if "</" in css.lower() or "@import" in css.lower():
        return ""
    depth, bad = common.css_brace_scan(css)
    if bad is not None or depth != 0:
        return ""
    return css


def _safe_import_post_js(raw) -> str:
    """导入备份时的文章 JS 清洗；非管理员由调用方直接传空。"""
    js = str(raw or "").strip()[:20000]
    if not js:
        return ""
    from .admin_posts import _clean_post_js
    try:
        return _clean_post_js(js, {"role": "admin"})
    except HTTPException:
        return ""


def _validated_import_parts(raw_parts, storage_kind: str) -> tuple[list[dict], int]:
    """Validate untrusted backup part metadata and cap each media object at 2 GiB."""
    if raw_parts is None:
        return [], 0
    if not isinstance(raw_parts, list):
        raise ValueError("media parts must be an array")
    if not raw_parts:
        return [], 0
    if storage_kind != "telegram":
        raise ValueError("local media cannot contain Telegram parts")
    if len(raw_parts) > parts_mod.MAX_PARTS:
        raise ValueError("too many Telegram media parts")
    cleaned: list[dict] = []
    total = 0
    for expected_seq, part in enumerate(raw_parts):
        if not isinstance(part, dict):
            raise ValueError("invalid Telegram media part")
        try:
            seq = int(part.get("seq"))
            size = int(part.get("size"))
        except (TypeError, ValueError, OverflowError):
            raise ValueError("invalid Telegram media part metadata") from None
        raw_file_id = part.get("tg_file_id")
        file_id = raw_file_id.strip() if isinstance(raw_file_id, str) else ""
        if seq != expected_seq or not file_id or len(file_id) > 500:
            raise ValueError("invalid Telegram media part sequence or file id")
        if not 1 <= size <= parts_mod.PART_SIZE:
            raise ValueError("invalid Telegram media part size")
        total += size
        if total > parts_mod.MAX_PARTS_TOTAL:
            raise ValueError("Telegram media exceeds the 2 GiB limit")
        raw_unique_id = part.get("tg_file_unique_id")
        if raw_unique_id is not None and not isinstance(raw_unique_id, str):
            raise ValueError("invalid Telegram unique file id")
        raw_message_id = part.get("message_id")
        if raw_message_id is not None:
            try:
                message_id = int(raw_message_id)
            except (TypeError, ValueError, OverflowError):
                raise ValueError("invalid Telegram message id") from None
            if not 1 <= message_id <= common.MAX_SQLITE_INT:
                raise ValueError("invalid Telegram message id")
        else:
            message_id = None
        cleaned.append({
            "seq": seq,
            "tg_file_id": file_id,
            "tg_file_unique_id": (raw_unique_id or "")[:200],
            "size": size,
            "message_id": message_id,
        })
    return cleaned, total


MAX_BACKUP_JSON_ITEM_BYTES = MAX_BACKUP_IMPORT_BYTES
MAX_BACKUP_JSON_SCALAR_BYTES = 1024 * 1024


def _scan_json_value_end(raw: bytes, start: int) -> int:
    """Return the end offset of one JSON value without constructing Python objects."""
    n = len(raw)
    while start < n and raw[start] in b" \t\r\n":
        start += 1
    if start >= n:
        raise ValueError("missing JSON value")
    first = raw[start]
    if first not in (0x7B, 0x5B):  # object/array: match delimiters, skipping strings
        if first == 0x22:
            i, escaped = start + 1, False
            while i < n:
                c = raw[i]
                if escaped:
                    escaped = False
                elif c == 0x5C:
                    escaped = True
                elif c == 0x22:
                    return i + 1
                i += 1
            raise ValueError("unterminated JSON string")
        i = start
        while i < n and raw[i] not in b" \t\r\n,:]}":
            i += 1
        if i == start:
            raise ValueError("invalid JSON value")
        return i

    stack = [0x7D if first == 0x7B else 0x5D]
    in_string = escaped = False
    i = start + 1
    while i < n:
        c = raw[i]
        if in_string:
            if escaped:
                escaped = False
            elif c == 0x5C:
                escaped = True
            elif c == 0x22:
                in_string = False
        elif c == 0x22:
            in_string = True
        elif c in (0x7B, 0x5B):
            stack.append(0x7D if c == 0x7B else 0x5D)
        elif c in (0x7D, 0x5D):
            if not stack or stack[-1] != c:
                raise ValueError("mismatched JSON delimiter")
            stack.pop()
            if not stack:
                return i + 1
        i += 1
    raise ValueError("unterminated JSON container")


class _BackupArrayView:
    """A top-level JSON array kept as byte offsets and decoded one record at a time."""
    def __init__(self, raw: bytes, start: int, end: int):
        self.raw, self.start, self.end = raw, start, end
        self._length = None

    def _spans(self):
        raw = self.raw
        i = self.start + 1
        limit = self.end - 1
        while i < limit and raw[i] in b" \t\r\n":
            i += 1
        if i == limit:
            return
        while i < limit:
            item_start = i
            item_end = _scan_json_value_end(raw, i)
            if item_end > limit or item_end - item_start > MAX_BACKUP_JSON_ITEM_BYTES:
                raise ValueError("backup array item too large")
            yield item_start, item_end
            i = item_end
            while i < limit and raw[i] in b" \t\r\n":
                i += 1
            if i == limit:
                break
            if raw[i] != 0x2C:
                raise ValueError("expected array comma")
            i += 1
            while i < limit and raw[i] in b" \t\r\n":
                i += 1
            if i >= limit:
                raise ValueError("trailing array comma")

    def __iter__(self):
        count = 0
        for start, end in self._spans():
            count += 1
            yield json.loads(self.raw[start:end])
        self._length = count

    def __len__(self):
        if self._length is None:
            self._length = sum(1 for _ in self._spans())
        return self._length


def _stream_backup_document(raw: bytes) -> dict:
    """Parse backup metadata and validate arrays while keeping only one array row in RAM."""
    if len(raw) > MAX_BACKUP_IMPORT_BYTES:
        raise HTTPException(status_code=400, detail=f"备份文件太大（上限 {MAX_BACKUP_IMPORT_MB}MB）")
    _check_backup_json_complexity(raw)
    n = len(raw)
    i = 0
    while i < n and raw[i] in b" \t\r\n":
        i += 1
    if i >= n or raw[i] != 0x7B:
        raise ValueError("backup root must be an object")
    i += 1
    doc = {}
    while True:
        while i < n and raw[i] in b" \t\r\n":
            i += 1
        if i < n and raw[i] == 0x7D:
            i += 1
            break
        key_end = _scan_json_value_end(raw, i)
        key = json.loads(raw[i:key_end])
        if not isinstance(key, str):
            raise ValueError("object key is not a string")
        i = key_end
        while i < n and raw[i] in b" \t\r\n":
            i += 1
        if i >= n or raw[i] != 0x3A:
            raise ValueError("expected object colon")
        i += 1
        while i < n and raw[i] in b" \t\r\n":
            i += 1
        value_start = i
        value_end = _scan_json_value_end(raw, value_start)
        if value_end - value_start > MAX_BACKUP_JSON_ITEM_BYTES and raw[value_start] == 0x7B:
            raise ValueError("backup object field too large")
        if raw[value_start] == 0x5B:
            value = _BackupArrayView(raw, value_start, value_end)
            # Validate each record before making a database snapshot; do not retain the
            # parsed list. Restoration re-parses one record at a time inside its transaction.
            for _item in value:
                del _item
        else:
            if value_end - value_start > MAX_BACKUP_JSON_SCALAR_BYTES:
                raise ValueError("backup scalar/object field too large")
            value = json.loads(raw[value_start:value_end])
        doc[key] = value
        i = value_end
        while i < n and raw[i] in b" \t\r\n":
            i += 1
        if i < n and raw[i] == 0x2C:
            i += 1
            continue
        if i < n and raw[i] == 0x7D:
            i += 1
            break
        raise ValueError("expected top-level object delimiter")
    while i < n and raw[i] in b" \t\r\n":
        i += 1
    if i != n:
        raise ValueError("trailing data after backup JSON")
    return doc


def _check_backup_json_complexity(raw: bytes) -> None:
    """Bound JSON structural complexity before parsing any backup data."""
    depth = tokens = 0
    in_string = escaped = in_scalar = False
    for byte in raw:
        if in_string:
            if escaped:
                escaped = False
            elif byte == 0x5C:
                escaped = True
            elif byte == 0x22:
                in_string = False
            continue
        if byte == 0x22:
            tokens += 1
            in_string = True
            in_scalar = False
        elif byte in (0x5B, 0x7B):
            tokens += 1
            depth += 1
            in_scalar = False
            if depth > MAX_BACKUP_JSON_DEPTH:
                raise HTTPException(status_code=400, detail="备份 JSON 嵌套层级过深")
        elif byte in (0x5D, 0x7D):
            tokens += 1
            depth -= 1
            in_scalar = False
        elif byte in (0x2C, 0x3A):
            tokens += 1
            in_scalar = False
        elif byte in (0x20, 0x09, 0x0A, 0x0D):
            in_scalar = False
        elif not in_scalar:
            tokens += 1
            in_scalar = True
        if tokens > MAX_BACKUP_JSON_TOKENS:
            raise HTTPException(status_code=400, detail="备份 JSON 结构过于复杂，超过服务器安全上限")


def restore_from_bundle(raw: bytes, allow_post_js: bool = False) -> dict:
    """Restore a backup with bounded-memory parsing, then transactionally replace data.

    allow_post_js 只给管理员：备份文件是上传的，如果副管理员也能借导入把
    post_js 塞进文章，就绕过了「只有管理员能写文章自定义 JS」的限制。
    """
    try:
        doc = _stream_backup_document(raw)
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=400, detail="这不是一个有效或超出安全限制的 JSON 备份文件")
    if not isinstance(doc, dict) or doc.get("format") != "myblog-backup":
        raise HTTPException(status_code=400, detail="备份格式不对：缺少 myblog-backup 标记")
    posts = doc.get("posts")
    if not isinstance(posts, (list, _BackupArrayView)):
        raise HTTPException(status_code=400, detail="备份里没有文章数据（posts）")

    def array_value(name):
        value = doc.get(name)
        return value if isinstance(value, (list, _BackupArrayView)) else []

    media = array_value("media")
    settings = doc.get("settings") if isinstance(doc.get("settings"), dict) else {}
    # A full backup intentionally omits the Turnstile secret. Validate imported gate
    # settings against the destination's current secret before snapshot/destructive work;
    # otherwise restoring on a fresh host could enable a gate with no credentials and
    # lock administrators out of login.
    incoming_ts = {}
    for key, value in settings.items():
        if key in TURNSTILE_IMPORT_KEYS and key in SETTINGS_EXPORT_KEYS:
            try:
                incoming_ts[key] = _sanitize_setting(key, value)
            except (ValueError, HTTPException):
                continue
    _validate_turnstile_import(incoming_ts)
    counters = array_value("counters")
    stats_daily = array_value("stats_daily")
    blocks = array_value("ip_blocks")
    friend_links = array_value("friend_links")
    albums = array_value("albums")
    album_photos = array_value("album_photos")
    comments = array_value("comments")

    snapshot = _snapshot_db_file()

    def val(row, key, default=None):
        v = row.get(key, default)
        return default if v is None else v

    with db.connect() as conn:
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM post_tags")
            conn.execute("DELETE FROM posts")
            conn.execute("DELETE FROM album_photos")
            conn.execute("DELETE FROM albums")
            conn.execute("DELETE FROM friend_links")
            # 留言表不存外键，但图片 ID 在 JSON 里；不一起清会让旧留言指向新导入的媒体。
            conn.execute("DELETE FROM comments")
            conn.execute("DELETE FROM media")
            conn.execute("DELETE FROM ip_blocks")
            conn.execute("DELETE FROM counters")
            conn.execute("DELETE FROM stats_daily")
            # 备份里不包含访问明細 / 地理聚合；不全清掉会出现「统计已恢复、
            # 访客明细还是旧站」的错乱。visit_geo 只是 IP→国家的缓存，也一起清。
            conn.execute("DELETE FROM visit_log")
            conn.execute("DELETE FROM visit_geo")
            conn.execute("DELETE FROM geo_daily")
            for p in posts:
                post_status = "published" if val(p, "status") == "published" else "draft"
                pinned_at = val(p, "pinned_at") if post_status == "published" else None
                if pinned_at is not None:
                    pinned_at = str(pinned_at).strip()[:40] or None
                conn.execute(
                    "INSERT INTO posts(id, title, slug, content_md, excerpt, status, cover_media_id, post_css, post_js, "
                    "view_count, created_at, updated_at, published_at, pinned_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        val(p, "id"), str(val(p, "title", "无标题"))[:200], str(val(p, "slug", "post"))[:200],
                        str(val(p, "content_md", "")), str(val(p, "excerpt", ""))[:500],
                        post_status,
                        val(p, "cover_media_id"),
                        _safe_import_post_css(val(p, "post_css", "")),
                        _safe_import_post_js(val(p, "post_js", "")) if allow_post_js else "",
                        int(val(p, "view_count", 0) or 0),
                        str(val(p, "created_at", security.iso_now())), str(val(p, "updated_at", security.iso_now())),
                        val(p, "published_at"), pinned_at,
                    ),
                )
                raw_tags = p.get("tags") if isinstance(p.get("tags"), list) else []
                clean, seen = [], set()
                for t in raw_tags[:8]:
                    tag = re.sub(r"\s+", " ", str(t or "")).strip().lstrip("#").strip()[:20]
                    if not tag or tag == "全部" or "/" in tag or "?" in tag or "#" in tag or tag.casefold() in seen:
                        continue
                    seen.add(tag.casefold())
                    clean.append(tag)
                if clean:
                    conn.executemany(
                        "INSERT OR IGNORE INTO post_tags(post_id, tag) VALUES (?, ?)",
                        [(val(p, "id"), t) for t in clean],
                    )
            restored_media_ids: set[int] = set()
            for m in media:
                try:
                    media_id = int(val(m, "id"))
                except (TypeError, ValueError):
                    media_id = None  # 让 SQLite 重新分配 id，避免损坏的备份把导出 / 查询搞崩
                storage_kind = "telegram" if val(m, "storage") == "telegram" else "local"
                # 只接受解析后仍位于 localmedia/ 内的路径；备份文件是用户上传的，
                # 不能让它借 local_path 指到 /etc/passwd 之类的系统文件。
                restored_local = (
                    safe_local_media_path(val(m, "local_path")) if storage_kind == "local" else None
                )
                local_path = str(restored_local) if restored_local is not None else None
                kind = "album" if val(m, "kind") == "album" else "library"
                purpose = "comment" if val(m, "purpose") == "comment" else "library"
                try:
                    media_size = int(val(m, "size", 0) or 0)
                except (TypeError, ValueError, OverflowError):
                    raise ValueError("invalid media size") from None
                if not 0 <= media_size <= parts_mod.MAX_PARTS_TOTAL:
                    raise ValueError("media exceeds the 2 GiB limit")
                raw_parts = m.get("parts", [])
                clean_parts, parts_size = _validated_import_parts(raw_parts, storage_kind)
                # The sum of part metadata is authoritative for disk-space planning;
                # stale or forged media.size must not understate migration requirements.
                if clean_parts:
                    media_size = parts_size
                raw_tg_file_id = val(m, "tg_file_id")
                raw_tg_unique_id = val(m, "tg_file_unique_id")
                if storage_kind == "telegram":
                    if raw_tg_file_id is not None and (not isinstance(raw_tg_file_id, str) or len(raw_tg_file_id) > 500):
                        raise ValueError("invalid Telegram file id")
                    if raw_tg_unique_id is not None and (not isinstance(raw_tg_unique_id, str) or len(raw_tg_unique_id) > 200):
                        raise ValueError("invalid Telegram unique file id")
                tg_file_id = str(raw_tg_file_id or "").strip() or None
                tg_unique_id = str(raw_tg_unique_id or "").strip() or None
                try:
                    tg_message_id = int(val(m, "tg_message_id")) if val(m, "tg_message_id") is not None else None
                except (TypeError, ValueError, OverflowError):
                    raise ValueError("invalid Telegram message id") from None
                if tg_message_id is not None and not 1 <= tg_message_id <= common.MAX_SQLITE_INT:
                    raise ValueError("invalid Telegram message id")
                if storage_kind == "telegram" and not clean_parts and not tg_file_id:
                    raise ValueError("Telegram media has no file id")
                if storage_kind != "telegram":
                    tg_file_id = tg_unique_id = tg_message_id = None
                cur = conn.execute(
                    "INSERT INTO media(id, kind, filename, mime, size, storage, tg_file_id, "
                    "tg_file_unique_id, tg_message_id, local_path, purpose, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        media_id, kind, str(val(m, "filename", "file"))[:200],
                        str(val(m, "mime", "application/octet-stream"))[:120],
                        media_size,
                        storage_kind,
                        tg_file_id, tg_unique_id, tg_message_id,
                        local_path, purpose, str(val(m, "created_at", security.iso_now())),
                    ),
                )
                if media_id is None:
                    media_id = cur.lastrowid
                if media_id:
                    restored_media_ids.add(int(media_id))
                for part in clean_parts:
                    conn.execute(
                        "INSERT INTO media_parts(media_id, seq, tg_file_id, "
                        "tg_file_unique_id, size, message_id) VALUES (?, ?, ?, ?, ?, ?)",
                        (
                            media_id, part["seq"], part["tg_file_id"],
                            part["tg_file_unique_id"], part["size"], part["message_id"],
                        ),
                    )
            restored_albums = community.restore_albums(conn, albums)
            if not restored_albums:
                conn.execute(
                    "INSERT INTO albums(id, name, description, sort_order, created_at) "
                    "VALUES (1, '默认相册', '', 0, ?)", (security.iso_now(),)
                )
                restored_albums = 1
            restored_friends = community.restore_friends(conn, friend_links)
            restored_album = community.restore_album(conn, album_photos)
            restored_comments = 0
            for c in comments:
                if not isinstance(c, dict):
                    continue
                raw_images = c.get("images") if isinstance(c.get("images"), str) else "[]"
                try:
                    parsed_images = json.loads(raw_images)
                except (TypeError, ValueError):
                    parsed_images = []
                if not isinstance(parsed_images, list):
                    parsed_images = []
                image_ids: list[int] = []
                for raw_id in parsed_images[:7]:
                    mid = common.safe_row_id(raw_id)
                    if mid and mid in restored_media_ids and mid not in image_ids:
                        image_ids.append(mid)
                reply = str(val(c, "reply", ""))[:1000]
                # JSON 备份里 visible 可能是字符串 "0"/"false"；直接用
                # `1 if value else 0` 会把它们当成真值，导致隐藏留言被公开。
                raw_visible = val(c, "visible", 1)
                if isinstance(raw_visible, str):
                    visible = 1 if raw_visible.strip().lower() in ("1", "true", "yes", "on") else 0
                else:
                    visible = 1 if raw_visible else 0
                conn.execute(
                    "INSERT INTO comments(name, email, content, images, reply, visible, ip_mask, ua, created_at, replied_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        str(val(c, "name", "匿名"))[:40],
                        str(val(c, "email", ""))[:120],
                        str(val(c, "content", ""))[:2000],
                        json.dumps(image_ids, ensure_ascii=False),
                        reply, visible,
                        str(val(c, "ip_mask", ""))[:64], str(val(c, "ua", ""))[:200],
                        str(val(c, "created_at", security.iso_now())),
                        val(c, "replied_at") if reply else None,
                    ),
                )
                restored_comments += 1
            if db.fts_mode() != "none":
                # 旧实现只替换了 posts，没有重建索引：搜索结果会沿用旧文章的内容，
                # 新导入的文章反而搜不到。这里按 posts 全量重建一次（普通 FTS5 表
                # 不支持 external-content 的 'rebuild' 命令，会静默不生效）。
                db.rebuild_fts(conn)
            for b in blocks:
                cidr = security.normalize_ip_or_cidr(str(val(b, "cidr", "")))
                if not cidr:
                    continue
                conn.execute(
                    "INSERT OR IGNORE INTO ip_blocks(cidr, reason, created_at, created_by) VALUES (?, ?, ?, ?)",
                    (cidr, str(val(b, "reason", ""))[:200], str(val(b, "created_at", security.iso_now())),
                     str(val(b, "created_by", "import"))[:40]),
                )
            for c in counters:
                conn.execute("INSERT OR REPLACE INTO counters(key, value) VALUES (?, ?)",
                             (str(val(c, "key", ""))[:60], int(val(c, "value", 0) or 0)))
            for d in stats_daily:
                day = str(val(d, "day", ""))[:10]
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
                    continue
                conn.execute("INSERT OR REPLACE INTO stats_daily(day, visits) VALUES (?, ?)",
                             (day, int(val(d, "visits", 0) or 0)))
            restored_keys = 0
            restored_names: set[str] = set()
            skipped_settings: list[str] = []
            for key, value in settings.items():
                if key in IMPORT_PROTECTED or not isinstance(key, str) or not key:
                    continue
                # 备份文件是上传的：只接受设置导出白名单里的键。以前未知键会
                # 原样写入 settings，等于让一份备份绕过 put_settings 去改
                # xray_autostart / server_public_ip / geo_lookup 等内部开关。
                if key not in SETTINGS_EXPORT_KEYS:
                    skipped_settings.append(key[:60])
                    continue
                # 已知站点设置必须走和后台保存相同的清洗逻辑，否则
                # proxy_cache_mb="abc" 之类会让「设置」页 500。
                try:
                    cleaned = _sanitize_setting(key, value)
                except (ValueError, HTTPException):
                    continue
                conn.execute(
                    "INSERT INTO settings(key, value, updated_at) VALUES (?, ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                    (key, cleaned, security.iso_now()),
                )
                restored_keys += 1
                restored_names.add(key)
            conn.commit()
        except Exception as e:
            conn.rollback()
            raise HTTPException(status_code=400, detail=f"导入失败，已回滚（快照：{snapshot}）：{e}") from e
    if restored_keys:
        common.invalidate_settings_cache()
    security.invalidate_blocklist()
    # 旧媒体 id 在新备份里可能对应另一张图 / 另一段视频；{id}_parts 缓存和缩略图
    # 都按 id 命名，不清理会继续把旧文件当新文件返回。这里只清缓存，不动 localmedia。
    for directory in (PROXY_CACHE_DIR, thumbs.THUMB_DIR):
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if entry.is_file():
                        try:
                            os.unlink(entry.path)
                        except OSError:
                            pass
        except OSError:
            pass
    # 整站备份里的设置是直接写库的，绕过 put_settings；相关进程内缓存要一起失效
    changed_keys = restored_names - IMPORT_PROTECTED
    if changed_keys & {"antiscrape_enabled", "maintenance_enabled", "maintenance_message"}:
        site_guard.invalidate_cache()
    if any(k.startswith("turnstile_") or k in ("risk_scan_block", "risk_preview_block") for k in changed_keys):
        turnstile.invalidate_cache()
    if changed_keys & {"cors_enabled", "cors_mode", "cors_origins"}:
        cors.invalidate_cache()
    return {
        "ok": True,
        "snapshot": snapshot,
        "posts": len(posts),
        "media": len(media),
        "comments": restored_comments if "restored_comments" in locals() else 0,
        "blocks": len(blocks),
        "settings": restored_keys,
        "settings_skipped": len(skipped_settings),
        "settings_skipped_keys": skipped_settings[:20],
        "friends": restored_friends,
        "albums": restored_albums,
        "album": restored_album,
    }


# ---------- 设置单独导出 / 导入（不碰文章与媒体） ----------
# 只包含可安全迁移的「站点行为」设置：外观、管理员资料、安全开关、存储偏好等。
# 刻意不含：管理员密码、Telegram Token / Chat ID、Turnstile Secret、代理地址（里面可能带密码）、
# 可执行 Xray 二进制的下载源，以及博客域名 / 端口（每台机器不同，改了会打不开站点）。
SETTINGS_EXPORT_KEYS = [
    "site_title", "author_name", "author_bio", "author_avatar", "favicon_url", "author_gender", "author_gender_custom",
    "author_frame", "author_frame_css",
    "about_bio", "about_email", "about_website", "about_social",
    "announcement_enabled", "announcement_text",
    "media_storage", "auto_backup", "proxy_cache_mb", "auto_block", "ip_mask_enabled",
    "turnstile_enabled", "turnstile_login", "turnstile_blog_gate", "turnstile_api_guard",
    "turnstile_site_key", "turnstile_login_threshold", "turnstile_pass_minutes",
    "risk_scan_block", "risk_preview_block",
    "icp_enabled", "icp_number",
    "ads_enabled", "ads_slot_top", "ads_slot_post", "ads_script", "adblock_block",
    "ads_home", "ads_post", "ads_rotate_seconds",
    "antiscrape_enabled", "archive_enabled", "archive_interval_hours",
    "log_retention_hours", "maintenance_enabled", "maintenance_message",
    "comments_enabled", "comments_turnstile",
    "comments_rate_limit", "comments_rate_window_minutes",
    "comments_sw_overseas", "comments_sw_cn",
    "cors_enabled", "cors_mode", "cors_origins",
    "xray_autostart",
]
_SETTINGS_SWITCHES = {
    "auto_backup", "auto_block", "ip_mask_enabled", "turnstile_enabled", "turnstile_login",
    "turnstile_blog_gate", "turnstile_api_guard", "risk_scan_block", "risk_preview_block",
    "xray_autostart", "icp_enabled", "ads_enabled", "adblock_block", "cors_enabled",
    "antiscrape_enabled", "archive_enabled", "maintenance_enabled", "announcement_enabled",
    "comments_enabled", "comments_turnstile",
    "comments_sw_overseas", "comments_sw_cn",
}
TURNSTILE_IMPORT_KEYS = {
    "turnstile_enabled", "turnstile_login", "turnstile_blog_gate", "turnstile_api_guard",
    "turnstile_site_key",
}


def _validate_turnstile_import(updates: dict[str, str]) -> None:
    """Do not apply an import that enables a Turnstile gate without destination secrets."""
    if not TURNSTILE_IMPORT_KEYS.intersection(updates):
        return
    current = common.get_settings_dict([*TURNSTILE_IMPORT_KEYS, "turnstile_secret"])
    effective = {**current, **updates}
    required = any(effective.get(key) == "1" for key in (
        "turnstile_enabled", "turnstile_login", "turnstile_blog_gate", "turnstile_api_guard",
    ))
    if required and not (effective.get("turnstile_site_key") and effective.get("turnstile_secret")):
        raise HTTPException(
            status_code=400,
            detail="导入会启用未配置完整的 Turnstile；请先在目标站补齐 Site Key 与 Secret，或关闭相关验证开关。",
        )


def build_settings_payload() -> bytes:
    settings = common.get_settings_dict(SETTINGS_EXPORT_KEYS)
    doc = {
        "format": "myblog-settings",
        "version": 1,
        "app_version": APP_VERSION,
        "exported_at": security.iso_now(),
        "count": len([k for k, v in settings.items() if v != ""]),
        "settings": {k: v for k, v in settings.items() if v != ""},
    }
    return json.dumps(doc, ensure_ascii=False, indent=2).encode("utf-8")


def _sanitize_setting(key: str, value) -> str:
    """把导入值收敛成安全的字符串；不合法时抛 ValueError（调用方跳过该键）。"""
    if isinstance(value, bool):
        raw = "1" if value else "0"
    elif isinstance(value, (int, float)):
        raw = str(int(value))
    elif isinstance(value, str):
        raw = value.strip()
    else:
        raise ValueError("类型不支持")
    if key in ("ads_home", "ads_post"):
        raw = raw[:20000]
        if not raw:
            return ""  # 空字符串就是“没有广告”，不能丢给 json.loads 后整条跳过
        try:
            items = ads.clean_items(json.loads(raw), require_media=False)
        except (ValueError, TypeError):
            raise ValueError("广告数据格式不对") from None
        return ads.serialize(items)
    if key in ("ads_slot_top", "ads_slot_post", "ads_script"):
        # 后台保存这几个广告代码允许 8000 字符；恢复备份不能悄悄截成 4000。
        return raw[:8000]
    if key == "ads_rotate_seconds":
        return str(ads.rotate_seconds(raw))
    if key == "archive_interval_hours":
        return str(archive_sync.interval_hours(raw))
    if key == "log_retention_hours":
        try:
            n = int(raw or site_guard.DEFAULT_LOG_RETENTION_HOURS)
        except (TypeError, ValueError):
            n = site_guard.DEFAULT_LOG_RETENTION_HOURS
        return str(min(site_guard.MAX_LOG_RETENTION_HOURS, max(1, n)))
    if key == "comments_rate_limit":
        try:
            n = int(raw or 5)
        except (TypeError, ValueError):
            n = 5
        return str(min(100, max(0, n)))
    if key == "comments_rate_window_minutes":
        try:
            n = int(raw or 10)
        except (TypeError, ValueError):
            n = 10
        return str(min(1440, max(1, n)))
    if key == "maintenance_message":
        return raw[:300] or site_guard.DEFAULT_MAINTENANCE_TEXT
    raw = raw[:4000]
    if key in _SETTINGS_SWITCHES:
        return "1" if raw in ("1", "true", "yes", "on") or value is True else "0"
    if key == "cors_mode":
        if raw not in ("whitelist", "blacklist"):
            raise ValueError("cors_mode 只能是 whitelist / blacklist")
        return raw
    if key == "cors_origins":
        parsed = cors.parse_origins(raw)
        if raw and not parsed:
            raise ValueError("来源格式不对")
        return "\n".join(parsed)
    if key == "media_storage":
        if raw not in ("auto", "telegram", "local"):
            raise ValueError("media_storage 只能是 auto / telegram / local")
    elif key == "proxy_cache_mb":
        raw = str(min(2048, max(0, int(raw or 0))))
    elif key == "turnstile_login_threshold":
        raw = str(min(20, max(1, int(raw or 3))))
    elif key == "turnstile_pass_minutes":
        raw = str(min(1440, max(5, int(raw or 120))))
    elif key == "turnstile_site_key":
        if raw and not re.fullmatch(r"[A-Za-z0-9_-]{10,100}", raw):
            raise ValueError("Site Key 格式不对")
    elif key == "author_avatar":
        raw = raw[:500]
        if raw and not _safe_avatar_url(raw):
            raise ValueError("头像地址无效")
    elif key == "favicon_url":
        raw = raw[:500]
        if raw and not _safe_avatar_url(raw):
            raise ValueError("站点图标地址无效")
    elif key == "icp_number":
        raw = raw[:60]
        if raw and not public.is_valid_icp_number(raw):
            raise ValueError(f"备案号格式不对：{public.ICP_FORMAT_HINT}")
    elif key == "author_frame":
        frame = raw.lower() or "none"
        if frame not in ("none", "custom") and not FRAME_ID_RE.match(frame):
            raise ValueError("头像框 id 无效")
        raw = frame
    elif key == "author_frame_css":
        raw = clean_frame_css(raw)
    elif key == "xray_download_url":
        # This URL selects a binary that the full-admin-only installer executes.
        # Never accept it from a portable settings/backup document.
        raise ValueError("Xray 可执行文件下载源不能通过设置导入修改")
    elif key == "site_title":
        raw = raw[:80]
    elif key == "author_name":
        raw = raw[:40]
    elif key == "author_bio":
        raw = raw[:300]
    elif key == "about_bio":
        raw = raw[:2000]
    elif key == "about_email":
        raw = raw[:120]
        if raw and not re.fullmatch(r"[^@\s]{1,64}@[^@\s]{1,120}", raw):
            raise ValueError("邮箱格式不对")
    elif key == "about_website":
        raw = raw[:500]
        if raw and not raw.lower().startswith(("http://", "https://")):
            raise ValueError("个人网站必须以 http:// 或 https:// 开头")
    elif key == "about_social":
        raw = public.normalize_social_links(raw)[:2000]
    elif key == "author_gender":
        if raw not in public.GENDER_LABELS:
            raise ValueError("性别选项无效")
    elif key == "author_gender_custom":
        raw = public.normalize_gender_custom(raw)
    elif key == "announcement_text":
        raw = raw[:200]
    return raw


def restore_settings_bundle(raw: bytes) -> dict:
    """只恢复设置项；文章、媒体、账号、域名一条都不动。"""
    try:
        doc = json.loads(raw.decode("utf-8"))
    except Exception as e:
        raise HTTPException(status_code=400, detail="这个文件不是有效的 JSON，可能是选错了文件或下载时损坏了") from e
    if not isinstance(doc, dict):
        raise HTTPException(status_code=400, detail="文件内容应该是一个 JSON 对象")
    fmt = doc.get("format")
    if fmt not in ("myblog-settings", "myblog-backup"):
        raise HTTPException(status_code=400, detail="这不是本站导出的设置（format 应为 myblog-settings）")
    settings = doc.get("settings")
    if not isinstance(settings, dict) or not settings:
        raise HTTPException(status_code=400, detail="文件里没有 settings 内容")
    applied, skipped = [], []
    updates: dict[str, str] = {}
    for key, value in settings.items():
        if not isinstance(key, str) or key in IMPORT_PROTECTED or key not in SETTINGS_EXPORT_KEYS:
            skipped.append(str(key)[:60])
            continue
        try:
            cleaned = _sanitize_setting(key, value)
        except (ValueError, HTTPException):
            skipped.append(key)
            continue
        updates[key] = cleaned
        applied.append(key)
    # Prevent both settings-only and full-backup imports from enabling an incomplete gate.
    _validate_turnstile_import(updates)
    # 一次性写入：避免中途数据库报错时只导入了一半设置。
    common.set_settings(updates)
    if any(k.startswith("turnstile_") or k in ("risk_scan_block", "risk_preview_block") for k in applied):
        turnstile.invalidate_cache()
    if any(k in ("antiscrape_enabled", "maintenance_enabled", "maintenance_message") for k in applied):
        site_guard.invalidate_cache()
    if any(k in ("cors_enabled", "cors_mode", "cors_origins") for k in applied):
        cors.invalidate_cache()
    note = ""
    if fmt == "myblog-backup":
        note = "这是整站备份文件，本次只导入了其中的设置部分（文章、媒体、账号没动）"
    return {
        "ok": True,
        "applied": applied,
        "skipped": skipped,
        "count": len(applied),
        "source": fmt,
        "note": note,
    }


@router.get("/settings/export")
async def export_settings(request: Request):
    """把「设置」单独导出成 JSON（不含文章、媒体、密码、Token、代理地址、域名）。"""
    common.require_cap(request, "backup")
    payload = build_settings_payload()
    stamp = security.iso_now().replace("T", "-").replace(":", "")[:15]
    filename = f"myblog-settings-{stamp}.json"
    return Response(
        content=payload,
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/settings/import")
async def import_settings(request: Request, confirm: int = 0, file: UploadFile = File(...)):
    """从设置 JSON（或整站备份文件里的 settings 部分）恢复设置。"""
    common.require_cap(request, "backup")
    if confirm != 1:
        raise HTTPException(status_code=400, detail="请确认导入：会用文件里的设置覆盖当前同名设置")
    raw = await file.read(1024 * 1024 + 1)
    if not raw:
        raise HTTPException(status_code=400, detail="文件是空的，换一个再试")
    if len(raw) > 1024 * 1024:
        raise HTTPException(status_code=400, detail="设置文件太大（上限 1MB）")
    return restore_settings_bundle(raw)


@router.get("/backup/download")
async def backup_download(request: Request):
    common.require_cap(request, "backup")
    # 大站的备份 JSON 可能有几十 MB：序列化放线程池，别在事件循环上卡全站
    payload = await asyncio.to_thread(build_backup_payload)
    filename = f"myblog-backup-{security.today_str()}.json"
    return Response(
        content=payload,
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/backup")
async def backup_to_telegram(request: Request):
    common.require_cap(request, "backup")
    s = common.get_settings_dict(["tg_bot_token", "tg_chat_id"])
    if not (s["tg_bot_token"] and s["tg_chat_id"]):
        raise HTTPException(status_code=400, detail="请先在设置中绑定 Telegram Bot 与存储会话")
    # 同上：大站备份序列化放线程池
    payload = await asyncio.to_thread(build_backup_payload)
    filename = f"myblog-backup-{security.today_str()}.json"
    client = TelegramClient(s["tg_bot_token"])
    try:
        res = await client.send_document_bytes(s["tg_chat_id"], filename, payload, "application/json",
                                               caption=f"我的博客备份 {security.iso_now()} UTC")
    except TelegramError as e:
        raise HTTPException(status_code=502, detail=f"备份发送失败：{e}") from e
    doc = (res or {}).get("document") or {}
    if doc.get("file_id"):
        common.set_setting("tg_backup_file_id", doc["file_id"])
        common.set_setting("tg_backup_at", security.iso_now())
        common.set_setting("tg_backup_name", filename)
    return {"ok": True, "filename": filename, "bytes": len(payload)}


@router.post("/import")
async def import_backup(request: Request, confirm: int = 0, file: UploadFile = File(...)):
    """从本地上传的 JSON 备份恢复（会先自动快照当前数据库）。"""
    user = common.require_cap(request, "backup")
    if confirm != 1:
        raise HTTPException(status_code=400, detail="请确认导入：这会覆盖当前文章、媒体索引、封禁与统计")
    raw = await file.read(MAX_BACKUP_IMPORT_BYTES + 1)
    if not raw:
        raise HTTPException(status_code=400, detail="文件是空的，换一个再试")
    if len(raw) > MAX_BACKUP_IMPORT_BYTES:
        raise HTTPException(status_code=400, detail=f"备份文件太大（上限 {MAX_BACKUP_IMPORT_MB}MB）")
    # 解析 + 快照 + 整库替换放线程池：64MB 恢复可能要跑几十秒，不能卡住事件循环
    return await asyncio.to_thread(restore_from_bundle, raw, common.has_cap(user, "accounts"))


@router.post("/import/tg")
async def import_from_telegram(request: Request, confirm: int = 0):
    """从 Telegram 拉回「最近一次发送的备份」并恢复。"""
    user = common.require_cap(request, "backup")
    if confirm != 1:
        raise HTTPException(status_code=400, detail="请确认导入：这会覆盖当前文章、媒体索引、封禁与统计")
    s = common.get_settings_dict(["tg_bot_token", "tg_chat_id", "tg_backup_file_id"])
    if not (s["tg_bot_token"] and s["tg_chat_id"]):
        raise HTTPException(status_code=400, detail="请先在设置中绑定 Telegram Bot 与存储会话")
    if not s["tg_backup_file_id"]:
        raise HTTPException(status_code=400, detail="还没有向 TG 发送过备份，先点「发送到 TG」")
    client = TelegramClient(s["tg_bot_token"])
    try:
        info = await client.get_file(s["tg_backup_file_id"])
        try:
            remote_size = int(info.get("file_size") or 0)
        except (TypeError, ValueError):
            remote_size = 0
        if remote_size > MAX_BACKUP_IMPORT_BYTES:
            raise HTTPException(status_code=400, detail=f"Telegram 上的备份文件超过 {MAX_BACKUP_IMPORT_MB}MB，无法导入")
        raw = await client.download_file(info["file_path"])
    except TelegramError as e:
        raise HTTPException(status_code=502, detail=f"从 Telegram 下载备份失败：{e}") from e
    except KeyError:
        raise HTTPException(status_code=502, detail="Telegram 返回的文件信息不完整")
    if len(raw) > MAX_BACKUP_IMPORT_BYTES:
        raise HTTPException(status_code=400, detail=f"Telegram 上的备份文件超过 {MAX_BACKUP_IMPORT_MB}MB，无法导入")
    # 同上：解析 + 恢复放线程池
    return await asyncio.to_thread(restore_from_bundle, raw, common.has_cap(user, "accounts"))


# ---------- 恢复默认设置 ----------
RESET_GROUPS = {
    "appearance": [
        "site_title", "author_name", "author_bio", "author_avatar", "favicon_url", "author_gender", "author_gender_custom",
        "author_frame", "author_frame_css",
        "about_bio", "about_email", "about_website", "about_social",
        "announcement_enabled", "announcement_text",
    ],
    "security": [
        "turnstile_enabled", "turnstile_site_key", "turnstile_secret", "turnstile_login",
        "turnstile_blog_gate", "turnstile_api_guard", "turnstile_login_threshold", "turnstile_pass_minutes",
        "risk_scan_block", "risk_preview_block",
        # 站点防护 / 维护 / 归档 / 日志保留
        "antiscrape_enabled", "maintenance_enabled", "maintenance_message",
        "log_retention_hours", "archive_enabled", "archive_interval_hours",
        "archive_last_at", "archive_last_result", "archive_last_target",
        # 网络出口：恢复默认 = 回到直连、Xray 不再自启（已装的程序不自动删除）
        "tg_proxy_url", "xray_download_url", "xray_autostart",
        # Cloudflare 绑定用的 Token 也属于凭据，恢复默认时一并清掉
        "cf_api_token",
    ],
}


class ResetPayload(BaseModel):
    scope: str = Field(default="appearance")
    confirm: bool = False


@router.post("/settings/reset")
async def reset_settings(payload: ResetPayload, request: Request):
    """恢复默认设置：只清站点配置项，不动管理员账号、文章、媒体与封禁。"""
    common.require_cap(request, "backup")
    scope = (payload.scope or "").strip().lower()
    if scope not in ("appearance", "security", "all"):
        raise HTTPException(status_code=400, detail="scope 只能是 appearance / security / all")
    if not payload.confirm:
        raise HTTPException(status_code=400, detail="请确认恢复默认设置")
    keys = []
    if scope in ("appearance", "all"):
        keys += RESET_GROUPS["appearance"]
    if scope in ("security", "all"):
        keys += RESET_GROUPS["security"]
    with db.connect() as conn:
        conn.execute(
            f"DELETE FROM settings WHERE key IN ({','.join('?' * len(keys))})", keys
        )
        conn.commit()
    common.invalidate_settings_cache()
    turnstile.invalidate_cache()
    site_guard.invalidate_cache()
    return {"ok": True, "scope": scope, "cleared": keys}
