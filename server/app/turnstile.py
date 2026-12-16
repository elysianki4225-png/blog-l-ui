"""Cloudflare Turnstile：可选的人机验证（不是 reCAPTCHA，国内可直连）

三个开关，都要求先配好 Site Key / Secret Key：
1) 后台登录保护：同一 IP 登录失败累计到阈值后，登录必须过验证码；
2) 博客入口验证：没通过验证的访客拿不到文章接口数据（Cookie 签名，默认 120 分钟免验）；
3) 接口高频挑战：同一 IP 每分钟刷公开接口超过阈值且没通过验证 → 要求验证。

安全原则：默认全关；一旦开启但缺少 Site/Secret Key，按 fail-closed 返回
503 并提示配置不完整，而不是悄悄跳过验证。Cloudflare 连不上时仍给出可读
错误，不会把验证失败伪装成通过。
"""
from __future__ import annotations

import hashlib
import hmac
import html as html_lib
import json
import time
from pathlib import Path

import httpx
from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field

from . import common
from .shared_limits import SharedWindow
from .config import get_secret_key

router = APIRouter()

VERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
GATE_FILE = Path(__file__).resolve().parent.parent / "static" / "blog" / "gate.html"
COOKIE_PREFIX = "myblog_ts_"
COOKIE_BLOG = COOKIE_PREFIX + "blog"
DEFAULT_PASS_MINUTES = 120
DEFAULT_LOGIN_THRESHOLD = 3
DEFAULT_API_PER_MINUTE = 40


def _settings() -> dict:
    return common.get_settings_dict([
        "turnstile_enabled", "turnstile_site_key", "turnstile_secret",
        "turnstile_login", "turnstile_login_threshold",
        "turnstile_blog_gate", "turnstile_api_guard", "turnstile_pass_minutes",
    ])


def _int(value: str, default: int, lo: int, hi: int) -> int:
    try:
        n = int(str(value).strip())
    except Exception:
        return default
    return max(lo, min(hi, n))


def keys_configured() -> bool:
    s = _settings()
    return bool((s["turnstile_site_key"] or "").strip() and (s["turnstile_secret"] or "").strip())


_cfg_cache = {"ts": 0.0, "cfg": None}


def invalidate_cache() -> None:
    _cfg_cache["ts"] = 0.0
    _cfg_cache["cfg"] = None


def config() -> dict:
    """给前端用的公开配置（绝不包含 Secret Key）。5 秒缓存，避免每个请求都查库。"""
    now = time.time()
    if _cfg_cache["cfg"] is not None and now - _cfg_cache["ts"] < 5:
        return _cfg_cache["cfg"]
    s = _settings()
    site_key = (s["turnstile_site_key"] or "").strip()
    configured = bool(site_key and (s["turnstile_secret"] or "").strip())
    # enabled 表示「管理员明确开启」；是否可执行还要看 configured。
    # 开启但没配置密钥时必须 fail-closed，不能因为缺 key 就悄悄放行。
    enabled = s["turnstile_enabled"] == "1"
    cfg = {
        "enabled": enabled,
        "requested": enabled,
        "configured": configured,
        "site_key": site_key,
        "blog_gate": enabled and s["turnstile_blog_gate"] == "1",
        "api_guard": enabled and s["turnstile_api_guard"] == "1",
        "login": enabled and s["turnstile_login"] == "1",
        "login_threshold": _int(s["turnstile_login_threshold"], DEFAULT_LOGIN_THRESHOLD, 1, 20),
        "pass_minutes": _int(s["turnstile_pass_minutes"], DEFAULT_PASS_MINUTES, 5, 1440),
    }
    _cfg_cache["cfg"] = cfg
    _cfg_cache["ts"] = now
    return cfg


# ---------- 通过验证后的签名 Cookie ----------
def _sig(exp: int) -> str:
    msg = f"turnstile|{exp}".encode("utf-8")
    return hmac.new(get_secret_key().encode("utf-8"), msg, hashlib.sha256).hexdigest()[:32]


def issue_pass(minutes: int) -> str:
    exp = int(time.time()) + max(1, minutes) * 60
    return f"{exp}.{_sig(exp)}"


def pass_valid(token: str) -> bool:
    try:
        exp_s, sig = (token or "").split(".", 1)
        exp = int(exp_s)
    except Exception:
        return False
    if exp < time.time():
        return False
    return hmac.compare_digest(sig, _sig(exp))


def has_blog_pass(request: Request) -> bool:
    return pass_valid(request.cookies.get(COOKIE_BLOG, ""))


def cookie_value(cookie_header: str, name: str) -> str:
    for part in (cookie_header or "").split(";"):
        key, _, value = part.strip().partition("=")
        if key == name:
            return value
    return ""


def has_blog_pass_cookie(cookie_header: str) -> bool:
    """ASGI 中间件里用：直接从 Cookie 头解析，不依赖 Request 对象。"""
    return pass_valid(cookie_value(cookie_header, COOKIE_BLOG))


# ---------- 服务端校验 ----------
async def verify_token(token: str, ip: str = "") -> tuple[bool, str]:
    secret = (_settings()["turnstile_secret"] or "").strip()
    if not secret:
        return False, "还没配置 Turnstile Secret Key"
    token = (token or "").strip()
    if not token:
        return False, "请先完成人机验证"
    if len(token) > 2048:
        return False, "验证凭据异常"
    data = {"secret": secret, "response": token}
    if ip:
        data["remoteip"] = ip
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.post(VERIFY_URL, data=data)
            payload = resp.json()
    except Exception:
        return False, "连不上 Cloudflare 校验服务，请稍后再试"
    if not isinstance(payload, dict):
        return False, "校验服务返回异常，请稍后再试"
    # Siteverify's schema defines success as a JSON boolean. Do not treat any
    # truthy malformed value (for example the string "false") as verification.
    if payload.get("success") is True:
        return True, ""
    codes = payload.get("error-codes")
    if not isinstance(codes, (list, tuple, set)):
        codes = []
    if "timeout-or-duplicate" in codes:
        return False, "验证已过期，请重新验证"
    if "invalid-input-secret" in codes:
        return False, "Secret Key 无效，请检查后台设置"
    return False, "人机验证未通过，请重试"


# ---------- 接口高频挑战 ----------
# 用 SQLite 固定窗口，多 worker 时共享同一份计数。
_api_hits = SharedWindow()
_verify_hits = SharedWindow()
_VERIFY_WINDOW = 60.0
_VERIFY_PER_MINUTE = 20


def api_rate_exceeded(ip: str, limit: int, window: float = 60.0) -> bool:
    try:
        return _api_hits.hit(ip, window=window) > limit
    except Exception:
        # 计数库异常时不要因为辅助限流把公开接口打成 500；入口验证仍然生效。
        import logging
        logging.getLogger("myblog").warning("Turnstile 接口限流计数失败，本次跳过", exc_info=True)
        return False


def render_gate(site_key: str, site_name: str, next_url: str) -> str:
    """渲染「正在进行安全验证」整页（和 Cloudflare 那样的拦截页体验）。"""
    template = GATE_FILE.read_text(encoding="utf-8")
    # JSON is embedded in a raw-text <script>; escape '<' before HTML parsing so
    # mixed-case </script> sequences in the request path/query cannot terminate it.
    safe_next = json.dumps(next_url, ensure_ascii=False).replace("<", "\\u003c")
    safe_key = json.dumps(site_key or "", ensure_ascii=False).replace("<", "\\u003c")
    return (
        template
        .replace("__SITE_NAME__", html_lib.escape(site_name or "我的博客"))
        .replace("__SITE_KEY__", safe_key)
        .replace("__NEXT_URL__", safe_next)
    )


def gate_body(site_key: str = "") -> dict:
    return {
        "detail": "请先完成人机验证",
        "turnstile_required": True,
        "site_key": site_key,
    }


# ---------- 路由 ----------
class VerifyPayload(BaseModel):
    token: str = Field(default="", max_length=2048)
    purpose: str = Field(default="blog", max_length=16)


@router.get("/api/turnstile/config")
async def public_config(request: Request):
    cfg = config()
    return {
        "enabled": cfg["enabled"],
        "configured": cfg["configured"],
        "site_key": cfg["site_key"],
        "blog_gate": cfg["blog_gate"],
        "pass_minutes": cfg["pass_minutes"],
        "verified": has_blog_pass(request),
    }


def _cookie_secure(request: Request) -> bool:
    """按浏览器实际访问的协议决定 Secure 属性。

    和后台登录 Cookie 一样：配置里是 https、但这次实际走 HTTP（证书签发失败、
    反代异常、临时用 IP 访问）时，如果仍写 Secure，浏览器会丢掉这张通行证，
    验证通过后又被拦回验证页，形成死循环。
    """
    origin = (request.headers.get("origin") or request.headers.get("referer") or "").lower()
    if origin.startswith("http"):
        return origin.startswith("https://")
    proto = (request.headers.get("x-forwarded-proto") or "").lower()
    if proto:
        return proto == "https"
    if request.url.scheme:
        return request.url.scheme == "https"
    return common.session_cookie_secure()


@router.post("/api/turnstile/verify")
async def do_verify(payload: VerifyPayload, request: Request, response: Response):
    cfg = config()
    if not cfg["enabled"]:
        return {"ok": True, "skipped": True}
    ip = common.client_ip(request)
    if _verify_hits.hit(ip, window=_VERIFY_WINDOW) > _VERIFY_PER_MINUTE:
        raise HTTPException(status_code=429, detail="验证请求太频繁，请稍后再试")
    ok, err = await verify_token(payload.token, ip)
    if not ok:
        raise HTTPException(status_code=403, detail=err)
    minutes = cfg["pass_minutes"]
    response.set_cookie(
        COOKIE_BLOG, issue_pass(minutes),
        max_age=minutes * 60, httponly=True, samesite="lax",
        secure=_cookie_secure(request), path="/",
    )
    return {"ok": True, "pass_minutes": minutes}
