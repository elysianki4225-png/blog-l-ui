"""安全工具：密码哈希（PBKDF2）、会话令牌、IP 脱敏/标记、IP/CIDR 解析与封禁匹配"""
from typing import Optional
import hashlib
import hmac
import ipaddress
import re
import secrets
from datetime import datetime, timedelta, timezone

from .config import get_secret_key

PBKDF2_ITER = 210_000
_ALGO = "pbkdf2_sha256"


# ---------- 密码 ----------
def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITER)
    return f"{_ALGO}${PBKDF2_ITER}${salt.hex()}${dk.hex()}"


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
    """同一访客 48h 内稳定的匿名标识（不含 IP 原文），用于关联封禁对象。"""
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


def ip_is_blocked(ip: str, db_connect) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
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

