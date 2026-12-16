"""管理后台 API：站点与访问（域名 / 端口 / TLS 四模式 / Cloudflare 小黄云 / 连通性测试）"""
from __future__ import annotations

import asyncio
import ipaddress
import socket
import ssl
import time
from typing import Optional

import httpx
from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field

from . import archive_sync, common, frontend_export, site_config

router = APIRouter()


class DomainPayload(BaseModel):
    host: str = Field(default="", max_length=253)
    http_port: int = Field(default=80, ge=1, le=65535)
    https_port: int = Field(default=443, ge=1, le=65535)
    tls_mode: str = Field(default="auto", max_length=12)
    cf_proxy: bool = False
    cf_ssl_mode: str = Field(default="", max_length=12)
    cf_always_https: Optional[bool] = None


class SitePayload(BaseModel):
    """Current nested shape; legacy flat fields remain accepted for cached clients."""
    blog: Optional[DomainPayload] = None
    admin: Optional[DomainPayload] = None
    app_port: Optional[int] = Field(default=None, ge=1, le=65535)
    le_email: Optional[str] = Field(default=None, max_length=120)
    blog_host: Optional[str] = Field(default=None, max_length=253)
    admin_host: Optional[str] = Field(default=None, max_length=253)
    http_port: Optional[int] = Field(default=None, ge=1, le=65535)
    https_port: Optional[int] = Field(default=None, ge=1, le=65535)
    tls_mode: Optional[str] = Field(default=None, max_length=12)
    cf_proxy: Optional[bool] = None


def _domain_from(payload: DomainPayload) -> site_config.DomainConfig:
    domain = site_config.DomainConfig(
        host=site_config.clean_host(payload.host),
        http_port=payload.http_port,
        https_port=payload.https_port,
        tls_mode=(payload.tls_mode or "").strip().lower(),
        cf_proxy=bool(payload.cf_proxy),
        cf_ssl_mode=(payload.cf_ssl_mode or "").strip().lower(),
        cf_always_https=payload.cf_always_https,
    )
    return domain


def _legacy_domain(base: site_config.DomainConfig, payload: SitePayload, host: Optional[str]) -> site_config.DomainConfig:
    """Keep prior per-domain values when an older client omits them."""
    return site_config.DomainConfig(
        host=site_config.clean_host(host if host is not None else base.host),
        http_port=payload.http_port if payload.http_port is not None else base.http_port,
        https_port=payload.https_port if payload.https_port is not None else base.https_port,
        tls_mode=((payload.tls_mode if payload.tls_mode is not None else base.tls_mode) or "").strip().lower(),
        cf_proxy=bool(payload.cf_proxy) if payload.cf_proxy is not None else base.cf_proxy,
        cf_ssl_mode=base.cf_ssl_mode,
        cf_always_https=base.cf_always_https,
    )


def _from_payload(payload: SitePayload) -> site_config.SiteConfig:
    base = site_config.load()
    blog = _domain_from(payload.blog) if payload.blog is not None else _legacy_domain(base.blog, payload, payload.blog_host)
    admin = _domain_from(payload.admin) if payload.admin is not None else _legacy_domain(base.admin, payload, payload.admin_host)
    return site_config.SiteConfig(
        blog=blog,
        admin=admin,
        app_port=payload.app_port if payload.app_port is not None else base.app_port,
        le_email=(payload.le_email if payload.le_email is not None else base.le_email).strip(),
    )


@router.get("/site")
async def get_site(request: Request):
    common.require_cap(request, "site")
    return site_config.snapshot()


@router.get("/site/caddyfile")
async def get_caddyfile(request: Request):
    common.require_cap(request, "site")
    cfg = site_config.load()
    return Response(
        content=site_config.build_caddyfile(cfg),
        media_type="text/plain; charset=utf-8",
        headers={"Cache-Control": "no-store"},
    )


@router.put("/site")
async def put_site(payload: SitePayload, request: Request):
    admin = common.require_cap(request, "site")
    cfg = _from_payload(payload)
    errors = site_config.validate(cfg)
    if errors:
        raise HTTPException(status_code=400, detail="；".join(errors))
    site_config.save(cfg)
    helper = site_config.helper_installed()
    if helper:
        site_config.request_apply(admin.get("username", "admin"))
    return {
        "ok": True,
        "saved": True,
        "helper_installed": helper,
        "applied": False,
        "detail": "已保存，root 助手会在几秒内应用并重启 Caddy 配置" if helper
        else "已保存为待应用配置。还没安装 root 助手：请在服务器执行 sudo bash <安装目录>/scripts/site_apply.sh 立即应用（重跑一次 install.sh 可自动安装助手，以后就能在面板一键应用）",
        "site": site_config.snapshot(),
    }


class OriginCertPayload(BaseModel):
    cert: str = Field(default="", max_length=64 * 1024)
    key: str = Field(default="", max_length=32 * 1024)


@router.get("/site/origin-cert")
async def get_origin_cert(request: Request):
    common.require_cap(request, "site")
    return site_config.origin_cert_info()


@router.post("/site/origin-cert")
async def save_origin_cert(payload: OriginCertPayload, request: Request):
    """粘贴 Cloudflare Origin CA 证书 + 私钥（PEM），校验配对后落盘给 Caddy 用。"""
    common.require_cap(request, "site")
    try:
        info = site_config.save_origin_cert(payload.cert, payload.key)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    cfg = site_config.load()
    return {"ok": True, "cert": info, "warnings": site_config.warnings(cfg)}


@router.delete("/site/origin-cert")
async def delete_origin_cert(request: Request):
    common.require_cap(request, "site")
    site_config.clear_origin_cert()
    cfg = site_config.load()
    detail = ""
    origin_domains = [label for _key, label, domain in cfg.domains() if domain.tls_mode == "origin"]
    if origin_domains:
        detail = "当前 " + "、".join(origin_domains) + " 还是「④ 源站证书」：重新上传证书，或换成别的模式后再保存并应用，否则应用会被拦下（旧配置仍然生效）"
    return {"ok": True, "cert": site_config.origin_cert_info(), "detail": detail}


@router.post("/site/apply")
async def apply_site(request: Request):
    admin = common.require_cap(request, "site")
    cfg = site_config.load()
    errors = site_config.validate(cfg)
    if errors:
        raise HTTPException(status_code=400, detail="；".join(errors))
    if not site_config.helper_installed():
        raise HTTPException(
            status_code=409,
            detail="还没安装 root 助手（重跑 install.sh，或在服务器执行 sudo bash <安装目录>/scripts/site_apply.sh）",
        )
    site_config.request_apply(admin.get("username", "admin"))
    return {"ok": True, "detail": "已提交应用，几秒后刷新状态"}


# ---------- 连通性测试 ----------
def _fmt_addr(infos) -> str:
    addrs = []
    for info in infos:
        addr = info[4][0]
        if addr not in addrs:
            addrs.append(addr)
    return " / ".join(addrs[:4])


async def _check_dns(host: str) -> dict:
    loop = asyncio.get_running_loop()
    try:
        infos = await asyncio.wait_for(loop.run_in_executor(None, socket.getaddrinfo, host, None), timeout=6)
        return {"name": "DNS 解析", "ok": True, "detail": f"{host} → {_fmt_addr(infos)}"}
    except Exception as e:
        return {"name": "DNS 解析", "ok": False, "detail": f"{host} 解析失败：{e}"}


async def _check_origin(port: int) -> dict:
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            r = await client.get(f"http://127.0.0.1:{port}/healthz")
        ok = r.status_code == 200
        return {"name": "应用本体", "ok": ok, "detail": f"127.0.0.1:{port}/healthz → {r.status_code}"}
    except Exception as e:
        return {"name": "应用本体", "ok": False, "detail": f"连不上应用端口 {port}：{e}"}


def _tls_probe(host: str, port: int, verify: bool, mode: str = "auto") -> dict:
    ctx = ssl.create_default_context()
    if not verify:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=6) as sock:
            with ctx.wrap_socket(sock, server_hostname=host) as tls:
                cert = tls.getpeercert()
                if verify:
                    return {"name": "TLS 证书", "ok": True, "detail": "证书校验通过（Cloudflare Full strict / 直连可用）"}
                subject = ""
                if cert:
                    for part in cert.get("subject", ()):
                        for k, v in part:
                            if k == "commonName":
                                subject = v
                if mode == "origin":
                    return {"name": "TLS 证书", "ok": True,
                            "detail": f"源站证书可握手（CN={subject or host}）；Cloudflare「Full (strict)」会用它验证源站"}
                return {"name": "TLS 证书", "ok": True, "detail": f"自签证书可握手（CN={subject or host}）"}
    except ssl.SSLCertVerificationError as e:
        return {"name": "TLS 证书", "ok": False, "detail": f"证书校验失败：{e.verify_message or e}"}
    except Exception as e:
        return {"name": "TLS 证书", "ok": False, "detail": f"TLS 握手失败：{e}"}


async def _check_through_caddy(host: str, domain: site_config.DomainConfig) -> dict:
    use_tls = domain.tls_mode != "off"
    port = domain.https_port if use_tls else domain.http_port
    scheme = "https" if use_tls else "http"
    try:
        # 固定连接回环地址，TLS SNI/Host 仍使用站点域名。公开自动证书必须通过
        # 系统信任链和主机名校验；仅 internal/origin 模式使用非公信 CA，沿用
        # _pinned_healthcheck 的显式兼容策略，不把任意域名重新解析到公网。
        verify_tls = domain.tls_mode == "auto"
        status, _headers = await _pinned_healthcheck(
            host, port, ["127.0.0.1"], use_tls=use_tls, verify_tls=verify_tls,
        )
        ok = status == 200
        return {"name": "Caddy 路由", "ok": ok, "detail": f"Host: {host} → {scheme} 127.0.0.1:{port} 返回 {status}"}
    except Exception as e:
        return {"name": "Caddy 路由", "ok": False, "detail": f"经 127.0.0.1:{port} 访问失败：{e}"}


_CF_NETS = tuple(ipaddress.ip_network(n) for n in site_config.CF_IPV4 + site_config.CF_IPV6)


def _addresses_use_cloudflare(addresses: list[str]) -> bool:
    """仅根据已检查并将在实际连接中固定使用的地址判断是否是 Cloudflare。"""
    for address in addresses:
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            continue
        if any(ip in net for net in _CF_NETS):
            return True
    return False


async def _public_host_check(host: str) -> tuple[bool, str, list[str]]:
    """解析并检查公网地址；后续连接必须固定使用这里返回的 IP，避免 DNS rebinding。"""
    name = (host or "").strip().lower().rstrip(".")
    if not name:
        return False, "域名为空，无法做公网测试", []
    if name == "localhost":
        return False, "localhost 不是公网地址，已跳过公网访问测试", []
    loop = asyncio.get_running_loop()
    try:
        infos = await asyncio.wait_for(
            loop.run_in_executor(None, socket.getaddrinfo, name, None), timeout=6
        )
    except Exception as e:
        return False, f"{name} 解析失败：{e}", []
    addrs: list[str] = []
    for info in infos or []:
        raw = str((info[4] or [""])[0]).split("%", 1)[0]
        if not raw:
            continue
        try:
            addr = ipaddress.ip_address(raw)
        except ValueError:
            continue
        if not addr.is_global:
            return False, f"{name} 解析到非公网地址 {addr}，已拒绝公网访问测试（防止 SSRF）", []
        if str(addr) not in addrs:
            addrs.append(str(addr))
    if not addrs:
        return False, f"{name} 没有解析到可用的公网地址", []
    # 限制连接尝试数；所有解析结果仍已先经过公网地址检查。
    return True, " / ".join(addrs[:4]), addrs[:8]


async def _pinned_healthcheck(host: str, port: int, addresses: list[str],
                              use_tls: bool, verify_tls: bool) -> tuple[int, dict[str, str]]:
    """只连接调用方提供并已校验的 IP，同时保留原 Host 与 TLS SNI；绝不重新解析 host。

    仅发起固定的 GET /healthz，并仅读取状态行和响应头；不跟随重定向、不读取响应体。
    调用方可以传入已通过公网地址检查的地址，也可以传入固定的回环地址。
    """
    errors = []
    for address in addresses:
        writer = None
        deadline = asyncio.get_running_loop().time() + 10.0

        def remaining(deadline: float = deadline) -> float:
            return max(0.01, deadline - asyncio.get_running_loop().time())

        try:
            context = None
            server_hostname = None
            if use_tls:
                context = ssl.create_default_context()
                if not verify_tls:
                    context.check_hostname = False
                    context.verify_mode = ssl.CERT_NONE
                context.set_alpn_protocols(["http/1.1"])
                server_hostname = host
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(
                    host=address, port=port, ssl=context, server_hostname=server_hostname,
                ),
                timeout=remaining(),
            )
            host_header = f"[{host}]" if ":" in host and not host.startswith("[") else host
            if port != (443 if use_tls else 80):
                host_header = f"{host_header}:{port}"
            writer.write(
                f"GET /healthz HTTP/1.1\r\nHost: {host_header}\r\n"
                "Connection: close\r\nUser-Agent: myblog-site-healthcheck\r\n\r\n"
                .encode("ascii")
            )
            await asyncio.wait_for(writer.drain(), timeout=remaining())
            status_line = await asyncio.wait_for(reader.readline(), timeout=remaining())
            if len(status_line) > 8192:
                raise ValueError("响应状态行过长")
            parts = status_line.decode("latin-1").strip().split(" ", 2)
            if len(parts) < 2 or not parts[0].startswith("HTTP/"):
                raise ValueError("响应状态行格式无效")
            status = int(parts[1])
            response_headers: dict[str, str] = {}
            total = len(status_line)
            while True:
                line = await asyncio.wait_for(reader.readline(), timeout=remaining())
                total += len(line)
                if total > 65536:
                    raise ValueError("响应头超过 64 KiB")
                if line in (b"\r\n", b"\n", b""):
                    break
                key, sep, value = line.decode("latin-1").partition(":")
                if sep:
                    response_headers[key.strip().lower()] = value.strip()
            return status, response_headers
        except Exception as e:
            errors.append(f"{address}: {e}")
        finally:
            if writer is not None:
                writer.close()
                try:
                    await writer.wait_closed()
                except Exception:
                    pass
    raise OSError("所有指定地址均连接失败：" + "；".join(errors[:3]))


async def _check_public(host: str, domain: site_config.DomainConfig) -> dict:
    hint = ""
    public_ok, resolved, addresses = await _public_host_check(host)
    if not public_ok:
        return {"name": "公网访问", "ok": False, "detail": resolved,
                "_via_cf": None, "_dns_cf": None, "_proxied": False}
    dns_cf = _addresses_use_cloudflare(addresses)
    # 公网测试要按「DNS 实际怎么走」选地址，不能只看面板里的灰云/橙云开关：
    # 用户可能忘了打开小黄云开关，但 DNS 已经是橙云，这时去连 host:6666
    # 实际连的是 Cloudflare 边缘的 6666（CF 不开放），必然失败。
    proxied = bool(domain.cf_proxy or dns_cf)
    if proxied:
        url = f"https://{host}/healthz"
        use_tls, port = True, 443
        origin_port = domain.http_port if domain.tls_mode == "off" else domain.https_port
        default_port = 80 if domain.tls_mode == "off" else 443
        if origin_port != default_port:
            scheme = "HTTP" if domain.tls_mode == "off" else "HTTPS"
            hint = (f"；源站 {scheme} 端口是 {origin_port}：确认 Cloudflare Origin Rules 已把回源端口改到 "
                    f"{origin_port}，并在服务器防火墙 / 云安全组放行")
    elif domain.tls_mode == "off":
        port, use_tls = domain.http_port, False
        url = f"http://{host}" + ("" if port == 80 else f":{port}") + "/healthz"
    else:
        port, use_tls = domain.https_port, True
        url = f"https://{host}" + ("" if port == 443 else f":{port}") + "/healthz"
    # internal = Caddy 自签内部 CA；origin = Cloudflare Origin CA。两者都不在
    # 系统信任库里，用 verify=True 去测公网地址会「明明能访问却报证书错误」。
    # 这只影响后台的自检请求，不会放宽浏览器或业务请求的 TLS 校验。
    verify_tls = domain.tls_mode not in ("internal", "origin")
    try:
        # 不跟随跳转：否则一个公网域名可以 302 到 127.0.0.1 / metadata，
        # 把后台的连通性测试变成 SSRF。这里只关心本站 /healthz 的直接响应。
        status_code, response_headers = await _pinned_healthcheck(
            host, port, addresses, use_tls, verify_tls,
        )
        cf_ray = response_headers.get("cf-ray")
        server = response_headers.get("server", "")
        via_cf = bool(cf_ray) or "cloudflare" in server.lower()
        detail = f"{url} → {status_code}"
        if domain.tls_mode in ("internal", "origin"):
            detail += "；自检已跳过证书链校验（该模式使用内部 / 源站 CA）"
        if via_cf:
            detail += f"；Cloudflare 已代理（cf-ray {cf_ray or '有'}）"
        elif domain.cf_proxy:
            detail += "；⚠️ 没看到 Cloudflare 头，可能小黄云没开或 DNS 还没生效"
        if dns_cf and not domain.cf_proxy:
            detail += "；DNS 实际已指向 Cloudflare，但本站配置里小黄云开关是关的：测试已按 CF 公网地址访问，建议打开「套了小黄云」并保存"
        elif dns_cf is False and domain.cf_proxy:
            detail += "；⚠️ 面板勾了小黄云，但 DNS 现在没解析到 Cloudflare，先确认 DNS 是橙云"
        if status_code != 200:
            detail += hint
        return {"name": "公网访问", "ok": status_code == 200, "detail": detail,
                "_via_cf": via_cf, "_dns_cf": dns_cf, "_proxied": proxied}
    except Exception as e:
        return {"name": "公网访问", "ok": False, "detail": f"{url} 打不开：{e}{hint}",
                "_via_cf": None, "_dns_cf": dns_cf, "_proxied": proxied}


@router.post("/site/test")
async def test_site(payload: SitePayload, request: Request, only: Optional[str] = None):
    """按当前表单（未保存也可以）检查 DNS、TLS、Caddy 路由和公网访问。

    only=blog / admin 时只测指定入口；不传就两个都测。两个域名的故障、代理状态
    可以分开看，避免一个域名没配好把另一个的测试也拖成红色。
    """
    common.require_cap(request, "site")
    cfg = _from_payload(payload)
    errors = site_config.validate(cfg)
    if errors:
        return {"ok": False, "checks": [{"name": "配置校验", "ok": False, "detail": "；".join(errors)}], "summary": "配置有问题，先改好再测"}

    all_domains = cfg.domains()
    if only:
        if only not in {key for key, _label, _domain in all_domains}:
            raise HTTPException(status_code=400, detail="只能测试 blog 或 admin 其中一个入口")
        domains = [(key, label, domain) for key, label, domain in all_domains if key == only]
    else:
        domains = all_domains

    checks: list[dict] = []
    loop = asyncio.get_running_loop()

    # DNS 并行查，避免一个慢把总时间拖到 30 秒以上
    dns_results = await asyncio.gather(*[_check_dns(domain.host) for _key, _label, domain in domains])
    for (_key, label, _domain), res in zip(domains, dns_results):  # Py3.9 无 zip(strict=)
        res["name"] = f"{label} DNS"
        checks.append(res)

    checks.append(await _check_origin(cfg.app_port))

    tls_jobs = []
    for _key, label, domain in domains:
        if domain.tls_mode == "off":
            checks.append({"name": f"{label} TLS 证书", "ok": True, "detail": "当前是 HTTP 模式（配合 Cloudflare Flexible），不需要源站证书"})
        else:
            tls_jobs.append((label, domain, loop.run_in_executor(
                None, _tls_probe, domain.host, domain.https_port, domain.tls_mode == "auto", domain.tls_mode
            )))
    for label, _domain, job in tls_jobs:
        res = await job
        res["name"] = f"{label} TLS 证书"
        checks.append(res)

    if any(domain.tls_mode == "origin" for _key, _label, domain in domains):
        info = site_config.origin_cert_info()
        checks.append({
            "name": "源站证书",
            "ok": bool(info.get("set")),
            "detail": (f"有效到 {info.get('not_after', '?')}（剩 {info.get('days_left', '?')} 天）"
                       f"，域名：{', '.join(info.get('names') or []) or '未解析到域名'}")
            if info.get("set") else "还没上传 Cloudflare 源站证书",
        })

    caddy_results = await asyncio.gather(*[
        _check_through_caddy(domain.host, domain) for _key, _label, domain in domains
    ])
    for (_key, label, _domain), res in zip(domains, caddy_results):  # Py3.9 无 zip(strict=)
        res["name"] = f"{label} Caddy 路由"
        checks.append(res)

    public_results = await asyncio.gather(*[
        _check_public(domain.host, domain) for _key, _label, domain in domains
    ])
    for (_key, label, domain), res in zip(domains, public_results):  # Py3.9 无 zip(strict=)
        via_cf = res.pop("_via_cf", None)
        dns_cf = res.pop("_dns_cf", None)
        proxied = res.pop("_proxied", False)
        res["name"] = f"{label} 公网访问"
        checks.append(res)
        if domain.cf_proxy or proxied:
            if via_cf:
                detail = "响应里有 cf-ray，确认走 Cloudflare CDN；应用已按 CF 段还原访客真实 IP"
                if dns_cf and not domain.cf_proxy:
                    detail += "；DNS 是橙云，但本站配置的小黄云开关是关的，建议打开后保存"
                checks.append({"name": f"{label} 小黄云代理", "ok": True, "detail": detail})
            elif domain.cf_proxy:
                checks.append({"name": f"{label} 小黄云代理", "ok": False,
                               "detail": "没看到 cf-ray：确认 DNS 记录是橙云、Zone 没暂停、代理状态为 Proxied，并等几十秒 DNS 生效"})

    failed = [c for c in checks if not c["ok"]]
    summary = "全部通过" if not failed else f"{len(failed)} 项没通过：" + "、".join(c["name"] for c in failed)
    return {"ok": not failed, "checks": checks, "summary": summary,
            "keys": [key for key, _label, _domain in domains],
            "tested_at": time.strftime("%Y-%m-%dT%H:%M:%S")}


@router.get("/site/frontend/info")
async def frontend_info(request: Request):
    """导出前端之前先告诉界面：接口地址会被填成什么、包里大概有哪些东西。"""
    common.require_cap(request, "site")
    host = (request.headers.get("host") or "").split(":")[0]
    base = frontend_export.api_base(request.headers.get("host", ""), request.url.scheme)
    return {
        "api_base": base,
        "host": host,
        "files": len(frontend_export.SHARED_FILES) + len(frontend_export.BLOG_FILES) + 4,
    }


@router.get("/site/frontend.zip")
async def frontend_zip(request: Request):
    """下载可以直接丢进 Cloudflare Pages 的前台 ZIP。"""
    common.require_cap(request, "site")
    host = (request.headers.get("host") or "").split(":")[0]
    base = frontend_export.api_base(request.headers.get("host", ""), request.url.scheme)
    blob, filename = frontend_export.build_zip(base, host)
    return Response(
        content=blob,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


# ---------- 互联网档案馆 ----------
@router.get("/archive/status")
async def archive_status(request: Request):
    common.require_cap(request, "settings")
    s = common.get_settings_dict((
        "archive_enabled", "archive_interval_hours", "archive_last_at", "archive_last_result",
    ))
    return {
        "enabled": s["archive_enabled"] == "1",
        "interval_hours": archive_sync.interval_hours(s["archive_interval_hours"]),
        "last_at": s["archive_last_at"] or "",
        "last_result": s["archive_last_result"] or "",
        "target": archive_sync.public_base(),
        "running": archive_sync.running(),
    }


@router.post("/archive/sync")
async def archive_sync_now(request: Request):
    """手动触发一次，后台执行；前端轮询 /archive/status 看结果。"""
    common.require_cap(request, "settings")
    if common.get_setting("maintenance_enabled", "0") == "1":
        raise HTTPException(status_code=400, detail="维护模式开着，先关掉再同步，避免把维护页存进档案馆")
    if archive_sync.running():
        raise HTTPException(status_code=409, detail="上一次同步还没结束，稍等一会儿")
    if not archive_sync.public_base():
        raise HTTPException(status_code=400, detail="还没配置博客域名，暂时不能同步；配好域名后会自动使用新域名")
    if not archive_sync.start_background():
        raise HTTPException(status_code=409, detail="上一次同步还没结束，稍等一会儿")
    return {"started": True}
