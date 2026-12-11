"""管理后台 API（五）：安全密钥（Passkey / WebAuthn）

  · 手机/电脑：指纹、面容、Windows Hello、USB 安全钥匙都能登录，免输密码
  · 登录页「使用安全密钥登录」：无需先输用户名（discoverable credential）
  · 「保持登录」与密钥登录兼容（勾选则 30 天免登录）
  · 忘记密码但面板仍在登录：设置 → 修改我的密码 →「用安全密钥重置」，不需要旧密码
"""
from pydantic import BaseModel, Field
from fastapi import APIRouter, HTTPException, Request, Response

from . import common, db, passkeys, security
from .passkeys import PasskeyError
from .common import COOKIE_NAME, MIN_PASSWORD_LEN
from .admin_core import _set_session_cookie

router = APIRouter()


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
    try:
        return passkeys.authentication_options(request, None, "login")
    except PasskeyError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/passkeys/login/finish")
async def login_finish(payload: LoginFinishPayload, request: Request, response: Response):
    try:
        row = passkeys.authentication_finish(request, payload.credential, "login")
    except PasskeyError as e:
        raise HTTPException(status_code=400, detail=str(e))
    days = 30 if payload.remember else 7
    with db.connect() as conn:
        token, _ = common.make_session(conn, row["user_id"], common.ua_of(request), days=days)
        conn.commit()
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
    with db.connect() as conn:
        conn.execute(
            "UPDATE admin_users SET password_hash = ? WHERE id = ?",
            (security.hash_password(payload.new_password), user["id"]),
        )
        # 作废其他设备的会话，当前会话保留（与“修改我的密码”一致）
        token = request.cookies.get(COOKIE_NAME, "")
        th = security.session_token_hash(token) if token else ""
        conn.execute("DELETE FROM sessions WHERE user_id = ? AND token_hash != ?", (user["id"], th))
        conn.commit()
    return {"ok": True}
