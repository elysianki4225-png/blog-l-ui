"""管理后台 API：Cloudflare 小黄云域名绑定（Token / DNS 记录 / SSL 模式）。

- Token 只存本机，回显打码；所有写操作都要明确点按钮。
- 域名来自「站点与访问」里保存的博客 / 后台域名；每个域名的小黄云开关和
  Zone 级 SSL / Always Use HTTPS 可以不同（同 Zone 冲突会明确返回，不擅自选一个）。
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


class BindHostPayload(BaseModel):
    host: str = Field(default="", max_length=253)
    proxied: bool = True
    ssl_mode: str = Field(default="", max_length=12)
    always_https: Optional[bool] = None


class BindPayload(BaseModel):
    target: str = Field(default="", max_length=253)   # IP 或 CNAME 目标；留空 = 用探测到的公网 IP
    hosts: Optional[list[BindHostPayload]] = None     # 新结构：每个域名自己的小黄云 / Zone 设置
    # 旧版扁平字段：不传 hosts 时仍然可用
    proxied: Optional[bool] = None
    ssl_mode: str = Field(default="", max_length=12)  # 留空 = 不改 Zone 的 SSL 设置
    always_https: Optional[bool] = None


def _token() -> str:
    return (common.get_setting("cf_api_token", "") or "").strip()


def _configured_hosts(cfg: site_config.SiteConfig) -> dict[str, str]:
    return {domain.host: key for key, _label, domain in cfg.domains() if domain.host}


def _zone_conflicts(cfg: site_config.SiteConfig, hosts: list[dict]) -> list[dict]:
    """根据 /cf/status 返回的 Zone，提前告诉界面：同 Zone 的两个域名不能有不同 Zone 设置。"""
    by_zone: dict[str, dict] = {}
    for entry in hosts or []:
        zone = entry.get("zone") or {}
        zone_id = zone.get("id")
        if not zone_id:
            continue
        bucket = by_zone.setdefault(zone_id, {"name": zone.get("name", ""), "hosts": [], "ssl": set(), "always": set()})
        bucket["hosts"].append(entry.get("host", ""))
        key = _configured_hosts(cfg).get(entry.get("host", ""))
        if not key:
            continue
        domain = cfg.domain(key)
        if domain.cf_proxy and domain.cf_ssl_mode:
            bucket["ssl"].add(domain.cf_ssl_mode)
        if domain.cf_proxy and domain.cf_always_https is not None:
            bucket["always"].add(bool(domain.cf_always_https))
    conflicts: list[dict] = []
    for bucket in by_zone.values():
        if len(bucket["hosts"]) < 2:
            continue
        if len(bucket["ssl"]) > 1:
            conflicts.append({
                "zone": bucket["name"], "field": "SSL",
                "detail": f"这两个域名在同一个 Zone（{bucket['name']}）：SSL 只能共用一个档位（当前要求 {' / '.join(sorted(bucket['ssl']))}）。请拆 Zone 或用 Configuration Rules 按域名覆盖。",
            })
        if len(bucket["always"]) > 1:
            conflicts.append({
                "zone": bucket["name"], "field": "Always Use HTTPS",
                "detail": f"这两个域名在同一个 Zone（{bucket['name']}）：Always Use HTTPS 只能共用一个值。请拆 Zone 或用 Configuration Rules 按域名覆盖。",
            })
    return conflicts


def _bind_specs(payload: BindPayload, cfg: site_config.SiteConfig) -> list[dict]:
    configured = _configured_hosts(cfg)
    specs: list[dict] = []
    if payload.hosts is not None:
        for item in payload.hosts:
            host = site_config.clean_host(item.host)
            if host not in configured:
                raise HTTPException(status_code=400,
                                    detail=f"{host or '（空域名）'} 不是「站点与访问」里配置的博客 / 后台域名，不能在这里改它")
            proxied = bool(item.proxied)
            specs.append({
                "host": host,
                "proxied": proxied,
                # 灰云时 Cloudflare 不终止 TLS，Zone 的 SSL / Always HTTPS 不应该被顺手改
                "ssl_mode": ((item.ssl_mode or "").strip().lower() if proxied else ""),
                "always_https": item.always_https if proxied else None,
            })
        return specs
    # 旧客户端：沿用保存的分域设置；如果旧表单明确覆盖了全局值，则覆盖两个域名
    for _key, _label, domain in cfg.domains():
        proxied = payload.proxied if payload.proxied is not None else domain.cf_proxy
        specs.append({
            "host": domain.host,
            "proxied": proxied,
            "ssl_mode": ((payload.ssl_mode or domain.cf_ssl_mode or "").strip().lower() if proxied else ""),
            "always_https": (payload.always_https if payload.always_https is not None else domain.cf_always_https) if proxied else None,
        })
    return specs


@router.get("/cf/status")
async def cf_status(request: Request, key: Optional[str] = None):
    """Cloudflare 状态；key=blog / admin 时只探测指定入口，避免一个域名慢把另一个拖住。"""
    common.require_cap(request, "site")
    cfg = site_config.load()
    all_domains = list(cfg.domains())
    if key:
        if key not in {item[0] for item in all_domains}:
            raise HTTPException(status_code=400, detail="只能检测 blog 或 admin 其中一个入口")
        probe_domains = [item for item in all_domains if item[0] == key]
    else:
        probe_domains = all_domains
    token = _token()
    data = await cloudflare.status([domain.host for _key, _label, domain in probe_domains if domain.host], token)
    data["scope"] = [item[0] for item in probe_domains]
    data["domains"] = [
        {
            "key": k,
            "label": label,
            "host": domain.host,
            "cf_proxy": domain.cf_proxy,
            "tls_mode": domain.tls_mode,
            "cf_ssl_mode": domain.cf_ssl_mode,
            "cf_always_https": domain.cf_always_https,
        }
        for k, label, domain in cfg.domains()
    ]
    data["conflicts"] = _zone_conflicts(cfg, data.get("hosts") or [])
    data["site"] = {
        "blog_host": cfg.blog_host,
        "admin_host": cfg.admin_host,
        "cf_proxy": cfg.blog.cf_proxy,
        "tls_mode": cfg.blog.tls_mode,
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
    """按每个域名自己的设置指向本机并打开 / 关闭小黄云（可选顺手改对应 Zone 的 SSL）。"""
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
    cfg = site_config.load()
    specs = _bind_specs(payload, cfg)
    for spec in specs:
        mode = spec.get("ssl_mode") or ""
        if mode and mode not in cloudflare.SSL_MODES:
            raise HTTPException(status_code=400, detail=f"{spec['host']}：SSL 模式只能是 off / flexible / full / strict")
    try:
        return await cloudflare.bind(specs, token, target)
    except CFError as e:
        raise HTTPException(status_code=400, detail=str(e))
