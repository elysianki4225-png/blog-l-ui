"""公共助手：设置读写、客户端真实 IP、管理员会话鉴权"""
import json
from datetime import datetime, timezone

from fastapi import HTTPException, Request

from . import db, security
from .config import DEV_MODE

COOKIE_NAME = "myblog_session"
MIN_PASSWORD_LEN = 8


def get_setting(key: str, default: str = "") -> str:
    with db.connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    if row is None or row["value"] is None:
        return default
    return row["value"]


def set_setting(key: str, value: str) -> None:
    now = security.iso_now()
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO settings(key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (key, str(value), now),
        )
        conn.commit()


def get_settings_dict(keys: list[str]) -> dict:
    with db.connect() as conn:
        rows = conn.execute(
            f"SELECT key, value FROM settings WHERE key IN ({','.join('?' * len(keys))})", keys
        ).fetchall()
    found = {r["key"]: r["value"] for r in rows}
    return {k: found.get(k, "") for k in keys}


def setup_done() -> bool:
    return get_setting("setup_done", "0") == "1"


def client_ip(request: Request) -> str:
    """Caddy 在本机 127.0.0.1 反代，取 X-Forwarded-For 最后一段为真实访客 IP（防伪造）。

    套了 Cloudflare 小黄云时，Caddyfile 里配了 trusted_proxies（CF 官方 IP 段）+
    client_ip_headers CF-Connecting-IP，Caddy 会据此还原访客 IP 再写进 XFF，
    所以这里取的末段仍然是真实访客，而不是 CF 边缘节点。
    """
    peer = request.client.host if request.client else ""
    if peer in ("127.0.0.1", "::1"):
        xff = request.headers.get("x-forwarded-for", "")
        if xff:
            candidate = xff.split(",")[-1].strip()
            if candidate:
                return candidate
    return peer or "0.0.0.0"


def ua_of(request: Request, limit: int = 200) -> str:
    return (request.headers.get("user-agent") or "")[:limit]


def session_cookie_secure() -> bool:
    from .config import CONFIG
    return (CONFIG.get("https") and not DEV_MODE)


def make_session(conn, user_id: int, ua: str, days: int = 7) -> tuple[str, str]:
    token, token_hash = security.new_session_token()
    conn.execute(
        "INSERT INTO sessions(token_hash, user_id, created_at, expires_at, ua) VALUES (?, ?, ?, ?, ?)",
        (token_hash, user_id, security.iso_now(), security.iso_in(days=days), ua[:200]),
    )
    return token, token_hash


def current_admin(request: Request) -> dict:
    token = request.cookies.get(COOKIE_NAME, "")
    if not token:
        raise HTTPException(status_code=401, detail="未登录")
    th = security.session_token_hash(token)
    with db.connect() as conn:
        row = conn.execute(
            "SELECT s.expires_at, u.id, u.username, u.role, u.disabled "
            "FROM sessions s JOIN admin_users u ON u.id = s.user_id WHERE s.token_hash = ?",
            (th,),
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=401, detail="会话不存在，请重新登录")
    if row["disabled"]:
        raise HTTPException(status_code=403, detail="该账号已被禁用")
    exp = datetime.strptime(row["expires_at"], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
    if exp < datetime.now(timezone.utc):
        with db.connect() as conn:
            conn.execute("DELETE FROM sessions WHERE token_hash = ?", (th,))
            conn.commit()
        raise HTTPException(status_code=401, detail="会话已过期，请重新登录")
    return {"id": row["id"], "username": row["username"], "role": row["role"]}


def require_admin(request: Request) -> dict:
    user = current_admin(request)
    if user["role"] not in ("admin", "editor"):
        raise HTTPException(status_code=403, detail="权限不足")
    return user


def require_full_admin(request: Request) -> dict:
    user = current_admin(request)
    if user["role"] != "admin":
        raise HTTPException(status_code=403, detail="该操作需要完整管理员权限")
    return user


def mask_token(token: str) -> str:
    token = (token or "").strip()
    if len(token) <= 10:
        return "已设置" if token else ""
    return token[:6] + "…" + token[-4:]
