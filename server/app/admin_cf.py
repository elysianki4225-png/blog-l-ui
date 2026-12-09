"""管理后台 API：Cloudflare 小黄云域名绑定（Token / DNS 记录 / SSL 模式）。

- Token 只存本机，回显打码；所有写操作都要明确点按钮。
- 域名来自「站点与访问」里保存的博客 / 后台域名。
- 只动这两条主机名的 A/AAAA/CNAME 记录，不会碰其它 DNS 记录。
"""
from __future__ import annotations

import ipaddress
from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from . import cloudflare, common, site_config
from .cloudflare import CFError

router = APIRouter()


class TokenPayload(BaseModel):
    token: Optional[str] = Field(default=None, max_length=200)
    verify: bool = True


class BindPayload(BaseModel):
    target: str = Field(default="", max_length=253)   # IP 或 CNAME 目标；留空 = 用探测到的公网 IP
    proxied: bool = True                               # 小黄云开关
    ssl_mode: str = Field(default="", max_length=12)   # 留空 = 不改 Zone 的 SSL 设置
    always_https: Optional[bool] = None


def _token() -> str:
    return (common.get_setting("cf_api_token", "") or "").strip()


def _hosts() -> list[str]:
    cfg = site_config.load()
    return [cfg.blog_host, cfg.admin_host]


@router.get("/cf/status")
async def cf_status(request: Request):
    common.require_cap(request, "site")
    cfg = site_config.load()
    token = _token()
    data = await cloudflare.status([cfg.blog_host, cfg.admin_host], token)
    data["site"] = {
        "blog_host": cfg.blog_host,
        "admin_host": cfg.admin_host,
        "cf_proxy": cfg.cf_proxy,
        "tls_mode": cfg.tls_mode,
    }
    return data


@router.get("/cf/token")
async def cf_token_state(request: Request):
    common.require_cap(request, "site")
    token = _token()
    return {"token_set": bool(token), "token_masked": cloudflare.mask(token)}


@router.put("/cf/token")
async def cf_save_token(payload: TokenPayload, request: Request):
    """保存 Cloudflare API Token；verify=true 时先调 /user/tokens/verify。"""
    common.require_cap(request, "site")
    token = (payload.token or "").strip()
    if token:
        if not token.isascii() or len(token) < 20 or " " in token:
            raise HTTPException(status_code=400, detail="Token 格式看起来不对（Cloudflare API Token 通常是 40 位左右的字母数字和 -_）")
        if payload.verify:
            try:
                info = await cloudflare.verify_token(token)
            except CFError as e:
                raise HTTPException(status_code=400, detail=f"Token 校验失败：{e}")
            if info.get("status") != "active":
                raise HTTPException(status_code=400,
                                    detail="Token 校验没通过（状态：%s）。请确认权限包含 Zone:Read、DNS:Edit，必要时加 Zone Settings:Edit" % info.get("status"))
        common.set_setting("cf_api_token", token)
    else:
        common.set_setting("cf_api_token", "")
    return {"ok": True, "token_set": bool(token), "token_masked": cloudflare.mask(token)}


@router.delete("/cf/token")
async def cf_clear_token(request: Request):
    common.require_cap(request, "site")
    common.set_setting("cf_api_token", "")
    return {"ok": True, "token_set": False}


@router.get("/cf/ip")
async def cf_public_ip(request: Request):
    common.require_cap(request, "site")
    ip = await cloudflare.detect_public_ip()
    return {"ok": bool(ip), "ip": ip,
            "detail": "" if ip else "探测不到公网 IP（服务器可能没有出网）；可以在下面手动填 IP 或 CNAME 目标"}


@router.post("/cf/bind")
async def cf_bind(payload: BindPayload, request: Request):
    """一键把两个域名指向本机并打开小黄云（可顺手把 Zone 的 SSL 设成 Full (strict)）。"""
    common.require_cap(request, "site")
    token = _token()
    if not token:
        raise HTTPException(status_code=400, detail="还没有保存 Cloudflare API Token，先在上面填好并验证")
    target = (payload.target or "").strip()
    if not target:
        target = await cloudflare.detect_public_ip()
        if not target:
            raise HTTPException(status_code=400,
                                detail="探测不到服务器公网 IP；请手动填写 A 记录要指向的 IPv4 / IPv6，或填一个 CNAME 目标")
    try:
        ipaddress.ip_address(target)
    except ValueError:
        import re as _re
        if not _re.match(r"^(?=.{1,253}$)([A-Za-z0-9_]([A-Za-z0-9_-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63}$", target):
            raise HTTPException(status_code=400, detail="目标既不是 IP 也不是域名，请检查")
    try:
        return await cloudflare.bind(_hosts(), token, target,
                                     proxied=payload.proxied,
                                     ssl_mode=(payload.ssl_mode or "").strip().lower(),
                                     always_https=payload.always_https)
    except CFError as e:
        raise HTTPException(status_code=400, detail=str(e))
