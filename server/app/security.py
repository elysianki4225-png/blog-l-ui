"""安全工具：密码哈希（PBKDF2）、会话令牌、IP 脱敏/标记、IP/CIDR 解析与封禁匹配、本机/内网地址识别"""
from typing import Optional
import hashlib
import json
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
from .shared_limits import SharedWindow

# 明确限定访客指纹采集范围：不保存 Cookie、Authorization、Referer 或任意自定义头。
# 只保留相对稳定的浏览器/设备特征；Accept 与 Sec-Fetch 会随导航/Beacon 类型变化，不作为设备指纹字段。
FINGERPRINT_HEADERS = (
    "user-agent", "accept-language", "sec-ch-ua", "sec-ch-ua-mobile",
    "sec-ch-ua-platform", "sec-ch-ua-platform-version", "sec-ch-ua-model",
    "sec-ch-ua-arch", "sec-ch-ua-bitness", "sec-ch-ua-full-version",
    "sec-ch-ua-full-version-list", "sec-ch-ua-wow64", "sec-ch-prefers-color-scheme",
    "sec-ch-prefers-reduced-motion", "sec-ch-prefers-reduced-transparency",
    "sec-ch-viewport-width", "sec-ch-dpr", "viewport-width", "dnt", "sec-gpc",
)


def browser_fingerprint(headers: dict) -> str:
    """Serialize an allowlisted browser-header profile, bounded to 3 KiB per event."""
    result = {}
    for name in FINGERPRINT_HEADERS:
        value = headers.get(name)
        if not isinstance(value, str) or not value:
            continue
        value = re.sub(r"[\x00-\x1f\x7f]", " ", value)[:256]
        result[name] = value
        serialized = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
        if len(serialized.encode("utf-8")) > 3072:
            result.pop(name, None)
            continue
    return json.dumps(result, ensure_ascii=False, separators=(",", ":"))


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
    """默认展示值：IPv4 仅显示前两段，IPv6 仅显示前两段 hextet。

    后台「访客 IP 脱敏」关闭时，展示层直接使用 ip_raw，不修改这里；
    visit_log.ip_mask 始终保存脱敏值，便于随时重新隐藏。
    """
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
    """枚举本机网卡地址。VPS 的公网 IP 常常直接配在 eth0 上，必须算作「自己」。

    只做有界的本机系统调用（ioctl / 读 /proc / 环境变量），绝不做 DNS——
    主机名解析放在 _hostname_ips() 里由后台线程执行，见 self_ips()。
    """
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
    for raw_item in (os.environ.get(_SELF_ENV) or "").replace(";", ",").split(","):
        item = raw_item.strip()
        if item:
            try:
                out.add(str(ipaddress.ip_address(item)))
            except ValueError:
                continue
    return out


def _hostname_ips() -> set[str]:
    """主机名解析兜底（部分系统的主网卡只体现在 hostname 里）。

    只在后台刷新线程里调用：getaddrinfo 走系统解析器，坏 DNS / 不可达的
    resolver 会让它卡 5–20 秒，绝不能在请求路径上同步执行。
    """
    out: set[str] = set()
    try:
        for _family, _type, _proto, _canon, sockaddr in socket.getaddrinfo(socket.gethostname(), None):
            if sockaddr and sockaddr[0]:
                out.add(str(sockaddr[0]).split("%", 1)[0])
    except Exception:
        pass
    return out


def _setting_ips() -> set[str]:
    """后台探测到的公网 IP 也记在这里（settings.server_public_ip），重启后仍然生效。"""
    out: set[str] = set()
    try:
        from . import common
        raw = common.get_setting("server_public_ip", "") or ""
    except Exception:
        raw = ""
    for raw_item in raw.replace(";", ",").split(","):
        item = raw_item.strip()
        if item:
            try:
                out.add(str(ipaddress.ip_address(item)))
            except ValueError:
                continue
    return out


def self_ips() -> set[str]:
    """本机地址 + 显式登记的公网出口 IP（后台线程每 5 分钟刷新一次）。

    请求路径上只读快照，绝不阻塞：旧实现每 5 分钟在请求里同步做一次
    getaddrinfo（主机名解析），resolver 不可达时会把整个 uvicorn 进程
    卡住 5–20 秒——表现为「全新安装后要点好几次才有反应」。现在过期时
    立即返回旧快照并让后台线程补一次完整枚举（含主机名解析）。
    """
    now = time.time()
    with _self_lock:
        cached = set(_self_cache["ips"])
        at = _self_cache["at"]
    if cached and now - at < _SELF_TTL:
        return cached
    # 过期：先用有界的本机系统调用即时补一拍（微秒级），并排队完整刷新。
    # 完全冷启动时这一拍就足以覆盖 eth0 公网 IP / 回环 / 环境变量。
    if not cached:
        with _self_lock:
            if not _self_cache["ips"]:
                _self_cache["ips"] = _iface_ips() | _setting_ips()
                _self_cache["at"] = now
            cached = set(_self_cache["ips"])
    _schedule_self_refresh()
    return cached


_self_refresh_scheduled = False


def _schedule_self_refresh() -> None:
    """排队一次完整刷新（含 DNS）；同一时间最多一个后台线程，不堆积。"""
    global _self_refresh_scheduled
    with _self_lock:
        if _self_refresh_scheduled:
            return
        _self_refresh_scheduled = True

    def _run() -> None:
        global _self_refresh_scheduled
        try:
            ips = _iface_ips() | _setting_ips() | _hostname_ips()
            with _self_lock:
                ips |= set(_self_extra)
                _self_cache["ips"] = set(ips)
                _self_cache["at"] = time.time()
        except Exception:
            pass
        finally:
            with _self_lock:
                _self_refresh_scheduled = False

    try:
        threading.Thread(target=_run, name="self-ips-refresh", daemon=True).start()
    except Exception:
        with _self_lock:
            _self_refresh_scheduled = False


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
    # 与 detect_scanner 共用同一份清单，避免两处名单漂移。
    # SCANNER_UA_SIGNS 在模块后方定义，调用时已经完成初始化。
    if any(t in ua_l for t in SCANNER_UA_SIGNS):
        score += 5
        reasons.append("扫描器 User-Agent")
    if not ua_l.strip():
        score += 1
        reasons.append("空 UA")
    return score, reasons


# ---------- 智能自动封禁：按 IP 聚合，而不是看单次请求 ----------
# 旧逻辑「单请求评分 >= 6 就封」很容易被一个扫描请求触发，也挡不住慢速
# 目录扫描。这里把最近 15 分钟的日志聚合成几个可解释的信号：
#   * 高频访问（窗口内请求数）
#   * 敏感路径 / 脚本后缀命中次数
#   * 路径分散度（目录扫描通常比正常阅读更分散）
#   * 扫描器 UA、空 UA、4xx 比例
#   * 机房 / 代理 / 移动网络画像（来自 geo 缓存；没有画像时不影响判定）
# 只有总分和最少请求数同时达标才封，避免「一个 404 就封」和「正常读者
# 短时间刷新几页就被封」。
AUTO_BLOCK_WINDOW_MINUTES = 15
_AUTO_EVAL_MIN_REQUESTS = 6
# 跨进程计数：多 worker 下 IP 请求数不会各自归零；独立命名空间防串台。
_AUTO_TRAFFIC = SharedWindow("auto-traffic")
_AUTO_EVAL_GATE = SharedWindow("auto-eval")


def auto_block_due(ip: str) -> bool:
    """这个 IP 是否值得做一次聚合判定。

    进程内先数请求，只有达到最少请求数才查库；同一 IP 最多 5 秒查一次，
    被高频扫描时也不会每个请求都做一次 SQL 聚合。
    """
    try:
        if _AUTO_TRAFFIC.hit(ip, window=AUTO_BLOCK_WINDOW_MINUTES * 60) < _AUTO_EVAL_MIN_REQUESTS:
            return False
        # 同一 IP 每 5 秒最多触发一次聚合判定；也放进 SQLite，跨进程一致。
        return _AUTO_EVAL_GATE.hit(f"auto:{ip}", window=5.0) == 1
    except Exception:
        # 计数库暂时不可用时不要阻断访客；自动封禁是辅助手段，不是唯一闸门。
        import logging
        logging.getLogger("myblog").warning("自动封禁计数失败，本次跳过", exc_info=True)
        return False


def assess_ip(ip: str, window_minutes: int = AUTO_BLOCK_WINDOW_MINUTES) -> dict:
    """聚合最近窗口内的访客日志，返回是否应自动封禁及可解释的分数。"""
    from . import db

    cutoff = iso_in(minutes=-max(1, int(window_minutes)))
    with db.connect() as conn:
        total = int(conn.execute(
            "SELECT COUNT(*) AS c FROM visit_log WHERE ip_raw = ? AND ts >= ?",
            (ip, cutoff)).fetchone()["c"] or 0)
        rows = conn.execute(
            "SELECT path, ua, score, malicious, reasons FROM visit_log "
            "WHERE ip_raw = ? AND ts >= ? ORDER BY id DESC LIMIT 500",
            (ip, cutoff)).fetchall()
        profile = conn.execute(
            "SELECT is_hosting, is_proxy, is_mobile FROM visit_geo WHERE ip_raw = ?",
            (ip,)).fetchone()
    if total <= 0 or not rows:
        return {"block": False, "risk": 0, "requests": total, "sensitive": 0,
                "script": 0, "malicious": 0, "scanner": False, "hosting": False,
                "proxy": False, "mobile": False, "errors": 0,
                "window_minutes": window_minutes}

    sensitive = script = malicious = errors = empty_ua = 0
    scanner = False
    unique_paths: set[str] = set()
    for row in rows:
        path = str(row["path"] or "").lower()
        reasons = str(row["reasons"] or "")
        ua = str(row["ua"] or "").lower()
        unique_paths.add(path)
        if any(sig in path for sig in _SUSPICIOUS_PATHS):
            sensitive += 1
        if path.endswith((".php", ".asp", ".aspx", ".jsp", ".cgi")):
            script += 1
        if int(row["malicious"] or 0):
            malicious += 1
        if "不存在的路径" in reasons or "异常状态" in reasons:
            errors += 1
        if not ua.strip():
            empty_ua += 1
        if "扫描器 UA" in reasons or "扫描器 User-Agent" in reasons or any(sign in ua for sign in SCANNER_UA_SIGNS):
            scanner = True

    hosting = bool(profile and profile["is_hosting"] == 1)
    proxy = bool(profile and profile["is_proxy"] == 1)
    mobile = bool(profile and profile["is_mobile"] == 1)

    risk = 0
    if total >= 200:
        risk += 6
    elif total >= 80:
        risk += 4
    elif total >= 30:
        risk += 2
    elif total >= 12:
        risk += 1
    if sensitive >= 10:
        risk += 6
    elif sensitive >= 3:
        risk += 4
    elif sensitive >= 1:
        risk += 2
    if script >= 10:
        risk += 3
    elif script >= 3:
        risk += 2
    elif script >= 1:
        risk += 1
    if len(unique_paths) >= 40:
        risk += 3
    elif len(unique_paths) >= 15:
        risk += 1
    if scanner:
        risk += 4
    if malicious >= 10:
        risk += 4
    elif malicious >= 3:
        risk += 2
    if empty_ua >= 5 and empty_ua * 2 >= total:
        risk += 2
    if errors >= 10 and errors * 10 >= total * 6:
        risk += 2
    if hosting:
        risk += 3
    if proxy:
        risk += 2
    if mobile and not hosting:
        risk -= 1
    risk = max(0, risk)

    # 至少要有一种「攻击性」信号，不能仅因为机房 IP 访问多就封禁。
    aggressive = bool(sensitive or script or scanner or malicious >= 3 or errors >= 3)
    # 扫描器 UA + 连续敏感路径是极高置信度组合：等不到 12 次也应封，
    # 否则快速打完 6~11 个请求就停的扫描器会从窗口里溜掉。
    high_confidence = ((scanner and sensitive >= 3 and total >= 3)
                       or (sensitive >= 6 and total >= 6)
                       or (script >= 6 and errors >= 3 and total >= 6))
    block = high_confidence or (total >= 12 and risk >= 10 and aggressive)
    return {
        "block": block, "risk": risk, "requests": total, "sensitive": sensitive,
        "script": script, "malicious": malicious, "scanner": scanner,
        "hosting": hosting, "proxy": proxy, "mobile": mobile, "errors": errors,
        "window_minutes": max(1, int(window_minutes)),
    }


def auto_block_reason(verdict: dict) -> str:
    """把判定结果写成后台可见、可解释的封禁原因（不超过 200 字）。"""
    parts = [f"{verdict['window_minutes']} 分钟 {verdict['requests']} 次请求"]
    if verdict["sensitive"]:
        parts.append(f"敏感路径 {verdict['sensitive']} 次")
    if verdict["script"]:
        parts.append(f"脚本后缀 {verdict['script']} 次")
    if verdict["scanner"]:
        parts.append("扫描器 UA")
    if verdict["malicious"]:
        parts.append(f"风险请求 {verdict['malicious']} 次")
    if verdict.get("errors", 0) >= 3:
        parts.append(f"4xx {verdict['errors']} 次")
    if verdict["hosting"]:
        parts.append("机房/云 IP")
    if verdict["proxy"]:
        parts.append("代理特征")
    parts.append(f"风险分 {verdict['risk']}")
    return ("智能封禁（" + "；".join(parts) + "）")[:200]

# ---------- 客户端画像：扫描器 / 链接预览 / 普通浏览器 ----------
# 高精度规则：只有明确自报家门的扫描器才会命中，正常浏览器不会误伤。
SCANNER_UA_SIGNS = (
    "sqlmap", "nikto", "nmap", "masscan", "zmap", "zgrab", "gobuster", "dirbuster",
    "dirsearch", "ffuf", "feroxbuster", "wpscan", "nuclei", "acunetix", "netsparker",
    "openvas", "w3af", "jaeles", "whatweb", "xray", "appscan", "awvs", "crawler4j",
    "fofa", "shodan", "censys", "binaryedge", "nuclei-bot",
    # 国产安全扫描 / 云厂商巡检：明确自报家门才命中。
    "aliyunsecbot", "alibaba.security.heimdall", "dingtalkbot-securityservice",
    "baidu-yunguance-scanbot", "goby", "afrog", "vulmap", "pocassist",
    "crawlergo", "zoomeye", "quake", "hunter", "daydaymap", "0.zone",
    # 注意：python-requests / go-http-client / axios 这类通用客户端一律不列，
    # 很多正常脚本也用它们，列进来会误伤。
)

# 国产 App 内置浏览器的 UA 家族。和微信/QQ 一样，真人用户和平台预取常常共用
# 同一个 UA，不能仅凭 UA 拦截；必须先通过 looks_like_link_preview() 的请求头
# 特征（无 Cookie、无 Accept-Language、Accept 为空或 */*）确认是「一次性抓取」。
# 顺序很重要：飞书 UA 里也带 TTWebView，必须先判飞书再判字节系。
DOMESTIC_PREVIEW_UA_GROUPS = (
    ("dingtalk", ("dingtalk", "com.alibaba.android.rimet")),
    ("feishu", ("lark/", "larklocale", "channelname/feishu")),
    ("weibo", ("weibo (", "weibo__", "weibolite", "weibointl")),
    ("bytedance", ("newsarticle/", "aweme_", "appname/aweme",
                   "bytedancewebview", "ttwebview", "bytelocale/")),
    ("zhihu", ("zhihuhybrid",)),
    ("alipay", ("alipayclient", "alipaydefined", "aliapp(ap/")),
    ("quark", ("quark/", "quarkpc")),
    ("baidu", ("baiduboxapp", "baidubrowser", "bidubrowser")),
)

# 少数国产平台会为链接预览单独自报 UA。这类请求即使带了 Accept-Language
# 也可以直接认定是抓取，不需要再靠「无 Cookie」猜测。
DOMESTIC_PREVIEW_BOT_SIGNS = (
    ("qq-url-preview", "qq-preview"),
    ("dingtalkbot-linkservice", "dingtalk-preview"),
    # DingTalkBot-SecurityService 是安全扫描而非链接预览，只放在扫描器清单里，
    # 避免预览开关误把它当成「预览」。
    ("wechat-url-preview", "wechat-preview"),
    ("weixin-url-preview", "wechat-preview"),
)

# 写进访客日志时用的可读标签；未列出的通用预览 UA 直接显示原始特征。
PREVIEW_LABELS = {
    "tencent": "微信/QQ",
    "qq-preview": "QQ",
    "wechat-preview": "微信",
    "dingtalk-preview": "钉钉",
    "dingtalk": "钉钉",
    "feishu": "飞书",
    "weibo": "微博",
    "bytedance": "字节系（抖音/头条）",
    "zhihu": "知乎",
    "alipay": "支付宝",
    "quark": "夸克",
    "baidu": "百度 App",
}

# 链接预览抓取（Facebook / Twitter / Telegram / Slack 等）：只做记录，默认不拦。
PREVIEW_UA_SIGNS = (
    "facebookexternalhit", "twitterbot", "telegrambot", "whatsapp", "slackbot",
    "discordbot", "linkedinbot", "pinterest", "skypeuripreview", "bingpreview",
    "redditbot", "embedly", "quora link preview", "vkshare", "outbrain",
    "mastodon", "iframely", "pingdom", "uptimerobot",
)

# 腾讯系（微信 / QQ / 企业微信）链接预览：同一个 UA 家族里既有真人，也有一秒抓
# 一次的预览机器人，只能靠请求特征区分。默认不拦，交给管理员自己开。
TENCENT_UA_SIGNS = (
    "micromessenger", "windowswechat", "wechat/", "weixin", "wxwork",
    "qq/", "mqqbrowser", "qqbrowser", "sqqbrowser", "qbcore",
)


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

    真人浏览器一定会带 Cookie 或 Accept-Language；预览机器人通常都没有。
    在两者都缺失时，再看 Accept 和 Sec-Fetch-*：
      * `Accept` 为空或 `*/*` —— 典型的一次性预取；
      * 连 `Sec-Fetch-Mode` / `Sec-Fetch-Site` / `Sec-CH-UA` 都没有 —— 不是现代
        浏览器导航请求，更像服务端抓取（有些微信/QQ 预览会发 text/html）。
    这样既能覆盖只发 text/html 的预览，又不会把带 Sec-Fetch 的正常 WebView
    当成预览。任何一条不满足都放行，宁可漏判也不误伤。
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
    if accept in ("", "*/*"):
        return True
    if (_headers_get(headers, "sec-fetch-mode")
            or _headers_get(headers, "sec-fetch-site")
            or _headers_get(headers, "sec-ch-ua")):
        return False
    return True


def detect_scanner(headers) -> Optional[str]:
    """明确自报扫描器 UA 的请求。返回命中的特征（用于写日志）。"""
    ua = _headers_get(headers, "user-agent").lower()
    if not ua:
        return None
    for sign in SCANNER_UA_SIGNS:
        if sign in ua:
            return sign
    return None


def _ua_inapp_label(ua: str) -> Optional[str]:
    """返回 UA 所属的腾讯/国产 App 内置浏览器标签；不是这类 UA 则返回 None。"""
    ua = (ua or "").lower()
    if not ua:
        return None
    # DingTalkBot-SecurityService 是安全扫描，不是 App 内置浏览器；不能因为
    # UA 里含 dingtalk 就把它算成钉钉链接预览。
    if "dingtalkbot" in ua:
        return None
    for sign in TENCENT_UA_SIGNS:
        if sign in ua:
            return "tencent"
    for label, signs in DOMESTIC_PREVIEW_UA_GROUPS:
        for sign in signs:
            if sign in ua:
                return label
    return None


def looks_like_spoofed_app_scanner(path: str) -> bool:
    """路径是否像扫描器探测。

    专供「UA 声称是微信/QQ/钉钉等 App 内置浏览器」的请求使用。正常读者不会
    访问 `/.env`、`/wp-login.php` 或带 `..` 的路径；命中这些特征时，UA 只是
    伪装，不能因为请求头里补了 Cookie / Accept-Language 就放行。
    """
    p = (path or "").lower()
    if not p:
        return False
    if any(sig in p for sig in _SUSPICIOUS_PATHS):
        return True
    if p.endswith((".php", ".asp", ".aspx", ".jsp", ".cgi")):
        return True
    return ".." in p or "%2e%2e" in p


def detect_inapp_scanner(headers, path: str) -> Optional[str]:
    """识别「伪装成国产 App 内置浏览器」的扫描器，返回可读标签。

    微信/QQ 等平台真人用户和预览机器人 UA 相同，但真人不会去扫 `/.env`。
    所以这里不看 Cookie / Accept-Language，只看「UA 家族 + 扫描路径」，
    专门堵住给预览 UA 补上正常请求头来绕过风控的情况。
    """
    if not looks_like_spoofed_app_scanner(path):
        return None
    ua = _headers_get(headers, "user-agent").lower()
    for sign, label in DOMESTIC_PREVIEW_BOT_SIGNS:
        if sign in ua:
            return PREVIEW_LABELS.get(label, label)
    label = _ua_inapp_label(ua)
    if label:
        return PREVIEW_LABELS.get(label, label)
    return None


def detect_preview(headers) -> Optional[str]:
    """链接预览抓取：识别通用预览 bot、腾讯系与其它国产 App 的内置浏览器。

    判定顺序：
    1. 明确自报的国产预览 bot（QQ-URL-Preview、DingTalkBot-LinkService 等）——
       这类 UA 有独立标识，即使带了 Accept-Language 也可以认定；
    2. 微信/QQ/钉钉/飞书/微博/字节/知乎/支付宝/夸克/百度等 App 家族——
       必须满足 looks_like_link_preview()：无 Cookie、无 Accept-Language，
       且 `Accept` 为空/`*/*`，或完全没有 Sec-Fetch-* / Sec-CH-UA；
       避免把正在阅读文章的真人用户当成预览抓取；
    3. 通用预览 bot（Facebook/Twitter/Slack 等）。
    """
    ua = _headers_get(headers, "user-agent").lower()
    if not ua:
        return None
    for sign, label in DOMESTIC_PREVIEW_BOT_SIGNS:
        if sign in ua:
            return label
    if not looks_like_link_preview(headers):
        return None
    label = _ua_inapp_label(ua)
    if label:
        return label
    for sign in PREVIEW_UA_SIGNS:
        if sign in ua:
            return sign
    return None

