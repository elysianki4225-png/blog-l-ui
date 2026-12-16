"""管理后台 API（五）：安全密钥（Passkey / WebAuthn）

  · 手机/电脑：指纹、面容、Windows Hello、USB 安全钥匙都能登录，免输密码
  · 登录页「使用安全密钥登录」：无需先输用户名（discoverable credential）
  · 「保持登录」与密钥登录兼容（勾选则 30 天免登录）
  · 忘记密码但面板仍在登录：设置 → 修改我的密码 →「用安全密钥重置」，不需要旧密码
"""
from pydantic import BaseModel, Field
from fastapi import APIRouter, HTTPException, Request, Response

import asyncio

from . import common, db, passkeys, security
from .shared_limits import SharedWindow
from .passkeys import PasskeyError
from .common import MIN_PASSWORD_LEN
from .admin_core import _audit_login, _set_session_cookie

router = APIRouter()

# 登录页的 passkey begin 是公开接口，每次都会写 challenge；不限制的话，
# 匿名请求可以把 passkey_challenges 表和 SQLite 写放大当成 DoS 入口。
_login_begin_hits = SharedWindow("passkey-begin")
_login_finish_hits = SharedWindow("passkey-finish")
_LOGIN_BEGIN_WINDOW = 60.0
_LOGIN_BEGIN_PER_MINUTE = 30
_LOGIN_FINISH_PER_MINUTE = 30


class RegisterFinishPayload(BaseModel):
    credential: dict
    label: str = Field(default="", max_length=60)


class LoginFinishPayload(BaseModel):
    credential: dict
    remember: bool = False


class PasswordFinishPayload(BaseModel):
    credential: dict
    new_password: str = Field(min_length=MIN_PASSWORD_LEN, max_length=256)


@router.get("/passkeys")
async def list_passkeys(request: Request):
    user = common.require_admin(request)
    return {"items": passkeys.list_credentials(user["id"])}


@router.post("/passkeys/register/begin")
async def register_begin(request: Request):
    user = common.require_admin(request)
    try:
        return passkeys.registration_options(request, user)
    except PasskeyError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/passkeys/register/finish")
async def register_finish(payload: RegisterFinishPayload, request: Request):
    user = common.require_admin(request)
    try:
        return passkeys.registration_finish(request, user, payload.credential, payload.label)
    except PasskeyError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.delete("/passkeys/{cred_id}")
async def delete_passkey(cred_id: int, request: Request):
    user = common.require_admin(request)
    if not passkeys.delete_credential(user["id"], cred_id):
        raise HTTPException(status_code=404, detail="安全密钥不存在")
    return {"ok": True}


@router.post("/passkeys/login/begin")
async def login_begin(request: Request):
    if _login_begin_hits.hit(common.client_ip(request), window=_LOGIN_BEGIN_WINDOW) > _LOGIN_BEGIN_PER_MINUTE:
        raise HTTPException(status_code=429, detail="操作太频繁，请稍后再试")
    try:
        return passkeys.authentication_options(request, None, "login")
    except PasskeyError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/passkeys/login/finish")
async def login_finish(payload: LoginFinishPayload, request: Request, response: Response):
    ip = common.client_ip(request)
    if _login_finish_hits.hit("passkey-finish:" + ip, window=_LOGIN_BEGIN_WINDOW) > _LOGIN_FINISH_PER_MINUTE:
        raise HTTPException(status_code=429, detail="操作太频繁，请稍后再试")
    ua = common.ua_of(request)
    try:
        row = passkeys.authentication_finish(request, payload.credential, "login")
    except PasskeyError as e:
        _audit_login("", ip, ua, False, "安全密钥登录失败")
        raise HTTPException(status_code=400, detail=str(e))
    days = 30 if payload.remember else 7
    with db.connect() as conn:
        token, _ = common.make_session(conn, row["user_id"], ua, days=days, ip=ip)
        conn.commit()
    _audit_login(row["username"], ip, ua, True, "")
    _set_session_cookie(response, token, request, remember=payload.remember)
    return {"ok": True, **common.user_payload({"username": row["username"], "role": row["role"]})}


@router.post("/passkeys/password/begin")
async def password_begin(request: Request):
    user = common.require_admin(request)
    try:
        return passkeys.authentication_options(request, user, "password")
    except PasskeyError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/passkeys/password/finish")
async def password_finish(payload: PasswordFinishPayload, request: Request):
    user = common.require_admin(request)
    try:
        passkeys.authentication_finish(request, payload.credential, "password", user_id=user["id"])
    except PasskeyError as e:
        raise HTTPException(status_code=400, detail=str(e))
    # PBKDF2 很贵：放线程池算，别在事件循环上卡整个后台
    new_hash = await asyncio.to_thread(security.hash_password, payload.new_password)
    # 同名 cookie 可能有多条影子条目：全部当作「当前会话」保留
    keep = {security.session_token_hash(t) for t in common.session_tokens(request)}
    with db.connect() as conn:
        conn.execute(
            "UPDATE admin_users SET password_hash = ? WHERE id = ?",
            (new_hash, user["id"]),
        )
        # 作废其他设备的会话，当前会话保留（与“修改我的密码”一致）
        marks = ",".join("?" for _ in keep) or "''"
        conn.execute(
            f"DELETE FROM sessions WHERE user_id = ? AND token_hash NOT IN ({marks})",
            [user["id"], *sorted(keep)],
        )
        conn.commit()
    return {"ok": True}
