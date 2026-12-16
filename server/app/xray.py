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

import asyncio
import base64
import json
import os
import re
import shutil
import signal
import subprocess
import time
import zipfile
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, unquote, urljoin, urlsplit, urlunsplit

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
_MAX_EXTRACT = 300 * 1024 * 1024

_ARCH = {
    "x86_64": "64",
    "amd64": "64",
    "aarch64": "arm64-v8a",
    "arm64": "arm64-v8a",
    "armv7l": "arm32-v7a",
    "armv6l": "arm32-v6",
    "armv5l": "arm32-v5",
    "i686": "32",
    "i386": "32",
    "riscv64": "riscv64",
    "loongarch64": "loong64",
    "ppc64le": "ppc64le",
    "ppc64": "ppc64",
    "s390x": "s390x",
    "mips64": "mips64",
    "mips64el": "mips64le",
}

# install() awaits network I/O while serialized. A threading.Lock held across await
# would block the event loop when a second request contends, preventing the first
# install from resuming and deadlocking the entire ASGI worker.
_INSTALL_LOCK = asyncio.Lock()


def _private(path: Path) -> None:
    """把 Xray 的配置 / 日志 / PID 收紧到当前用户可读，避免节点信息被同机用户读取。"""
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _prepare_root() -> None:
    ROOT.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(ROOT, 0o700)
    except OSError:
        pass


class XrayError(Exception):
    pass


# ---------------------------------------------------------------- 基础状态


def _checked_https_download_url(url: str, base: str = "") -> str:
    """Resolve a redirect and validate it before making any request to its target."""
    try:
        resolved = urljoin(base, url) if base else url
        parts = urlsplit(resolved)
        # Never send credentials to arbitrary mirrors or follow a downgrade to cleartext.
        if (parts.scheme.lower() != "https" or not parts.hostname
                or parts.username is not None or parts.password is not None):
            raise XrayError("下载地址及其重定向必须是无内嵌凭据的 https:// URL")
        _ = parts.port  # Force validation of malformed ports.
        return urlunsplit((parts.scheme, parts.netloc, parts.path, parts.query, ""))
    except ValueError as e:
        raise XrayError("下载地址格式无效") from e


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
    _private(PIDFILE)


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
        out = subprocess.run([str(BIN), "-version"], capture_output=True, timeout=6, text=True, check=False)
        first = (out.stdout or out.stderr or "").strip().splitlines()
        m = re.search(r"Xray\s+([0-9][\w.\-]*)", first[0] if first else "")
        return m.group(1) if m else (first[0][:40] if first else "")
    except Exception:
        return ""


_VER_CACHE = {"at": 0.0, "latest": ""}
_RELEASE_API = os.environ.get("MYBLOG_XRAY_RELEASE_API", "https://api.github.com/repos/XTLS/Xray-core/releases/latest")


def _ver_tuple(text: str) -> tuple:
    nums = re.findall(r"\d+", (text or "").lstrip("vV"))
    return tuple(int(n) for n in nums[:4]) or (0,)


def latest_version(force: bool = False) -> str:
    """查 GitHub 上 Xray 的最新版本号；8 秒超时、缓存 10 分钟，失败返回空串。"""
    now = time.time()
    if not force and _VER_CACHE["latest"] and now - _VER_CACHE["at"] < 600:
        return _VER_CACHE["latest"]
    try:
        with httpx.Client(timeout=httpx.Timeout(8.0, connect=4.0),
                          headers={"User-Agent": "myblog-xray-checker", "Accept": "application/vnd.github+json"}) as client:
            resp = client.get(_RELEASE_API)
        if resp.status_code != 200:
            return _VER_CACHE["latest"]
        data = resp.json()
        tag = str(data.get("tag_name") or "").lstrip("vV")
        if tag:
            _VER_CACHE.update({"at": now, "latest": tag})
        return _VER_CACHE["latest"]
    except Exception:
        return _VER_CACHE["latest"]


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


def _safe_port(value, default: int) -> int:
    try:
        port = int(value)
    except (TypeError, ValueError):
        return default
    return port if 1 <= port <= 65535 else default


def status() -> dict:
    node = _read_node()
    pid = _read_pid()
    current = version() if installed() else ""
    latest = latest_version()
    data = {
        "installed": installed(),
        "running": bool(pid),
        "pid": pid or 0,
        "version": current,
        "latest": latest,
        "update_available": bool(current and latest and _ver_tuple(latest) > _ver_tuple(current)),
        "arch": os.uname().machine,
        "supported_links": list(SUPPORTED_LINKS),
        "node": {
            "protocol": node.get("protocol", ""),
            "host": node.get("host", ""),
            "port": node.get("port", 0),
            "name": node.get("name", ""),
            "transport": node.get("transport", ""),
            "security": node.get("security", ""),
        } if node else None,
        "socks_port": _safe_port(node.get("socks_port"), DEFAULT_SOCKS_PORT),
        "http_port": _safe_port(node.get("http_port"), DEFAULT_HTTP_PORT),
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
    """下载 Xray 官方压缩包并解压到 data/xray/。只有点了「安装 / 更新」才会执行。"""
    async with _INSTALL_LOCK:
        target = _checked_https_download_url(download_url(url))
        _prepare_root()
        tmp = ROOT / "xray-download.zip.part"
        stage = ROOT / ".stage"
        size = 0
        shutil.rmtree(stage, ignore_errors=True)
        try:
            timeout = httpx.Timeout(120.0, connect=20.0)
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=False,
                                         headers={"User-Agent": "myblog-xray-installer"}) as client:
                current_url = target
                downloaded = False
                for _ in range(6):
                    async with client.stream("GET", current_url) as resp:
                        if resp.status_code in (301, 302, 303, 307, 308):
                            location = resp.headers.get("location") or ""
                            if not location:
                                raise XrayError("下载服务器返回了没有 Location 的重定向")
                            # Validate before issuing the next request: checking resp.url
                            # after auto-following would already have sent credentials/data
                            # over a downgraded HTTP hop.
                            current_url = _checked_https_download_url(location, str(resp.url))
                            continue
                        if resp.status_code != 200:
                            raise XrayError(f"下载失败（HTTP {resp.status_code}），可以换个下载地址或稍后重试")
                        if str(resp.url.scheme).lower() != "https":
                            raise XrayError("下载地址不是 HTTPS，已中止")
                        with tmp.open("wb") as out:
                            async for chunk in resp.aiter_bytes(256 * 1024):
                                size += len(chunk)
                                if size > _MAX_DOWNLOAD:
                                    raise XrayError("安装包超过 120MB，已中止（请检查下载地址）")
                                out.write(chunk)
                        downloaded = True
                        break
                if not downloaded:
                    raise XrayError("下载重定向次数过多，已中止")
            if size < 1024:
                raise XrayError("下载到的文件太小，可能不是 Xray 安装包")
            try:
                with zipfile.ZipFile(tmp) as zf:
                    names = zf.namelist()
                    if "xray" not in names:
                        raise XrayError("压缩包里没有 xray 可执行文件，请确认下载地址是 Xray-linux-*.zip")
                    stage.mkdir(parents=True, exist_ok=True)
                    # 只解压白名单文件还不够：恶意镜像可以把 geoip.dat 压成
                    # 几个 GB 的「压缩炸弹」，把 VPS 磁盘直接写满。这里限制
                    # 解压后的总大小，超过就按无效安装包处理。
                    extracted = 0
                    for name in ("xray", "geoip.dat", "geosite.dat", "LICENSE", "README.md"):
                        if name in names:
                            with zf.open(name) as src, (stage / name).open("wb") as dst:
                                while True:
                                    chunk = src.read(1024 * 1024)
                                    if not chunk:
                                        break
                                    extracted += len(chunk)
                                    if extracted > _MAX_EXTRACT:
                                        raise XrayError("安装包解压后超过 300MB，已中止（请检查下载地址）")
                                    dst.write(chunk)
            except zipfile.BadZipFile as e:
                raise XrayError("下载到的不是有效的 zip 包") from e
            if not (stage / "xray").is_file():
                raise XrayError("解压后没有找到 xray 可执行文件")
            (stage / "xray").chmod(0o755)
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

        # 解压成功后才动旧文件：运行中先停（避免 Text file busy），再原子替换
        was_running = bool(_read_pid())
        if was_running:
            stop()
        try:
            for name in ("xray", "geoip.dat", "geosite.dat", "LICENSE", "README.md"):
                src = stage / name
                if src.is_file():
                    os.replace(src, ROOT / name)
        finally:
            shutil.rmtree(stage, ignore_errors=True)
        if not installed():
            raise XrayError("安装后找不到可执行文件，请重试或换一个下载地址")
        ver = version()
        restarted = False
        if was_running and CONFIG.is_file():
            try:
                start()
                restarted = True
            except XrayError:
                restarted = False  # 新版本起不来不影响「装好了」，状态页会显示未运行
        return {"ok": True, "version": ver, "url": target, "latest": latest_version(force=True),
                "updated": True, "restarted": restarted}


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
#
# 命名与字段对齐 Xray-core v26 的官方文档（xtls.github.io）：
#   - 出站 settings 全部用扁平字段：{address, port, id, ...}
#   - streamSettings 用 method（raw / xhttp / grpc / websocket / httpupgrade /
#     mkcp / hysteria / masque）+ 对应的 *Settings
# 支持的分享链接：vless / vmess / trojan / ss / socks / http(s) /
#   hysteria2(hy2) / wireguard(wg)，另外可以直接粘贴 outbound JSON（高级）。

SUPPORTED_LINKS = ("vless://", "vmess://", "trojan://", "ss://", "socks://", "socks5://",
                   "socks5h://", "http://", "https://", "hysteria2://", "hy2://",
                   "wireguard://", "wg://")

_SECURITY_ALIASES = {"": "none", "none": "none", "tls": "tls", "xtls": "tls", "reality": "reality", "1": "tls"}


def _b64(text: str) -> bytes:
    text = (text or "").strip().replace("-", "+").replace("_", "/")
    text += "=" * (-len(text) % 4)
    try:
        return base64.b64decode(text, validate=False)
    except Exception as e:
        raise XrayError("节点链接里的 base64 解不开") from e


def _qs(parts) -> dict:
    q = parse_qs(parts.query or "", keep_blank_values=True)
    return {k.lower(): v[0] for k, v in q.items()}


def _truthy(value) -> bool:
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def _pick(params: dict, *names: str) -> str:
    for name in names:
        value = params.get(name)
        if value:
            return value
    return ""


def _norm_security(value: str) -> str:
    return _SECURITY_ALIASES.get((value or "").strip().lower(), "none")


def _split_host_port(text: str) -> tuple:
    text = (text or "").strip().strip("/")
    if text.startswith("["):
        host, _, rest = text.partition("]")
        host = host[1:]
        port = rest.lstrip(":")
    else:
        host, _, port = text.rpartition(":") if ":" in text else (text, "", "")
    try:
        port_num = int(port)
    except Exception:
        raise XrayError("节点链接缺少端口或端口不是数字")
    if not (1 <= port_num <= 65535):
        raise XrayError("节点端口必须在 1-65535 之间")
    if not host:
        raise XrayError("节点链接缺少服务器地址")
    return host, port_num


def _stream_settings(net: str, security: str, params: dict, sni: str, host_header: str,
                     server_host: str = "") -> dict:
    """按 Xray v26 的 streamSettings 生成传输层配置。"""
    net = (net or "raw").strip().lower()
    st: dict = {}
    if net in ("", "tcp", "raw", "none"):
        st["method"] = "raw"
        if (params.get("headertype") or "").lower() == "http":
            request = {"path": [params.get("path") or "/"]}
            if host_header:
                request["headers"] = {"Host": [host_header]}
            st["rawSettings"] = {"header": {"type": "http", "request": request}}
    elif net in ("ws", "websocket"):
        st["method"] = "websocket"
        ws = {"path": params.get("path") or "/"}
        if host_header:
            ws["headers"] = {"Host": host_header}
        st["wsSettings"] = ws
    elif net == "grpc":
        st["method"] = "grpc"
        grpc = {"serviceName": _pick(params, "servicename", "service_name", "path").strip("/")}
        if params.get("authority"):
            grpc["authority"] = params["authority"]
        if (params.get("mode") or "").lower() in ("multi", "multimode"):
            grpc["multiMode"] = True
        st["grpcSettings"] = grpc
    elif net == "httpupgrade":
        st["method"] = "httpupgrade"
        hu = {"path": params.get("path") or "/"}
        if host_header:
            hu["host"] = host_header
        st["httpupgradeSettings"] = hu
    elif net in ("xhttp", "splithttp"):
        st["method"] = "xhttp"
        xh = {"path": params.get("path") or "/"}
        if host_header:
            xh["host"] = host_header
        if params.get("mode"):
            xh["mode"] = params["mode"]
        st["xhttpSettings"] = xh
    elif net in ("kcp", "mkcp"):
        st["method"] = "mkcp"
        kcp = {"header": {"type": params.get("headertype") or "none"}}
        if params.get("seed"):
            kcp["seed"] = params["seed"]
        st["kcpSettings"] = kcp
    elif net in ("http", "h2", "quic", "xdrive"):
        raise XrayError(f"Xray 新版已经不再使用「{net}」传输，请换成 XHTTP / WebSocket / gRPC 等节点")
    else:
        raise XrayError(f"不支持的传输方式：{net}")

    security = _norm_security(security)
    if security == "tls":
        tls = {"serverName": sni or host_header or server_host}
        if _truthy(params.get("allowinsecure")) or _truthy(params.get("insecure")):
            tls["allowInsecure"] = True
        if params.get("fp"):
            tls["fingerprint"] = params["fp"]
        if params.get("alpn"):
            tls["alpn"] = [a.strip() for a in params["alpn"].split(",") if a.strip()]
        st["security"] = "tls"
        st["tlsSettings"] = tls
    elif security == "reality":
        reality = {
            "serverName": sni or host_header or server_host,
            "fingerprint": params.get("fp") or "chrome",
            "password": _pick(params, "pbk", "publickey", "password"),
            "shortId": _pick(params, "sid", "shortid"),
        }
        spider = _pick(params, "spx", "spiderx")
        if spider:
            reality["spiderX"] = spider
        st["security"] = "reality"
        st["realitySettings"] = reality
    else:
        st["security"] = "none"
    return st


def _node(outbound: dict, protocol: str, host: str, port: int, name: str, transport: str = "",
          security: str = "") -> dict:
    return {"outbound": outbound, "protocol": protocol, "host": host, "port": port,
            "name": name or host, "transport": transport, "security": security}


def _parse_ss(link: str) -> dict:
    """Shadowsocks：SIP002 / legacy base64 / 明文三种写法，不支持 SIP003 插件。"""
    raw = link[len("ss://"):]
    name = unquote(raw.split("#", 1)[1])[:120] if "#" in raw else ""
    body, _, query = raw.split("#", 1)[0].partition("?")
    if "plugin" in query:
        raise XrayError("Xray 不支持 Shadowsocks 的 SIP003 插件（obfs / v2ray-plugin），请换一个节点")
    if "@" in body:
        userinfo, hostport = body.rsplit("@", 1)
        userinfo = unquote(userinfo)
        if ":" in userinfo:
            method, _, password = userinfo.partition(":")
        else:
            decoded = _b64(userinfo).decode("utf-8", "ignore")
            method, _, password = decoded.partition(":")
        host, port = _split_host_port(hostport)
    else:
        try:
            decoded = _b64(body).decode("utf-8", "ignore")
        except XrayError as e:
            raise XrayError("ss 链接解析失败（需要 base64 的 method:password@host:port）") from e
        if "@" not in decoded:
            raise XrayError("ss 链接解析失败：缺少 @ 服务器")
        userinfo, hostport = decoded.rsplit("@", 1)
        method, _, password = userinfo.partition(":")
        host, port = _split_host_port(hostport)
    if not method or not password:
        raise XrayError("ss 链接缺少加密方式或密码")
    return _node({"protocol": "shadowsocks",
                  "settings": {"address": host, "port": port, "method": method.strip(), "password": password}},
                 "ss", host, port, name)


def _parse_uri_link(link: str) -> dict:
    scheme = link.split("://", 1)[0].lower()
    if scheme in ("http", "https"):
        # http(s):// 既是代理链接也是普通网址，这里只在带端口/认证时才当代理
        rest = link.split("://", 1)[1]
        if not re.match(r"^([^/@]+@)?(\[[0-9a-fA-F:]+\]|[^/:?#]+):\d{1,5}(/|$|\?|#)", rest):
            raise XrayError("这看起来是个网址而不是代理链接；HTTP 代理应写成 http://host:port")
    parts = urlsplit(link)
    if not parts.hostname:
        raise XrayError("节点链接里没有服务器地址")
    try:
        port = parts.port
    except ValueError:
        raise XrayError("节点端口不是数字")
    if not port or not (1 <= port <= 65535):
        raise XrayError("节点链接缺少端口（1-65535）")
    host = parts.hostname
    params = _qs(parts)
    name = unquote(parts.fragment or "")[:120]
    net = params.get("type") or params.get("net") or "raw"
    security = params.get("security") or ""
    sni = _pick(params, "sni", "peer", "servername")
    host_header = params.get("host") or ""
    auth_user = unquote(parts.username or "")
    auth_pass = unquote(parts.password or "")

    if scheme == "vless":
        uid = auth_user
        if not re.fullmatch(r"[0-9a-fA-F\-]{32,40}", uid):
            raise XrayError("vless 链接里的 id 不是合法 UUID")
        encryption = params.get("encryption") or "none"
        settings = {"address": host, "port": port, "id": uid, "encryption": encryption}
        if params.get("flow"):
            settings["flow"] = params["flow"]
        st = _stream_settings(net, security, params, sni, host_header, host)
        return _node({"protocol": "vless", "settings": settings, "streamSettings": st},
                     "vless", host, port, name, st.get("method", ""), st.get("security", ""))

    if scheme == "trojan":
        password = auth_user
        if not password:
            raise XrayError("trojan 链接缺少密码")
        security = security or "tls"
        st = _stream_settings(net, security, params, sni, host_header, host)
        return _node({"protocol": "trojan",
                      "settings": {"address": host, "port": port, "password": password},
                      "streamSettings": st}, "trojan", host, port, name,
                     st.get("method", ""), st.get("security", ""))

    if scheme in ("socks", "socks5", "socks5h"):
        user, pwd = auth_user, auth_pass
        if scheme == "socks" and auth_user and ":" in auth_user:
            decoded = _b64(auth_user).decode("utf-8", "ignore")
            user, _, pwd = decoded.partition(":")
        settings = {"address": host, "port": port}
        if user:
            settings["user"] = user
        if pwd:
            settings["pass"] = pwd
        return _node({"protocol": "socks", "settings": settings}, "socks", host, port, name)

    if scheme in ("http", "https"):
        settings = {"address": host, "port": port}
        if auth_user:
            settings["user"] = auth_user
        if auth_pass:
            settings["pass"] = auth_pass
        outbound = {"protocol": "http", "settings": settings}
        if scheme == "https":
            outbound["streamSettings"] = {"security": "tls", "tlsSettings": {"serverName": sni or host}}
        return _node(outbound, "http", host, port, name, "", "tls" if scheme == "https" else "none")

    if scheme == "ss":
        return _parse_ss(link)

    if scheme == "hysteria2" or scheme == "hy2":
        auth = auth_user
        if auth_pass:
            auth = f"{auth_user}:{auth_pass}"
        if not auth:
            auth = params.get("auth") or ""
        if not auth:
            raise XrayError("hysteria2 链接缺少密码（auth）")
        if params.get("obfs"):
            raise XrayError("Xray 暂不支持 hysteria2 的 obfs 参数，请换一个不带 obfs 的节点")
        tls = {"serverName": sni or host, "alpn": [a.strip() for a in (params.get("alpn") or "h3").split(",") if a.strip()]}
        if _truthy(params.get("insecure")) or _truthy(params.get("allowinsecure")):
            tls["allowInsecure"] = True
        st = {"method": "hysteria", "security": "tls", "tlsSettings": tls,
              "hysteriaSettings": {"version": 2, "auth": auth}}
        return _node({"protocol": "hysteria",
                      "settings": {"version": 2, "address": host, "port": port},
                      "streamSettings": st}, "hysteria2", host, port, name, "hysteria", "tls")

    if scheme in ("wireguard", "wg"):
        secret = auth_user or params.get("privatekey") or params.get("secretkey") or ""
        if not secret:
            raise XrayError("wireguard 链接缺少客户端私钥（wireguard://私钥@服务器:端口）")
        public = _pick(params, "publickey", "public-key", "peerpublickey")
        if not public:
            raise XrayError("wireguard 链接缺少服务器公钥（?publickey=…）")
        addresses = [a.strip() for a in (params.get("address") or "10.0.0.2/32").split(",") if a.strip()]
        peer = {"endpoint": f"{host}:{port}", "publicKey": public, "allowedIPs": ["0.0.0.0/0", "::/0"]}
        if params.get("psk") or params.get("presharedkey"):
            peer["preSharedKey"] = params.get("psk") or params.get("presharedkey")
        settings = {"secretKey": secret, "address": addresses, "peers": [peer], "noKernelTun": True}
        if params.get("mtu"):
            try:
                settings["mtu"] = int(params["mtu"])
            except (TypeError, ValueError):
                raise XrayError("wireguard 的 mtu 必须是数字")
        if params.get("reserved"):
            try:
                settings["reserved"] = [int(x) for x in params["reserved"].split(",")][:3]
            except ValueError:
                raise XrayError("wireguard 的 reserved 应该是 3 个用逗号分隔的数字")
        dns = [d.strip() for d in (params.get("dns") or params.get("remotedns") or "").split(",") if d.strip()]
        if dns:
            settings["remoteDNS"] = dns
        return _node({"protocol": "wireguard", "settings": settings}, "wireguard", host, port, name)

    raise XrayError(f"暂不支持 {scheme}:// 链接")


def _normalize_stream(st: dict) -> dict:
    """兼容老配置里 network / tcpSettings 的写法，转成 v26 的 method 形式。"""
    if not isinstance(st, dict):
        raise XrayError("streamSettings 必须是 JSON 对象")
    st = json.loads(json.dumps(st))
    if "method" not in st and "network" in st:
        net = str(st.pop("network")).lower()
        mapping = {"tcp": "raw", "ws": "websocket", "kcp": "mkcp", "splithttp": "xhttp"}
        st["method"] = mapping.get(net, net)
        if "tcpSettings" in st:
            st["rawSettings"] = st.pop("tcpSettings")
    if "security" not in st:
        st["security"] = "none"
    if st.get("method") in ("tcp",):
        st["method"] = "raw"
    if st.get("method") == "ws":
        st["method"] = "websocket"
    if st.get("method") in ("http", "h2", "quic"):
        raise XrayError(f"Xray 新版已经不支持「{st.get('method')}」传输，请在 JSON 里改成 xhttp / websocket 等")
    return st


def _parse_outbound_json(link: str) -> dict:
    try:
        doc = json.loads(link)
    except Exception as e:
        raise XrayError("粘贴的 JSON 解析失败：" + str(e)) from e
    if not isinstance(doc, dict):
        raise XrayError("请粘贴一个 JSON 对象，例如 {\"protocol\":\"vless\",\"settings\":{…},\"streamSettings\":{…}}")
    if "outbound" in doc and isinstance(doc["outbound"], dict):
        doc = doc["outbound"]
    elif "outbounds" in doc and isinstance(doc["outbounds"], list) and doc["outbounds"]:
        doc = doc["outbounds"][0]
    if not isinstance(doc, dict):
        raise XrayError("outbounds 的第一项必须是 JSON 对象")
    protocol = str(doc.get("protocol") or "").strip()
    if protocol not in ("vless", "vmess", "trojan", "shadowsocks", "socks", "http",
                        "wireguard", "hysteria", "masque"):
        raise XrayError("JSON 里的 protocol 必须是 vless / vmess / trojan / shadowsocks / socks / http / wireguard / hysteria / masque")
    settings = doc.get("settings")
    if not isinstance(settings, dict):
        raise XrayError("JSON 里缺少 settings 对象")
    outbound = {"protocol": protocol, "settings": settings}
    st = doc.get("streamSettings")
    if st is not None:
        outbound["streamSettings"] = _normalize_stream(st)
    address = settings.get("address")
    # wireguard 的 settings.address 是「本机接口地址」列表，服务器地址在
    # peers[].endpoint 里；不能拿地址列表当 host，否则生成的出站配置是坏的。
    host = str(address or "") if isinstance(address, str) else ""
    try:
        port = int(settings.get("port") or 0)
    except (TypeError, ValueError):
        raise XrayError("JSON 里的 settings.port 必须是数字")
    peers = settings.get("peers")
    if (protocol == "wireguard" or not host) and isinstance(peers, list) and peers:
        first = peers[0] if isinstance(peers[0], dict) else {}
        endpoint = str(first.get("endpoint") or "")
        if endpoint:
            host, port = _split_host_port(endpoint)
    if not host or not (1 <= port <= 65535):
        raise XrayError("JSON 的 settings 里找不到有效的服务器地址或端口")
    return _node(outbound, protocol, host, port, str(doc.get("tag") or host),
                 (outbound.get("streamSettings") or {}).get("method", ""),
                 (outbound.get("streamSettings") or {}).get("security", ""))


def parse_link(link: str) -> dict:
    link = (link or "").strip()
    if not link:
        raise XrayError("请粘贴节点链接")
    if len(link) > 8000:
        raise XrayError("节点链接太长")
    if link.startswith("{"):
        return _parse_outbound_json(link)
    scheme = link.split("://", 1)[0].lower() if "://" in link else ""
    if scheme == "ss":
        return _parse_ss(link)
    if scheme == "vmess":
        raw = _b64(link[len("vmess://"):])
        try:
            cfg = json.loads(raw.decode("utf-8", "ignore"))
        except Exception as e:
            raise XrayError("vmess 链接内容不是有效的 JSON") from e
        if not isinstance(cfg, dict) or not cfg.get("add"):
            raise XrayError("vmess 链接缺少服务器地址")
        host = str(cfg.get("add", "")).strip()
        try:
            port = int(str(cfg.get("port", "0")).strip() or 0)
        except ValueError:
            raise XrayError("vmess 链接端口不是数字")
        uid = str(cfg.get("id", "")).strip()
        if not host or not (1 <= port <= 65535) or not uid:
            raise XrayError("vmess 链接缺少地址 / 端口 / id")
        params = {k.lower(): str(v) for k, v in cfg.items() if v not in (None, "")}
        params.setdefault("path", str(cfg.get("path", "") or "/"))
        params["servicename"] = str(cfg.get("path", "") or "")
        st = _stream_settings(str(cfg.get("net", "tcp")), "tls" if cfg.get("tls") in ("tls", "reality") else "none",
                              params, str(cfg.get("sni", "")), str(cfg.get("host", "")), host)
        if str(cfg.get("tls", "")).lower() == "reality":
            st["security"] = "reality"
            st["realitySettings"] = {
                "serverName": str(cfg.get("sni", "") or host),
                "fingerprint": str(cfg.get("fp", "") or "chrome"),
                "password": str(cfg.get("pbk", "") or ""),
                "shortId": str(cfg.get("sid", "") or ""),
            }
            if cfg.get("spx"):
                st["realitySettings"]["spiderX"] = str(cfg["spx"])
        settings = {"address": host, "port": port, "id": uid,
                    "security": str(cfg.get("scy", "auto") or "auto")}
        return _node({"protocol": "vmess", "settings": settings, "streamSettings": st},
                     "vmess", host, port, str(cfg.get("ps", "") or host),
                     st.get("method", ""), st.get("security", ""))

    if scheme not in ("vless", "trojan", "ss", "socks", "socks5", "socks5h", "http", "https",
                      "hysteria2", "hy2", "wireguard", "wg"):
        raise XrayError("支持 vless / vmess / trojan / ss / socks / http(s) / hysteria2 / wireguard 链接，或直接粘贴 outbound JSON")
    return _parse_uri_link(link)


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


def _validate_config(path: Path) -> None:
    """用 xray run -test 校验生成的配置；老版本不认这个参数时跳过。"""
    if not installed():
        return
    try:
        proc = subprocess.run([str(BIN), "run", "-test", "-c", str(path)],
                              capture_output=True, text=True, timeout=15, check=False)
    except Exception:
        return
    out = ((proc.stdout or "") + (proc.stderr or "")).strip()
    if proc.returncode == 0:
        return
    if "flag provided but not defined" in out or "unknown flag" in out:
        return
    raise XrayError("生成的配置没有通过 Xray 自检：" + (out[-400:] or f"退出码 {proc.returncode}"))


def import_node(link: str, socks_port: int = DEFAULT_SOCKS_PORT, http_port: int = DEFAULT_HTTP_PORT) -> dict:
    if not installed():
        raise XrayError("还没有安装 Xray，请先点「安装」")
    parsed = parse_link(link)
    if socks_port == http_port:
        raise XrayError("SOCKS 端口和 HTTP 端口不能一样")
    for p in (socks_port, http_port):
        if not (1024 <= p <= 65535):
            raise XrayError("端口需要在 1024-65535 之间（避开系统保留端口）")
    cfg = build_config(parsed["outbound"], socks_port, http_port)
    _prepare_root()
    tmp = ROOT / "config.pending.json"
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        _validate_config(tmp)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    was_running = bool(_read_pid())
    if was_running:
        stop()
    os.replace(tmp, CONFIG)
    _private(CONFIG)
    NODE.write_text(json.dumps({
        "protocol": parsed["protocol"],
        "host": parsed["host"],
        "port": parsed["port"],
        "name": parsed["name"],
        "transport": parsed.get("transport", ""),
        "security": parsed.get("security", ""),
        "socks_port": socks_port,
        "http_port": http_port,
        "imported_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    _private(NODE)
    result = {"ok": True, "node": parsed["name"] or parsed["host"], "protocol": parsed["protocol"],
              "transport": parsed.get("transport", ""), "security": parsed.get("security", ""),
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
    socks_port = _safe_port(node.get("socks_port"), DEFAULT_SOCKS_PORT)
    http_port = _safe_port(node.get("http_port"), DEFAULT_HTTP_PORT)
    for p, label in ((socks_port, "SOCKS"), (http_port, "HTTP")):
        if not _port_free(p):
            raise XrayError(f"{label} 端口 {p} 已被占用，请在面板里换一个端口后重新导入节点")
    _prepare_root()
    log = LOGFILE.open("ab")
    _private(LOGFILE)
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
        _private(NODE)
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
        import logging
        logging.getLogger("myblog").exception("Xray 自启失败（不影响博客本体）")


async def test(port: Optional[int] = None, scheme: str = "socks5h", timeout: float = 12.0) -> dict:
    """通过本机 Xray 的 socks/http 入站访问 Telegram API，验证是否真的能出去。"""
    if not installed():
        raise XrayError("还没有安装 Xray")
    node = _read_node()
    socks_port = _safe_port(port or node.get("socks_port"), DEFAULT_SOCKS_PORT)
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
