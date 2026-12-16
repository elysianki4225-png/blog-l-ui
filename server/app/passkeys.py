"""安全密钥（Passkey / WebAuthn）：注册 / 免密登录 / 用密钥重置密码。

设计要点：
  · 手机、电脑都能用：平台认证器（指纹 / 面容 / Windows Hello）+ 跨平台 USB 安全钥匙都支持；
    登录凭据用 discoverable credential（注册时 resident_key=REQUIRED），登录页无需先输用户名；
  · 服务器只存公钥与签名计数器，无法反推私钥；
  · challenge 单次使用、5 分钟过期（challenge 表里存 base64url，取用即删）；
  · rp_id / origin 从请求自身推导（浏览器发的 Origin 一定能如实反映地址栏协议），
    不依赖反代配置，nip.io / 自定义域名 / HTTP 本机开发都能工作；
  · sign_count 回滚检测：webauthn 验证器会拒绝非零计数器不递增的断言；始终返回 0 的同步凭据仍兼容。
"""
from typing import Optional
import json
import sqlite3
from urllib.parse import urlsplit

from fastapi import Request
from webauthn import (
    generate_registration_options,
    generate_authentication_options,
    verify_registration_response,
    verify_authentication_response,
)
from webauthn.helpers import options_to_json, base64url_to_bytes, bytes_to_base64url
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from . import db, security
from .config import CONFIG

CHALLENGE_TTL_MINUTES = 5
# 未认证的 /passkeys/login/begin 每次都会写一行 challenge。除了路由层的
# 单 IP 限流，这里再给表一个硬上限，避免分布式来源把 SQLite 写成无限增长。
MAX_PENDING_CHALLENGES = 5000


class PasskeyError(Exception):
    """业务错误（challenge 失效 / 验证失败 / 未注册）— 路由层统一转 400/401"""


# ---------- 请求上下文：rp_id / origin ----------
def request_context(request: Request) -> tuple[str, str]:
    """返回 (rp_id, origin)，并严格解析浏览器 Origin 和 Host authority。

    浏览器发来的 Origin 优先（它如实反映地址栏协议）。没有 Origin 时只信
    Host + 部署配置，**不再读 X-Forwarded-Proto**：该头可被前置代理/直连
    请求影响，应该由部署配置决定对外协议。本机开发保留 request.url.scheme。
    """
    host_header = (request.headers.get("host") or "localhost").strip()
    try:
        host_parts = urlsplit("//" + host_header)
        host = (host_parts.hostname or "").lower().rstrip(".")
        host_port = host_parts.port
        if host_port == 0:
            raise ValueError("invalid Host port")
        if (not host or host_parts.username or host_parts.password or host_parts.path
                or host_parts.query or host_parts.fragment):
            raise ValueError("invalid Host")
    except (TypeError, ValueError) as e:
        raise PasskeyError("请求域名无效，无法验证安全密钥") from e

    origin = (request.headers.get("origin") or "").strip()
    if origin:
        try:
            parts = urlsplit(origin)
            scheme = parts.scheme.lower()
            origin_host = (parts.hostname or "").lower().rstrip(".")
            origin_port = parts.port
            host_effective_port = host_port
            if origin_port == 0 or host_effective_port == 0:
                raise ValueError("invalid port")
            origin_port = origin_port if origin_port is not None else (443 if scheme == "https" else 80)
            host_effective_port = host_effective_port if host_effective_port is not None else (443 if scheme == "https" else 80)
            if (scheme in ("http", "https") and origin_host == host
                    and origin_port == host_effective_port and not parts.username
                    and not parts.password and not parts.path and not parts.query and not parts.fragment):
                return host, f"{scheme}://{parts.netloc}"
        except (TypeError, ValueError):
            pass

    if host in ("localhost", "127.0.0.1", "::1"):
        proto = (request.url.scheme or "http").lower()
    else:
        proto = "https" if CONFIG.get("https", True) else "http"
    authority = f"[{host}]" if ":" in host else host
    if host_port is not None:
        authority += f":{host_port}"
    return host, f"{proto}://{authority}"


# ---------- challenge 存储 ----------
def _store_challenge(conn, challenge: bytes, purpose: str, user_id: Optional[int]) -> None:
    now = security.iso_now()
    conn.execute("DELETE FROM passkey_challenges WHERE expires_at < ?", (now,))
    # 只保留最新的 N 个未过期 challenge；正常登录同时不会有这么多，
    # 这样即使攻击者换 IP 刷 begin，磁盘占用也有上界。
    conn.execute(
        "DELETE FROM passkey_challenges WHERE rowid NOT IN "
        "(SELECT rowid FROM passkey_challenges ORDER BY rowid DESC LIMIT ?)",
        (MAX_PENDING_CHALLENGES,),
    )
    conn.execute(
        "INSERT OR REPLACE INTO passkey_challenges(challenge, purpose, user_id, expires_at) VALUES (?, ?, ?, ?)",
        (bytes_to_base64url(challenge), purpose, user_id, security.iso_in(minutes=CHALLENGE_TTL_MINUTES)),
    )


def _consume_challenge(conn, challenge: bytes, purpose: str, user_id: Optional[int]) -> None:
    key = bytes_to_base64url(challenge)
    # SELECT followed by DELETE without a write lock lets two concurrent requests both
    # read the same row before either deletes it. Serialize the read/delete pair so the
    # challenge is genuinely single-use, including simultaneous assertion replays.
    conn.execute("BEGIN IMMEDIATE")
    row = conn.execute(
        "SELECT purpose, user_id, expires_at FROM passkey_challenges WHERE challenge = ?", (key,)
    ).fetchone()
    if row is not None:
        conn.execute("DELETE FROM passkey_challenges WHERE challenge = ?", (key,))
        # Consume before credential validation; a validation exception rolls back the
        # surrounding transaction, so this must commit or failed attempts restore it.
        conn.commit()
    else:
        conn.rollback()
        raise PasskeyError("挑战已失效或已被使用，请重新操作")
    if row["purpose"] != purpose:
        raise PasskeyError("挑战类型不匹配，请重新操作")
    if row["expires_at"] < security.iso_now():
        raise PasskeyError("挑战已过期，请重新操作")
    if purpose != "login" and row["user_id"] != user_id:
        raise PasskeyError("挑战与账号不匹配，请重新操作")


def client_challenge(credential: dict) -> bytes:
    """从客户端凭据里解析 clientDataJSON.challenge（验证前先用它定位服务端挑战）。"""
    try:
        raw = credential["response"]["clientDataJSON"]
        data = json.loads(base64url_to_bytes(raw))
        return base64url_to_bytes(data["challenge"])
    except Exception as e:
        raise PasskeyError("客户端返回的凭据格式无法解析") from e


# ---------- 注册 ----------
def registration_options(request: Request, user: dict) -> dict:
    rp_id, _origin = request_context(request)
    with db.connect() as conn:
        existing = conn.execute(
            "SELECT credential_id FROM passkey_credentials WHERE user_id = ?", (user["id"],)
        ).fetchall()
        exclude = [
            PublicKeyCredentialDescriptor(id=base64url_to_bytes(r["credential_id"]))
            for r in existing
        ]
        options = generate_registration_options(
            rp_id=rp_id,
            rp_name="我的博客 · 管理后台",
            user_name=user["username"],
            user_id=str(user["id"]).encode("utf-8"),
            user_display_name=user["username"],
            authenticator_selection=AuthenticatorSelectionCriteria(
                resident_key=ResidentKeyRequirement.REQUIRED,
                require_resident_key=True,
                user_verification=UserVerificationRequirement.PREFERRED,
            ),
            exclude_credentials=exclude or None,
        )
        _store_challenge(conn, options.challenge, "register", user["id"])
        conn.commit()
    return json.loads(options_to_json(options))


def registration_finish(request: Request, user: dict, credential: dict, label: str) -> dict:
    rp_id, origin = request_context(request)
    challenge = client_challenge(credential)
    with db.connect() as conn:
        _consume_challenge(conn, challenge, "register", user["id"])
        try:
            verified = verify_registration_response(
                credential=credential,
                expected_challenge=challenge,
                expected_rp_id=rp_id,
                expected_origin=origin,
                require_user_presence=True,
                require_user_verification=False,
            )
        except Exception as e:
            raise PasskeyError(f"安全密钥验证失败：{e}") from e
        credential_id_b64 = bytes_to_base64url(verified.credential_id)
        label = (label or "").strip()[:60] or "我的密钥"
        raw_transports = credential.get("response", {}).get("transports")
        transports = (
            [str(t)[:32] for t in raw_transports[:8] if isinstance(t, str) and t.strip()]
            if isinstance(raw_transports, list) else []
        )
        exists = conn.execute(
            "SELECT id FROM passkey_credentials WHERE credential_id = ?", (credential_id_b64,)
        ).fetchone()
        if exists:
            raise PasskeyError("该安全密钥已注册过")
        cur = conn.execute(
            "INSERT INTO passkey_credentials(user_id, credential_id, public_key, sign_count, transports, label, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (user["id"], credential_id_b64, bytes(verified.credential_public_key),
             int(verified.sign_count or 0), json.dumps(transports), label, security.iso_now()),
        )
        conn.commit()
        return {"ok": True, "id": cur.lastrowid, "label": label}


# ---------- 认证（登录 / 重置密码） ----------
def authentication_options(request: Request, user: Optional[dict], purpose: str) -> dict:
    rp_id, _origin = request_context(request)
    allow = None
    with db.connect() as conn:
        if user is not None:
            rows = conn.execute(
                "SELECT credential_id, transports FROM passkey_credentials WHERE user_id = ?",
                (user["id"],),
            ).fetchall()
            allow = []
            for r in rows:
                try:
                    desc = PublicKeyCredentialDescriptor(id=base64url_to_bytes(r["credential_id"]))
                    allow.append(desc)
                except Exception:
                    continue
            if not allow:
                raise PasskeyError("尚未注册安全密钥，请先在设置里添加")
        options = generate_authentication_options(
            rp_id=rp_id,
            allow_credentials=allow,  # None = discoverable：手机/电脑本地列出密钥，无需先输用户名
            user_verification=UserVerificationRequirement.PREFERRED,
        )
        _store_challenge(conn, options.challenge, purpose, user["id"] if user else None)
        conn.commit()
    return json.loads(options_to_json(options))


def authentication_finish(request: Request, credential: dict, purpose: str,
                          user_id: Optional[int] = None) -> sqlite3.Row:
    rp_id, origin = request_context(request)
    challenge = client_challenge(credential)
    cred_id_b64 = credential.get("id")
    if not isinstance(cred_id_b64, str) or not cred_id_b64 or len(cred_id_b64) > 2048:
        raise PasskeyError("缺少或无效的凭据 id")
    with db.connect() as conn:
        _consume_challenge(conn, challenge, purpose, user_id if purpose != "login" else None)
        row = conn.execute(
            "SELECT c.id, c.user_id, c.credential_id, c.public_key, c.sign_count, u.username, u.role, u.disabled "
            "FROM passkey_credentials c JOIN admin_users u ON u.id = c.user_id "
            "WHERE c.credential_id = ?",
            (cred_id_b64,),
        ).fetchone()
        if row is None:
            raise PasskeyError("未找到该安全密钥（可能已被删除）")
        if purpose != "login" and row["user_id"] != user_id:
            raise PasskeyError("安全密钥与账号不匹配")
        if row["disabled"]:
            raise PasskeyError("该账号已被禁用")
        try:
            verified = verify_authentication_response(
                credential=credential,
                expected_challenge=challenge,
                expected_rp_id=rp_id,
                expected_origin=origin,
                credential_public_key=bytes(row["public_key"]),
                credential_current_sign_count=int(row["sign_count"] or 0),
                require_user_verification=False,
            )
        except Exception as e:
            raise PasskeyError(f"安全密钥验证失败：{e}") from e
        new_count = int(verified.new_sign_count or 0)
        # Concurrent valid assertions may finish out of order. Keep the stored
        # authenticator counter monotonic in SQLite rather than allowing a slower
        # request to overwrite a newer counter it read before verification.
        conn.execute(
            "UPDATE passkey_credentials SET sign_count = MAX(sign_count, ?), last_used_at = ? WHERE id = ?",
            (new_count, security.iso_now(), row["id"]),
        )
        conn.commit()
        return row


def list_credentials(user_id: int) -> list[dict]:
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT id, label, transports, created_at, last_used_at FROM passkey_credentials WHERE user_id = ? ORDER BY id",
            (user_id,),
        ).fetchall()
    out = []
    for r in rows:
        try:
            transports = json.loads(r["transports"] or "[]")
        except Exception:
            transports = []
        out.append({
            "id": r["id"],
            "label": r["label"],
            "transports": transports,
            "created_at": r["created_at"],
            "last_used_at": r["last_used_at"],
        })
    return out


def delete_credential(user_id: int, cred_row_id: int) -> bool:
    with db.connect() as conn:
        cur = conn.execute(
            "DELETE FROM passkey_credentials WHERE id = ? AND user_id = ?",
            (cred_row_id, user_id),
        )
        conn.commit()
        return cur.rowcount > 0
