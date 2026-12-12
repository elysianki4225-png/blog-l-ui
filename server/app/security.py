"""安全工具：密码哈希（PBKDF2）、会话令牌、IP 脱敏/标记、IP/CIDR 解析与封禁匹配、本机/内网地址识别"""
from typing import Optional
import hashlib
import hmac
import ipaddress
import os
import re
import secrets
import socket
import struct
import threading
import time
from datetime import datetime, timedelta, timezone

from .config import get_secret_key

PBKDF2_ITER = 210_000
_ALGO = "pbkdf2_sha256"


# ---------- 密码 ----------
def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITER)
    return f"{_ALGO}${PBKDF2_ITER}${salt.hex()}${dk.hex()}"


# 登录时即使用户名不存在也做一次同成本的 PBKDF2，避免通过响应时间枚举管理员账号。
# 只在模块加载时生成一次；随机密码本身不会保存，也不用于任何真实账号。
_DUMMY_PASSWORD_HASH = hash_password(secrets.token_hex(32))


def dummy_password_hash() -> str:
    return _DUMMY_PASSWORD_HASH


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, iters, salt_hex, hash_hex = stored.split("$")
        if algo != _ALGO:
            return False
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), int(iters))
        return hmac.compare_digest(dk.hex(), hash_hex)
    except Exception:
        return False


# ---------- 会话令牌 ----------
def new_session_token() -> tuple[str, str]:
    token = secrets.token_urlsafe(40)
    return token, hashlib.sha256(token.encode("utf-8")).hexdigest()


def session_token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


# ---------- UTC 时间 ----------
def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso_now() -> str:
    return utcnow().strftime("%Y-%m-%dT%H:%M:%S")


def iso_in(hours: int = 0, days: int = 0, minutes: int = 0) -> str:
    return (utcnow() + timedelta(hours=hours, days=days, minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%S")


def today_str() -> str:
    return utcnow().strftime("%Y-%m-%d")


# ---------- IP 脱敏 ----------
def mask_ip(ip: str) -> str:
    """管理员不可见完整 IP：IPv4 仅显示前两段，IPv6 仅显示前两段hextet。"""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return "未知地址"
    if addr.version == 4:
        parts = ip.split(".")
        return f"{parts[0]}.{parts[1]}.*.*"
    parts = addr.exploded.split(":")
    return f"{parts[0]}:{parts[1]}:*:*:*:*:*:*"


def ip_tag(ip: str) -> str:
    """同一自然日内稳定的匿名标识（不含 IP 原文），用于关联封禁对象。"""
    day = utcnow().strftime("%Y-%m-%d")
    digest = hmac.new(get_secret_key().encode(), f"{ip}|{day}".encode(), hashlib.sha256).hexdigest()
    return digest[:8]


# ---------- IP / CIDR 解析 ----------
_cidr_re = re.compile(r"^[0-9a-fA-F:.\/]+$")


def normalize_ip_or_cidr(text: str) -> Optional[str]:
    """把 '1.2.3.4' -> '1.2.3.4/32'，校验并规范化 CIDR；非法返回 None。"""
    text = (text or "").strip()
    if not text or not _cidr_re.match(text):
        return None
    try:
        if "/" in text:
            net = ipaddress.ip_network(text, strict=False)
        else:
            addr = ipaddress.ip_address(text)
            net = ipaddress.ip_network(f"{addr}/{'32' if addr.version == 4 else '128'}", strict=False)
        return str(net)
    except ValueError:
        return None


def parse_block_list(text: str) -> tuple[list[str], list[str]]:
    """批量解析：每行一个 IP/CIDR，支持 # 注释。返回 (合法列表, 非法行)。"""
    ok, bad = [], []
    for raw in (text or "").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        norm = normalize_ip_or_cidr(line)
        if norm:
            if norm not in ok:
                ok.append(norm)
        else:
            bad.append(line)
    return ok, bad


_block_nets: list[tuple[str, ipaddress._BaseNetwork]] = []  # type: ignore[name-defined]
_block_loaded_at = 0.0
_BLOCK_CACHE_TTL = 30.0


def blocklist(db_connect) -> list[tuple[str, object]]:
    global _block_nets, _block_loaded_at
    import time

    now = time.time()
    if now - _block_loaded_at < _BLOCK_CACHE_TTL:
        return _block_nets
    with db_connect() as conn:
        rows = conn.execute("SELECT cidr FROM ip_blocks").fetchall()
    nets = []
    for r in rows:
        try:
            nets.append((r["cidr"], ipaddress.ip_network(r["cidr"], strict=False)))
        except ValueError:
            continue
    _block_nets = nets
    _block_loaded_at = now
    return nets


def invalidate_blocklist() -> None:
    global _block_loaded_at
    _block_loaded_at = 0.0


# ---------- 本机 / 内网地址（服务器自己不算访客） ----------
# 这些地址进来的请求只可能是本机自检、Caddy 健康检查、内网设备或代理回环，
# 不该写进「访客日志」，更不该参与恶意评分 / 自动封禁。
_SELF_TTL = 300.0
_self_cache: dict = {"at": 0.0, "ips": set()}
_self_extra: set[str] = set()
_self_lock = threading.Lock()
_SELF_ENV = "MYBLOG_SELF_IPS"


def _iface_ips() -> set[str]:
    """枚举本机网卡地址。VPS 的公网 IP 常常直接配在 eth0 上，必须算作「自己」。"""
    out: set[str] = {"127.0.0.1", "::1"}
    # IPv4：ioctl(SIOCGIFADDR)，不依赖 psutil / ip 命令
    try:
        import fcntl  # Linux / macOS；其它平台没有就跳过
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            for _idx, name in socket.if_nameindex():
                try:
                    ifreq = struct.pack("256s", name.encode("utf-8")[:15])
                    res = fcntl.ioctl(sock.fileno(), 0x8915, ifreq)  # SIOCGIFADDR
                    out.add(socket.inet_ntoa(res[20:24]))
                except Exception:
                    continue
    except Exception:
        pass
    # IPv6：Linux 的 /proc 比 ioctl 简单可靠
    try:
        with open("/proc/net/if_inet6", "r", encoding="ascii") as fh:
            for line in fh:
                raw = (line.split() or [""])[0]
                if len(raw) == 32:
                    out.add(socket.inet_ntop(socket.AF_INET6, bytes.fromhex(raw)))
    except Exception:
        pass
    # 主机名解析兜底（部分系统的主网卡只体现在 hostname 里）
    try:
        for _family, _type, _proto, _canon, sockaddr in socket.getaddrinfo(socket.gethostname(), None):
            if sockaddr and sockaddr[0]:
                out.add(str(sockaddr[0]).split("%", 1)[0])
    except Exception:
        pass
    for item in (os.environ.get(_SELF_ENV) or "").replace(";", ",").split(","):
        item = item.strip()
        if item:
            try:
                out.add(str(ipaddress.ip_address(item)))
            except ValueError:
                continue
    return out


def _setting_ips() -> set[str]:
    """后台探测到的公网 IP 也记在这里（settings.server_public_ip），重启后仍然生效。"""
    out: set[str] = set()
    try:
        from . import common
        raw = common.get_setting("server_public_ip", "") or ""
    except Exception:
        raw = ""
    for item in raw.replace(";", ",").split(","):
        item = item.strip()
        if item:
            try:
                out.add(str(ipaddress.ip_address(item)))
            except ValueError:
                continue
    return out


def self_ips() -> set[str]:
    """本机地址 + 显式登记的公网出口 IP（缓存 5 分钟，避免每个请求都枚举网卡）。"""
    now = time.time()
    with _self_lock:
        if _self_cache["ips"] and now - _self_cache["at"] < _SELF_TTL:
            return set(_self_cache["ips"])
    ips = _iface_ips() | _setting_ips()
    with _self_lock:
        ips |= set(_self_extra)
        _self_cache["ips"] = set(ips)
        _self_cache["at"] = now
    return ips


def remember_self_ip(ip: str) -> None:
    """把探测到的服务器公网 IP 加进忽略名单（调用方最好同时写 settings 持久化）。"""
    try:
        addr = str(ipaddress.ip_address((ip or "").strip()))
    except ValueError:
        return
    with _self_lock:
        _self_extra.add(addr)
        _self_cache["ips"].add(addr)
        _self_cache["at"] = time.time()


def _addr(ip: str):
    """解析 IP；IPv4-mapped IPv6（::ffff:1.2.3.4）按 IPv4 处理，否则会误判成私网。

    同时去掉代理有时会附带的方括号（``[::1]``）和 zone id。
    """
    raw = (ip or "").strip().split("%", 1)[0].strip().strip("[]")
    addr = ipaddress.ip_address(raw)
    if addr.version == 6 and addr.ipv4_mapped:
        return addr.ipv4_mapped
    return addr


def is_internal_ip(ip: str) -> bool:
    """回环 / 私网 / 链路本地 / 保留地址：都不是真正的公网访客。"""
    try:
        addr = _addr(ip)
    except ValueError:
        return False
    if (addr.is_private or addr.is_loopback or addr.is_link_local
            or addr.is_multicast or addr.is_reserved or addr.is_unspecified):
        return True
    # 部分 Python 版本不把 CGNAT 算进 is_private
    if addr.version == 4 and addr in ipaddress.ip_network("100.64.0.0/10"):
        return True
    return False


def is_self_ip(ip: str) -> bool:
    """这个 IP 是不是本机自己（含本机公网 IP、回环和内网地址）。"""
    if is_internal_ip(ip):
        return True
    try:
        return str(_addr(ip)) in self_ips()
    except ValueError:
        return False


def purge_self_visits() -> dict:
    """清掉历史里误记的本机 / 内网记录，并撤回对应的自动封禁。

    只删除「内网 / 本机」来源的明细和它贡献的统计，不影响真实访客；
    同一 IP 的访问只减一次，重复启动不会把统计减成负数。
    """
    from . import db

    result = {"ips": 0, "visits": 0, "pageviews": 0, "blocks": 0}
    targets: list[str] = []
    try:
        with db.connect() as conn:
            rows = conn.execute("SELECT DISTINCT ip_raw FROM visit_log").fetchall()
        for row in rows:
            ip = str(row["ip_raw"] or "")
            if is_self_ip(ip):
                targets.append(ip)
    except Exception:
        return result

    for ip in targets:
        try:
            with db.connect() as conn:
                pv = conn.execute(
                    "SELECT day, COUNT(*) AS c FROM visit_log "
                    "WHERE ip_raw = ? AND malicious = 0 AND (path = '/' OR path LIKE '/post/%') "
                    "GROUP BY day", (ip,)).fetchall()
                pageviews = 0
                for row in pv:
                    count = int(row["c"] or 0)
                    pageviews += count
                    conn.execute(
                        "UPDATE stats_daily SET visits = MAX(0, visits - ?) WHERE day = ?",
                        (count, row["day"]))
                if pageviews:
                    conn.execute(
                        "UPDATE counters SET value = MAX(0, value - ?) WHERE key = 'total_visits'",
                        (pageviews,))
                # _log_blocked 写的「被拦」日志从来没有累计到 geo_daily，扣减时要排除，
                # 否则会把同一天同国家的真实访客数一起扣少。
                geo_rows = conn.execute(
                    "SELECT v.day AS day, COALESCE(g.country_code, '') AS cc, "
                    "       COUNT(*) AS c, COALESCE(SUM(v.malicious), 0) AS m "
                    "FROM visit_log v LEFT JOIN visit_geo g ON g.ip_raw = v.ip_raw "
                    "WHERE v.ip_raw = ? "
                    "  AND COALESCE(v.reasons, '') NOT LIKE '防扒站：%' "
                    "  AND COALESCE(v.reasons, '') NOT LIKE '扫描器 UA：%' "
                    "  AND COALESCE(v.reasons, '') NOT LIKE '微信/QQ%' "
                    "  AND COALESCE(v.reasons, '') NOT LIKE '链接预览抓取：%' "
                    "GROUP BY v.day, COALESCE(g.country_code, '')",
                    (ip,)).fetchall()
                for row in geo_rows:
                    if not row["cc"] or row["cc"] == "??":
                        continue
                    conn.execute(
                        "UPDATE geo_daily SET requests = MAX(0, requests - ?), "
                        "malicious = MAX(0, malicious - ?) "
                        "WHERE day = ? AND country_code = ?",
                        (int(row["c"] or 0), int(row["m"] or 0), row["day"], row["cc"]))
                cur = conn.execute("DELETE FROM visit_log WHERE ip_raw = ?", (ip,))
                conn.execute("DELETE FROM visit_geo WHERE ip_raw = ?", (ip,))
                conn.commit()
                result["ips"] += 1
                result["visits"] += max(0, int(cur.rowcount or 0))
                result["pageviews"] += pageviews
        except Exception:
            continue

    # LAN 不是一个国家，地图上不该留这个桶；内网 / 本机明细已删，聚合也一起清掉
    try:
        with db.connect() as conn:
            conn.execute("DELETE FROM geo_daily WHERE country_code = 'LAN'")
            conn.commit()
    except Exception:
        pass

    # 历史自动封禁里如果封到了本机 / 内网，一并撤回，避免修好日志后还被挡在门外
    try:
        with db.connect() as conn:
            rows = conn.execute(
                "SELECT id, cidr FROM ip_blocks WHERE created_by = 'auto'").fetchall()
            for row in rows:
                try:
                    net = ipaddress.ip_network(str(row["cidr"]), strict=False)
                except ValueError:
                    continue
                if is_self_ip(str(net.network_address)):
                    conn.execute("DELETE FROM ip_blocks WHERE id = ?", (row["id"],))
                    result["blocks"] += 1
            conn.commit()
        if result["blocks"]:
            invalidate_blocklist()
    except Exception:
        pass
    return result


def ip_is_blocked(ip: str, db_connect) -> bool:
    # 必须走 _addr：CF / Uvicorn 可能传进来 [::ffff:1.2.3.4] 或带 zone id 的
    # 地址；直接用 ipaddress.ip_address 会解析失败，IPv4 封禁就被绕过了。
    try:
        addr = _addr(ip)
    except ValueError:
        return False
    for _, net in blocklist(db_connect):
        try:
            if addr.version == net.version and addr in net:  # type: ignore[operator]
                return True
        except TypeError:
            continue
    return False


# ---------- 可疑访问评分 ----------
_SUSPICIOUS_PATHS = (
    "/.env", "/.git", "/wp-admin", "/wp-login", "/phpmyadmin", "/phpinfo",
    "/.aws", "/.ssh", "/config.php", "/web.config", "/vendor/phpunit",
    "/cgi-bin", "/actuator", "/boaform", "/.well-known/security",
)


def score_request(path: str, status: int, ua: str) -> tuple[int, list[str]]:
    score, reasons = 0, []
    p = (path or "").lower()
    for sig in _SUSPICIOUS_PATHS:
        if sig in p:
            score += 4
            reasons.append(f"扫描特征路径 {sig}")
            break
    if p.endswith((".php", ".asp", ".aspx", ".jsp", ".cgi")):
        score += 2
        reasons.append("脚本后缀探测")
    if status in (400, 401, 403):
        score += 1
        reasons.append(f"异常状态 {status}")
    elif status == 404:
        score += 1
        reasons.append("不存在的路径")
    ua_l = (ua or "").lower()
    if any(t in ua_l for t in ("sqlmap", "nikto", "nmap", "masscan", "zgrab", "gobuster", "dirbuster", "wpscan")):
        score += 5
        reasons.append("扫描器 User-Agent")
    if not ua_l.strip():
        score += 1
        reasons.append("空 UA")
    return score, reasons

# ---------- 客户端画像：扫描器 / 链接预览 / 普通浏览器 ----------
# 高精度规则：只有明确自报家门的扫描器才会命中，正常浏览器不会误伤。
SCANNER_UA_SIGNS = (
    "sqlmap", "nikto", "nmap", "masscan", "zmap", "zgrab", "gobuster", "dirbuster",
    "dirsearch", "ffuf", "feroxbuster", "wpscan", "nuclei", "acunetix", "netsparker",
    "openvas", "w3af", "jaeles", "whatweb", "xray", "appscan", "awvs", "crawler4j",
    "fofa", "shodan", "censys", "binaryedge", "nuclei-bot",
    # 注意：python-requests / go-http-client / axios 这类通用客户端一律不列，
    # 很多正常脚本也用它们，列进来会误伤。
)

# 链接预览抓取（Facebook / Twitter / Telegram / Slack 等）：只做记录，默认不拦。
PREVIEW_UA_SIGNS = (
    "facebookexternalhit", "twitterbot", "telegrambot", "whatsapp", "slackbot",
    "discordbot", "linkedinbot", "pinterest", "skypeuripreview", "bingpreview",
    "redditbot", "embedly", "quora link preview", "vkshare", "outbrain",
    "mastodon", "iframely", "pingdom", "uptimerobot",
)

# 腾讯系（微信 / QQ）链接预览：同一个 UA 家族里既有真人也有一秒抓一次的预览机器人，
# 只能靠请求特征区分，所以默认不拦，交给管理员自己开。
TENCENT_UA_SIGNS = ("micromessenger", "qq/", "qqbrowser", "sqqbrowser", "wechat")


def _headers_get(headers, name: str) -> str:
    try:
        if hasattr(headers, "get"):
            value = headers.get(name, "")
            if isinstance(value, str):
                return value
    except Exception:
        pass
    return ""


def looks_like_link_preview(headers) -> bool:
    """判断是不是「一次性抓取预览」而不是真人浏览器。

    真人浏览器一定会带 Cookie 或 Accept-Language；预览机器人通常都没有，
    并且只发 HEAD 或 Accept: */*。三条同时成立才算，尽量避免误伤。
    """
    purpose = " ".join([
        _headers_get(headers, "x-purpose"),
        _headers_get(headers, "purpose"),
        _headers_get(headers, "sec-purpose"),
    ]).lower()
    if "prefetch" in purpose or "preview" in purpose:
        return True
    if _headers_get(headers, "cookie"):
        return False
    if _headers_get(headers, "accept-language"):
        return False
    accept = _headers_get(headers, "accept").strip().lower()
    return accept in ("", "*/*")


def detect_scanner(headers) -> Optional[str]:
    """明确自报扫描器 UA 的请求。返回命中的特征（用于写日志）。"""
    ua = _headers_get(headers, "user-agent").lower()
    if not ua:
        return None
    for sign in SCANNER_UA_SIGNS:
        if sign in ua:
            return sign
    return None


def detect_preview(headers) -> Optional[str]:
    """链接预览抓取：区分普通平台预取 与 腾讯系（微信/QQ）预取。"""
    if not looks_like_link_preview(headers):
        return None
    ua = _headers_get(headers, "user-agent").lower()
    for sign in TENCENT_UA_SIGNS:
        if sign in ua:
            return "tencent"
    for sign in PREVIEW_UA_SIGNS:
        if sign in ua:
            return sign
    return None

