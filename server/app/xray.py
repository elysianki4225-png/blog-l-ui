"""可选的 Xray-core 管理（默认不安装、不运行）。

只做三件事：
1. 按需下载并安装 Xray-core 到 `data/xray/`（应用自己的目录，不动系统）；
2. 导入一条分享链接（vless / vmess / trojan / ss），生成 socks + http 入站配置；
3. 启动 / 停止 / 卸载，卸载会把整个 `data/xray/` 删掉。

设计原则：
- **默认什么都没有**：没点过安装时，这个模块不会创建任何文件、不会联网。
- 不碰系统目录、不装 systemd 服务、不需要 root，全部在应用用户下以子进程运行。
- 只监听 127.0.0.1，不对外开端口，避免把本机变成开放代理。
"""
from __future__ import annotations

import base64
import json
import os
import re
import shutil
import signal
import subprocess
import threading
import time
import zipfile
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, unquote, urlsplit

import httpx

from .config import DATA_DIR

ROOT = DATA_DIR / "xray"
BIN = ROOT / "xray"
CONFIG = ROOT / "config.json"
NODE = ROOT / "node.json"
PIDFILE = ROOT / "xray.pid"
LOGFILE = ROOT / "xray.log"

DEFAULT_SOCKS_PORT = 10808
DEFAULT_HTTP_PORT = 10809
_MAX_DOWNLOAD = 120 * 1024 * 1024

_ARCH = {
    "x86_64": "64",
    "amd64": "64",
    "aarch64": "arm64-v8a",
    "arm64": "arm64-v8a",
    "armv7l": "arm32-v7a",
    "armv6l": "arm32-v6",
    "i686": "32",
    "i386": "32",
}

_LOCK = threading.Lock()


class XrayError(Exception):
    pass


# ---------------------------------------------------------------- 基础状态


def download_url(override: str = "") -> str:
    """默认取 GitHub 官方 latest 包；可用设置 / 环境变量换成镜像。"""
    if override:
        return override.strip()
    env = (os.environ.get("MYBLOG_XRAY_URL") or "").strip()
    if env:
        return env
    try:
        from . import common
        saved = (common.get_setting("xray_download_url", "") or "").strip()
        if saved:
            return saved
    except Exception:
        pass
    machine = os.uname().machine.lower()
    suffix = _ARCH.get(machine)
    if not suffix:
        raise XrayError(f"当前 CPU 架构（{machine}）没有对应的 Xray 预编译包，请手动安装或用自定义下载地址")
    return f"https://github.com/XTLS/Xray-core/releases/latest/download/Xray-linux-{suffix}.zip"


def _proc_start(pid: int) -> str:
    """/proc/<pid>/stat 里的进程启动时间，用来识别 PID 被复用。"""
    try:
        raw = Path(f"/proc/{pid}/stat").read_text()
        return raw.rsplit(")", 1)[1].split()[19]
    except Exception:
        return ""


def _write_pid(pid: int) -> None:
    PIDFILE.write_text(f"{pid} {_proc_start(pid)}".strip())


def _read_pid() -> Optional[int]:
    try:
        parts = PIDFILE.read_text().split()
        pid = int(parts[0])
    except Exception:
        return None
    if pid <= 0:
        return None
    try:
        os.kill(pid, 0)
    except OSError:
        return None
    # 有启动时间就比对，避免 PID 被系统复用后误判成 xray 还在跑
    if len(parts) > 1 and parts[1]:
        if _proc_start(pid) != parts[1]:
            return None
    return pid


def installed() -> bool:
    return BIN.is_file() and os.access(BIN, os.X_OK)


def version() -> str:
    if not installed():
        return ""
    try:
        out = subprocess.run([str(BIN), "-version"], capture_output=True, timeout=6, text=True)
        first = (out.stdout or out.stderr or "").strip().splitlines()
        m = re.search(r"Xray\s+([0-9][\w.\-]*)", first[0] if first else "")
        return m.group(1) if m else (first[0][:40] if first else "")
    except Exception:
        return ""


def _read_node() -> dict:
    try:
        data = json.loads(NODE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _log_tail(lines: int = 12) -> str:
    try:
        with LOGFILE.open("rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 8000))
            raw = f.read().decode("utf-8", "ignore")
        return "\n".join(raw.strip().splitlines()[-lines:])
    except Exception:
        return ""


def status() -> dict:
    node = _read_node()
    pid = _read_pid()
    data = {
        "installed": installed(),
        "running": bool(pid),
        "pid": pid or 0,
        "version": version() if installed() else "",
        "node": {
            "protocol": node.get("protocol", ""),
            "host": node.get("host", ""),
            "port": node.get("port", 0),
            "name": node.get("name", ""),
        } if node else None,
        "socks_port": int(node.get("socks_port") or DEFAULT_SOCKS_PORT),
        "http_port": int(node.get("http_port") or DEFAULT_HTTP_PORT),
        "started_at": node.get("started_at", "") if pid else "",
        "log": _log_tail(8),
    }
    return data


def _port_free(port: int) -> bool:
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


# ---------------------------------------------------------------- 安装 / 卸载


async def install(url: str = "") -> dict:
    """下载 Xray 官方压缩包并解压到 data/xray/。只有点了「安装」才会执行。"""
    with _LOCK:
        target = download_url(url)
        if not re.match(r"^https://", target, re.I):
            raise XrayError("下载地址必须是 https:// 开头的链接")
        ROOT.mkdir(parents=True, exist_ok=True)
        tmp = ROOT / "xray-download.zip.part"
        size = 0
        try:
            timeout = httpx.Timeout(120.0, connect=20.0)
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=True, headers={"User-Agent": "myblog-xray-installer"}) as client:
                async with client.stream("GET", target) as resp:
                    if resp.status_code != 200:
                        raise XrayError(f"下载失败（HTTP {resp.status_code}），可以换个下载地址或稍后重试")
                    with tmp.open("wb") as out:
                        async for chunk in resp.aiter_bytes(256 * 1024):
                            size += len(chunk)
                            if size > _MAX_DOWNLOAD:
                                raise XrayError("安装包超过 120MB，已中止（请检查下载地址）")
                            out.write(chunk)
            if size < 1024:
                raise XrayError("下载到的文件太小，可能不是 Xray 安装包")
            try:
                with zipfile.ZipFile(tmp) as zf:
                    names = zf.namelist()
                    if "xray" not in names:
                        raise XrayError("压缩包里没有 xray 可执行文件，请确认下载地址是 Xray-linux-*.zip")
                    for name in ("xray", "geoip.dat", "geosite.dat", "LICENSE", "README.md"):
                        if name in names:
                            with zf.open(name) as src, (ROOT / name).open("wb") as dst:
                                shutil.copyfileobj(src, dst)
            except zipfile.BadZipFile as e:
                raise XrayError("下载到的不是有效的 zip 包") from e
            BIN.chmod(0o755)
        except httpx.HTTPError as e:
            raise XrayError(
                "下载失败：" + str(e) + "。GitHub 在当前网络下可能连不上，可以把「下载地址」换成可访问的镜像 zip 链接再试。"
            ) from e
        except OSError as e:
            raise XrayError("下载/写入失败：" + str(e)) from e
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass
        if not installed():
            raise XrayError("安装后找不到可执行文件，请重试或换一个下载地址")
        return {"ok": True, "version": version(), "url": target}


def stop() -> dict:
    pid = _read_pid()
    if pid:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
        for _ in range(30):
            if not _read_pid():
                break
            time.sleep(0.1)
        if _read_pid():
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
    try:
        PIDFILE.unlink()
    except OSError:
        pass
    return {"ok": True, "running": False}


def uninstall() -> dict:
    """停止并删除 data/xray/ 下的全部内容（只删这个目录）。"""
    stop()
    removed = False
    if ROOT.exists():
        if DATA_DIR.resolve() not in ROOT.resolve().parents:
            raise XrayError("拒绝删除：目标目录不在 data/ 下")
        shutil.rmtree(ROOT, ignore_errors=True)
        removed = True
    return {"ok": True, "removed": removed}


# ---------------------------------------------------------------- 节点解析


def _b64(text: str) -> bytes:
    text = text.strip().replace("-", "+").replace("_", "/")
    text += "=" * (-len(text) % 4)
    try:
        return base64.b64decode(text, validate=False)
    except Exception as e:
        raise XrayError("节点链接里的 base64 解不开") from e


def _qs(parts) -> dict:
    q = parse_qs(parts.query or "", keep_blank_values=True)
    return {k: v[0] for k, v in q.items()}


def _stream_settings(net: str, security: str, params: dict, sni: str, host_header: str) -> dict:
    net = (net or "tcp").lower()
    st: dict = {"network": net}
    if net == "ws":
        ws = {"path": params.get("path") or "/"}
        if host_header:
            ws["headers"] = {"Host": host_header}
        st["wsSettings"] = ws
    elif net in ("grpc", "gun"):
        st["network"] = "grpc"
        st["grpcSettings"] = {"serviceName": params.get("serviceName") or params.get("path") or ""}
    elif net in ("http", "h2"):
        st["network"] = "http"
        st["httpSettings"] = {"path": params.get("path") or "/"}
        if host_header:
            st["httpSettings"]["host"] = [host_header]
    elif net == "tcp":
        header = (params.get("headerType") or "").lower()
        if header == "http":
            st["tcpSettings"] = {"header": {"type": "http", "request": {"path": [params.get("path") or "/"]}}}
    security = (security or "").lower()
    if security in ("tls", "xtls"):
        tls = {"serverName": sni or host_header or "", "allowInsecure": str(params.get("allowInsecure", "")).lower() in ("1", "true")}
        fp = params.get("fp")
        if fp:
            tls["fingerprint"] = fp
        alpn = params.get("alpn")
        if alpn:
            tls["alpn"] = [a.strip() for a in alpn.split(",") if a.strip()]
        st["security"] = "tls"
        st["tlsSettings"] = tls
    elif security == "reality":
        st["security"] = "reality"
        st["realitySettings"] = {
            "serverName": params.get("sni") or sni or "",
            "fingerprint": params.get("fp") or "chrome",
            "publicKey": params.get("pbk") or "",
            "shortId": params.get("sid") or "",
            "spiderX": params.get("spx") or "/",
        }
    else:
        st["security"] = "none"
    return st


def parse_link(link: str) -> dict:
    """把分享链接解析成 Xray outbound + 展示信息。"""
    link = (link or "").strip()
    if not link:
        raise XrayError("请粘贴节点链接")
    if len(link) > 8000:
        raise XrayError("节点链接太长")
    scheme = link.split("://", 1)[0].lower() if "://" in link else ""
    if scheme not in ("vless", "vmess", "trojan", "ss"):
        raise XrayError("目前支持 vless / vmess / trojan / ss 四种分享链接")

    if scheme == "vmess":
        raw = _b64(link[len("vmess://"):])
        try:
            cfg = json.loads(raw.decode("utf-8", "ignore"))
        except Exception as e:
            raise XrayError("vmess 链接内容不是有效的 JSON") from e
        if not isinstance(cfg, dict) or not cfg.get("add"):
            raise XrayError("vmess 链接缺少服务器地址")
        host = str(cfg.get("add", "")).strip()
        port = int(str(cfg.get("port", "0")).strip() or 0)
        uuid = str(cfg.get("id", "")).strip()
        if not host or not (1 <= port <= 65535) or not uuid:
            raise XrayError("vmess 链接缺少地址 / 端口 / id")
        net = str(cfg.get("net", "tcp"))
        params = {k: str(v) for k, v in cfg.items() if v not in (None, "")}
        st = _stream_settings(net, "tls" if str(cfg.get("tls", "")).lower() in ("tls", "reality") else "none",
                              {"path": cfg.get("path", ""), "serviceName": cfg.get("path", "")},
                              str(cfg.get("sni", "")), str(cfg.get("host", "")))
        ob = {
            "protocol": "vmess",
            "settings": {"vnext": [{"address": host, "port": port, "users": [{
                "id": uuid, "alterId": int(str(cfg.get("aid", "0")) or 0), "security": str(cfg.get("scy", "auto") or "auto"),
            }]}]},
            "streamSettings": st,
        }
        return {"outbound": ob, "protocol": "vmess", "host": host, "port": port,
                "name": str(cfg.get("ps", "") or host)[:120]}

    parts = urlsplit(link)
    if not parts.hostname:
        raise XrayError("节点链接里没有服务器地址")
    host = parts.hostname
    try:
        port = parts.port
    except ValueError:
        raise XrayError("节点端口不是数字")
    if not port or not (1 <= port <= 65535):
        raise XrayError("节点链接缺少端口（1-65535）")
    params = _qs(parts)
    name = unquote(parts.fragment or "")[:120]
    net = params.get("type") or params.get("net") or "tcp"
    security = params.get("security") or ("tls" if scheme in ("trojan",) else "none")
    sni = params.get("sni") or params.get("peer") or ""
    host_header = params.get("host") or ""

    if scheme == "vless":
        uuid = unquote(parts.username or "")
        if not re.fullmatch(r"[0-9a-fA-F\-]{32,40}", uuid):
            raise XrayError("vless 链接里的 id 不是合法 UUID")
        user = {"id": uuid, "encryption": "none"}
        flow = params.get("flow")
        if flow:
            user["flow"] = flow
        ob = {
            "protocol": "vless",
            "settings": {"vnext": [{"address": host, "port": port, "users": [user]}]},
            "streamSettings": _stream_settings(net, security, params, sni, host_header),
        }
        return {"outbound": ob, "protocol": "vless", "host": host, "port": port, "name": name or host}

    if scheme == "trojan":
        password = unquote(parts.username or "")
        if not password:
            raise XrayError("trojan 链接缺少密码")
        ob = {
            "protocol": "trojan",
            "settings": {"servers": [{"address": host, "port": port, "password": password}]},
            "streamSettings": _stream_settings(net, security or "tls", params, sni, host_header),
        }
        return {"outbound": ob, "protocol": "trojan", "host": host, "port": port, "name": name or host}

    # ss://
    body = link[len("ss://"):].split("#", 1)[0]
    body = body.split("?", 1)[0]
    if "@" in body:
        userinfo, hostport = body.rsplit("@", 1)
        try:
            decoded = _b64(userinfo).decode("utf-8", "ignore")
        except XrayError:
            decoded = unquote(userinfo)
        method, _, password = decoded.partition(":")
        if ":" not in hostport:
            raise XrayError("ss 链接缺少端口")
        host2, port2 = hostport.rsplit(":", 1)
        host, port = host2.strip("[]"), int(port2)
    else:
        try:
            decoded = _b64(body).decode("utf-8", "ignore")
        except XrayError as e:
            raise XrayError("ss 链接解析失败（需要 base64 编码的 method:password@host:port）") from e
        if "@" not in decoded:
            raise XrayError("ss 链接解析失败")
        userinfo, hostport = decoded.rsplit("@", 1)
        method, _, password = userinfo.partition(":")
        host2, port2 = hostport.rsplit(":", 1)
        host, port = host2.strip("[]"), int(port2)
    if not method or not password:
        raise XrayError("ss 链接缺少加密方式或密码")
    if not (1 <= port <= 65535):
        raise XrayError("ss 链接端口不合法")
    ob = {
        "protocol": "shadowsocks",
        "settings": {"servers": [{"address": host, "port": port, "method": method.strip(), "password": password}]},
    }
    return {"outbound": ob, "protocol": "ss", "host": host, "port": port, "name": name or host}


def build_config(outbound: dict, socks_port: int, http_port: int) -> dict:
    return {
        "log": {"loglevel": "warning", "access": "none", "error": str(LOGFILE)},
        "inbounds": [
            {"tag": "socks-in", "listen": "127.0.0.1", "port": socks_port, "protocol": "socks",
             "settings": {"auth": "noauth", "udp": True}},
            {"tag": "http-in", "listen": "127.0.0.1", "port": http_port, "protocol": "http",
             "settings": {"allowTransparent": False}},
        ],
        "outbounds": [
            dict(outbound, tag="proxy"),
            {"tag": "direct", "protocol": "freedom"},
        ],
        "routing": {"domainStrategy": "AsIs", "rules": []},
    }


def import_node(link: str, socks_port: int = DEFAULT_SOCKS_PORT, http_port: int = DEFAULT_HTTP_PORT) -> dict:
    if not installed():
        raise XrayError("还没有安装 Xray，请先点「安装」")
    parsed = parse_link(link)
    if socks_port == http_port:
        raise XrayError("SOCKS 端口和 HTTP 端口不能一样")
    for p in (socks_port, http_port):
        if not (1024 <= p <= 65535):
            raise XrayError("端口需要在 1024-65535 之间（避开系统保留端口）")
    was_running = bool(_read_pid())
    if was_running:
        stop()
    cfg = build_config(parsed["outbound"], socks_port, http_port)
    ROOT.mkdir(parents=True, exist_ok=True)
    CONFIG.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(CONFIG, 0o600)
    except OSError:
        pass
    NODE.write_text(json.dumps({
        "protocol": parsed["protocol"],
        "host": parsed["host"],
        "port": parsed["port"],
        "name": parsed["name"],
        "socks_port": socks_port,
        "http_port": http_port,
        "imported_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    result = {"ok": True, "node": parsed["name"] or parsed["host"], "protocol": parsed["protocol"],
              "socks_port": socks_port, "http_port": http_port, "restarted": was_running}
    if was_running:
        result.update(start())
    return result


# ---------------------------------------------------------------- 启停


def start() -> dict:
    if not installed():
        raise XrayError("还没有安装 Xray")
    if not CONFIG.is_file():
        raise XrayError("还没有导入节点，请先粘贴一条节点链接")
    pid = _read_pid()
    if pid:
        return {"ok": True, "running": True, "pid": pid, "already": True}
    node = _read_node()
    socks_port = int(node.get("socks_port") or DEFAULT_SOCKS_PORT)
    http_port = int(node.get("http_port") or DEFAULT_HTTP_PORT)
    for p, label in ((socks_port, "SOCKS"), (http_port, "HTTP")):
        if not _port_free(p):
            raise XrayError(f"{label} 端口 {p} 已被占用，请在面板里换一个端口后重新导入节点")
    ROOT.mkdir(parents=True, exist_ok=True)
    log = LOGFILE.open("ab")
    try:
        proc = subprocess.Popen(
            [str(BIN), "run", "-c", str(CONFIG)],
            stdout=log, stderr=log, stdin=subprocess.DEVNULL,
            cwd=str(ROOT), start_new_session=True,
        )
    finally:
        log.close()
    time.sleep(0.8)
    if proc.poll() is not None:
        raise XrayError("Xray 启动失败：" + (_log_tail(4) or f"进程退出码 {proc.returncode}"))
    _write_pid(proc.pid)
    node["started_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    try:
        NODE.write_text(json.dumps(node, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass
    return {"ok": True, "running": True, "pid": proc.pid}


def autostart() -> None:
    """应用启动时：之前开着的代理自动接着跑；失败只写日志，不影响站点。"""
    try:
        from . import common
        if (common.get_setting("xray_autostart", "0") or "0") != "1":
            return
        if not installed() or not CONFIG.is_file() or _read_pid():
            return
        start()
    except Exception:
        pass


async def test(port: Optional[int] = None, scheme: str = "socks5h", timeout: float = 12.0) -> dict:
    """通过本机 Xray 的 socks/http 入站访问 Telegram API，验证是否真的能出去。"""
    if not installed():
        raise XrayError("还没有安装 Xray")
    node = _read_node()
    socks_port = int(port or node.get("socks_port") or DEFAULT_SOCKS_PORT)
    proxy = f"{scheme}://127.0.0.1:{socks_port}"
    began = time.time()
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=6.0), proxy=proxy) as client:
            resp = await client.get("https://api.telegram.org")
    except ImportError as e:
        raise XrayError("缺少 socksio 依赖，重跑 install.sh 后再试") from e
    except Exception as e:
        raise XrayError(f"通过代理访问 Telegram 失败：{e}") from e
    return {"ok": True, "status": resp.status_code, "ms": int((time.time() - began) * 1000), "proxy": proxy}
