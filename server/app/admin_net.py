"""网络出口相关的后台接口：Telegram 机器人代理（SOCKS / HTTP） + 可选 Xray。

约定：
- 全部接口都要求网络权限（require_cap network）。
- Telegram 代理默认关闭（设置项为空 = 直连，行为与以前完全一致）。
- Xray 默认未安装，只有管理员主动点「安装」并确认免责声明后才会下载；随时可一键卸载。
"""
from typing import Optional
import asyncio

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from . import common, xray
from .telegram import TelegramClient, TelegramError, mask_proxy_url, normalize_proxy_url

router = APIRouter()

DISCLAIMER = (
    "代理 / Xray 只用于在 Telegram 机器人 API 或部分网络被阻断时恢复你自己的正常访问。"
    "在部分国家和地区，使用代理、VPN 或类似工具可能违反当地法律或被限制，是否使用完全由你决定并自行承担全部后果；"
    "本项目不提供任何节点、不代理任何流量，也不对因此产生的任何责任负责。"
)


class ProxyPayload(BaseModel):
    url: Optional[str] = Field(default=None, max_length=400)


class TestProxyPayload(BaseModel):
    url: Optional[str] = Field(default=None, max_length=400)


class XrayInstallPayload(BaseModel):
    url: str = Field(default="", max_length=500)
    agree: bool = False


class XrayNodePayload(BaseModel):
    link: str = Field(min_length=1, max_length=8000)
    socks_port: int = 10808
    http_port: int = 10809


class XrayConfirmPayload(BaseModel):
    confirm: bool = False


@router.get("/net/disclaimer")
async def get_disclaimer(request: Request):
    common.require_cap(request, "network")
    return {"text": DISCLAIMER, "supported": ["http", "https", "socks5", "socks5h"]}


@router.get("/net/proxy")
async def get_proxy(request: Request):
    user = common.require_cap(request, "network")
    s = common.get_settings_dict(["tg_proxy_url", "xray_download_url", "xray_autostart"])
    raw = (s["tg_proxy_url"] or "").strip()
    return {
        "proxy_set": bool(raw),
        "proxy_masked": mask_proxy_url(raw),
        # Installing/updating the executable is full-admin-only; custom URLs may
        # contain signed query credentials, so don't disclose them to network-capable
        # managers who cannot use the installer.
        "xray_download_url": (s["xray_download_url"] or "") if common.has_cap(user, "accounts") else "",
        "xray_autostart": (s["xray_autostart"] or "0") == "1",
    }


@router.put("/net/proxy")
async def put_proxy(payload: ProxyPayload, request: Request):
    """保存 Telegram Bot API 的代理；传空字符串 = 恢复直连。"""
    common.require_cap(request, "network")
    try:
        url = normalize_proxy_url(payload.url or "")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    common.set_setting("tg_proxy_url", url)
    return {"ok": True, "proxy_set": bool(url), "proxy_masked": mask_proxy_url(url)}


@router.post("/net/proxy/test")
async def test_proxy(payload: TestProxyPayload, request: Request):
    """用「已保存的 Bot Token」走代理调一次 getMe，验证代理是否真的通。"""
    common.require_cap(request, "network")
    s = common.get_settings_dict(["tg_bot_token", "tg_proxy_url"])
    if not s["tg_bot_token"]:
        return {"ok": False, "detail": "还没有配置 Telegram Bot Token"}
    try:
        override = normalize_proxy_url(payload.url) if payload.url else (s["tg_proxy_url"] or "").strip()
    except ValueError as e:
        return {"ok": False, "detail": str(e)}
    if not override:
        return {"ok": False, "detail": "还没有填写代理地址（留空就是直连，不需要测试）"}
    client = TelegramClient(s["tg_bot_token"], proxy=override)
    try:
        me = await client.get_me()
    except TelegramError as e:
        return {"ok": False,
                "detail": f"通过代理 {mask_proxy_url(override)} 连接 Telegram 失败：{e}。"
                          "请检查代理地址/端口/账号密码，或代理是否在运行。",
                "proxy": mask_proxy_url(override)}
    except Exception as e:  # ImportError(socksio) / httpx 连接错误等
        # 异常文本里可能夹带带密码的代理 URL，回显前统一打码
        return {"ok": False, "detail": f"代理连接失败：{mask_proxy_url(str(e))}",
                "proxy": mask_proxy_url(override)}
    return {"ok": True, "bot_username": me.get("username", ""), "bot_name": me.get("first_name", ""),
            "proxy": mask_proxy_url(override)}


@router.post("/net/proxy/use-xray")
async def use_xray(request: Request):
    """一键把 Telegram 代理指向本机 Xray 的 SOCKS 入站。"""
    common.require_cap(request, "network")
    st = await _xray_call(xray.status)
    if not st["installed"]:
        raise HTTPException(status_code=400, detail="还没有安装 Xray")
    if not st.get("node"):
        raise HTTPException(status_code=400, detail="还没有导入节点")
    if not st["running"]:
        raise HTTPException(status_code=400, detail="Xray 还没有运行，请先点「启动」再一键使用")
    url = f"socks5h://127.0.0.1:{st['socks_port']}"
    common.set_setting("tg_proxy_url", url)
    return {"ok": True, "proxy_masked": url, "running": st["running"]}


# ---------------------------------------------------------------- Xray


async def _xray_call(fn, *args, **kwargs):
    """在线程池里跑同步的 Xray 操作。

    ``xray.status()`` 会同步访问 GitHub 查版本（最长 8 秒），``import_node`` 会
    跑 ``xray -test``（最长 15 秒），``start/stop`` 还会 sleep 等进程退出。
    这些都不能直接放在 async 路由里，否则会卡住单进程 uvicorn 的整个事件循环。
    """
    try:
        return await asyncio.to_thread(fn, *args, **kwargs)
    except xray.XrayError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:  # 磁盘/进程异常也给可读信息，不 500 白屏
        raise HTTPException(status_code=500, detail=f"Xray 操作失败：{e}")


@router.get("/xray/status")
async def xray_status(request: Request):
    common.require_cap(request, "network")
    s = common.get_settings_dict(["tg_proxy_url"])
    st = await _xray_call(xray.status)
    st["disclaimer"] = DISCLAIMER
    st["tg_proxy_masked"] = mask_proxy_url(s["tg_proxy_url"] or "")
    st["supported_links"] = list(xray.SUPPORTED_LINKS)
    st["tg_uses_xray"] = (s["tg_proxy_url"] or "").strip() in (
        f"socks5h://127.0.0.1:{st['socks_port']}", f"socks5://127.0.0.1:{st['socks_port']}",
        f"http://127.0.0.1:{st['http_port']}",
    )
    return st


@router.post("/xray/install")
async def xray_install(payload: XrayInstallPayload, request: Request):
    # 安装会下载并运行外部二进制；不能只凭 network 能力交给副管理员，
    # 必须以「账号管理」权限（实际只有 admin）兜底。
    common.require_full_admin(request)
    if not payload.agree:
        raise HTTPException(status_code=400, detail="请先阅读并勾选免责声明：" + DISCLAIMER)
    url = (payload.url or "").strip()
    if url and not url.lower().startswith("https://"):
        raise HTTPException(status_code=400, detail="下载地址必须是 https:// 开头")
    if url:
        common.set_setting("xray_download_url", url[:500])
    try:
        return await xray.install(url)
    except xray.XrayError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"安装失败：{e}")


@router.post("/xray/update")
async def xray_update(payload: XrayConfirmPayload, request: Request):
    """把已安装的 Xray 更新到官方最新版（沿用设置里的下载地址）。"""
    common.require_full_admin(request)
    if not payload.confirm:
        raise HTTPException(status_code=400, detail="更新前请确认：会短暂停止代理，下载完成后自动恢复")
    try:
        return await xray.install("")
    except xray.XrayError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"更新失败：{e}")


@router.post("/xray/node")
async def xray_node(payload: XrayNodePayload, request: Request):
    common.require_cap(request, "network")
    if not (1024 <= payload.socks_port <= 65535 and 1024 <= payload.http_port <= 65535):
        raise HTTPException(status_code=400, detail="端口需要在 1024-65535 之间")
    return await _xray_call(xray.import_node, payload.link, payload.socks_port, payload.http_port)


@router.post("/xray/start")
async def xray_start(request: Request):
    common.require_cap(request, "network")
    common.set_setting("xray_autostart", "1")
    return await _xray_call(xray.start)


@router.post("/xray/stop")
async def xray_stop(request: Request):
    common.require_cap(request, "network")
    common.set_setting("xray_autostart", "0")
    return await _xray_call(xray.stop)


@router.post("/xray/restart")
async def xray_restart(request: Request):
    common.require_cap(request, "network")
    await _xray_call(xray.stop)
    return await _xray_call(xray.start)


@router.post("/xray/uninstall")
async def xray_uninstall(payload: XrayConfirmPayload, request: Request):
    common.require_full_admin(request)
    if not payload.confirm:
        raise HTTPException(status_code=400, detail="卸载前请确认：会停止代理并删除 data/xray/ 下的程序与配置")
    # 先把 Telegram 指向本机 Xray 的代理清掉，避免卸载后连不上 TG。
    # 只清 Xray 实际使用的入站端口：不能因为地址以 127.0.0.1 开头，就误删
    # 用户自己另一个本机代理（例如 127.0.0.1:8080）。
    s = common.get_settings_dict(["tg_proxy_url"])
    cur = (s["tg_proxy_url"] or "").strip()
    st = await _xray_call(xray.status)
    xray_proxies = {
        f"socks5h://127.0.0.1:{st['socks_port']}",
        f"socks5://127.0.0.1:{st['socks_port']}",
        f"http://127.0.0.1:{st['http_port']}",
    }
    if cur in xray_proxies:
        common.set_setting("tg_proxy_url", "")
    common.set_setting("xray_autostart", "0")
    return await _xray_call(xray.uninstall)


@router.get("/xray/log")
async def xray_log(request: Request, lines: int = 40):
    common.require_cap(request, "network")
    lines = min(200, max(1, lines))
    try:
        raw = (xray.LOGFILE.read_text(encoding="utf-8", errors="ignore") if xray.LOGFILE.exists() else "")
    except Exception:
        raw = ""
    return {"log": "\n".join(raw.strip().splitlines()[-lines:])}


@router.post("/xray/test")
async def xray_test(request: Request):
    common.require_cap(request, "network")
    try:
        return await xray.test()
    except xray.XrayError as e:
        return {"ok": False, "detail": str(e)}
