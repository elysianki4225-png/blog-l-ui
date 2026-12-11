"""IP → 国家码识别（仅用于「访问与 IP」页的国旗/世界地图）。

隐私与网络策略：
- 原始 IP 只在本服务器内处理；识别时向 ipapi.co（HTTPS）发一次查询，
  失败时回退 ip-api.com（HTTP）。结果持久化到 visit_geo，同一 IP 不再重复出境查询。
- 私网 / 保留地址不查询网络，直接记为 'LAN'。
- 查询失败记为 '??'（6 小时后可重试），不会无限打外网。
- 配置项 geo_lookup=0 可整体关闭出境查询（访客页显示“未识别”）。
"""
import ipaddress
import json
import re
import threading
import urllib.request

from . import db, security

_LOOKUP_TIMEOUT = 2.5
_UA = "myblog-geo/1.0"


def _lookup_ipapi_co(ip: str) -> str:
    try:
        req = urllib.request.Request(f"https://ipapi.co/{ip}/country_code/", headers={"User-Agent": _UA})
        with urllib.request.urlopen(req, timeout=_LOOKUP_TIMEOUT) as resp:
            body = resp.read(64).decode("utf-8", "ignore").strip().upper()
            if re.fullmatch(r"[A-Z]{2}", body):
                return body
    except Exception:
        pass
    return ""


def _lookup_ip_api_com(ip: str) -> str:
    try:
        req = urllib.request.Request(
            f"http://ip-api.com/json/{ip}?fields=status,countryCode", headers={"User-Agent": _UA})
        with urllib.request.urlopen(req, timeout=_LOOKUP_TIMEOUT) as resp:
            data = json.loads(resp.read(512).decode("utf-8", "ignore"))
            if data.get("status") == "success":
                code = str(data.get("countryCode") or "").strip().upper()
                if re.fullmatch(r"[A-Z]{2}", code):
                    return code
    except Exception:
        pass
    return ""


def lookup_country_code(ip: str) -> str:
    """本地策略 + 外网查询。返回 ISO 3166-1 alpha-2（大写）；'LAN'=内网；'??'=未知。"""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return "??"
    if (addr.is_private or addr.is_reserved or addr.is_loopback or addr.is_link_local
            or addr.is_multicast or addr.is_unspecified):
        return "LAN"
    try:
        from .common import get_setting
        if (get_setting("geo_lookup", "1") or "1").strip() == "0":
            return "??"
    except Exception:
        pass  # 设置读不到时按开启处理
    return _lookup_ipapi_co(str(addr)) or _lookup_ip_api_com(str(addr)) or "??"


def cached_country(conn, ip: str) -> str:
    row = conn.execute("SELECT country_code FROM visit_geo WHERE ip_raw = ?", (ip,)).fetchone()
    return row["country_code"] if row else ""


def resolve_and_store(ip: str) -> str:
    """解析（或读缓存）一个 IP，并在新识别到时回填 geo_daily。返回国家码。

    回填规则：仅当旧值是 NULL 或 '??'（未识别）而新值已知时，才把 visit_log 里
    该 IP 的历史请求按天计入 geo_daily——保证每条日志只计一次。
    """
    with db.connect() as conn:
        row = conn.execute(
            "SELECT country_code, resolved_at FROM visit_geo WHERE ip_raw = ?", (ip,)).fetchone()
        old = row["country_code"] if row else None
        if old and old != "??":
            return old
        if old == "??" and row and row["resolved_at"]:
            # 6 小时内不重试，避免无休止打外网
            try:
                from datetime import datetime, timezone
                ts = datetime.strptime(row["resolved_at"], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
                if (datetime.now(timezone.utc) - ts).total_seconds() < 6 * 3600:
                    return "??"
            except Exception:
                pass
    code = lookup_country_code(ip)
    now = security.iso_now()
    with db.connect() as conn:
        # 外网查询期间可能有另一个请求也解析了同一个 IP（后台轮询 + 打开访客页
        # 都会触发）。用 IMMEDIATE 串行化写入，并重新读一次当前值，避免两个请求
        # 都以为「之前是未知」，把同一批历史访问重复计入 geo_daily。
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT country_code FROM visit_geo WHERE ip_raw = ?", (ip,)).fetchone()
        current = row["country_code"] if row else None
        if current and current != "??" and current != code:
            return current
        if code == "??" and current == "??":
            # 已经确认失败过：不再刷新 resolved_at，让 6 小时重试窗口自然到期
            return "??"
        conn.execute(
            "INSERT INTO visit_geo(ip_raw, country_code, resolved_at) VALUES (?,?,?) "
            "ON CONFLICT(ip_raw) DO UPDATE SET country_code=excluded.country_code, resolved_at=excluded.resolved_at",
            (ip, code, now),
        )
        if code != "??" and current in (None, "??"):
            hist = conn.execute(
                "SELECT day, COUNT(*) AS c, COALESCE(SUM(malicious),0) AS m "
                "FROM visit_log WHERE ip_raw = ? GROUP BY day", (ip,)).fetchall()
            for r in hist:
                _geo_bump_row(conn, r["day"], code, r["c"], r["m"])
        conn.commit()
    return code


def _geo_bump_row(conn, day: str, code: str, requests: int, malicious: int) -> None:
    conn.execute(
        "INSERT INTO geo_daily(day, country_code, requests, malicious) VALUES (?,?,?,?) "
        "ON CONFLICT(day, country_code) DO UPDATE SET "
        "requests = requests + excluded.requests, malicious = malicious + excluded.malicious",
        (day, code, requests, malicious),
    )


def bump_for_logged_visit(conn, day: str, ip: str, malicious: bool) -> None:
    """记日志时同步累计 geo_daily（仅当该 IP 已识别过）。"""
    code = cached_country(conn, ip)
    if code and code != "??":
        _geo_bump_row(conn, day, code, 1, 1 if malicious else 0)


def pending_ips(limit: int = 15) -> list[str]:
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT DISTINCT ip_raw FROM visit_log v "
            "WHERE NOT EXISTS (SELECT 1 FROM visit_geo g WHERE g.ip_raw = v.ip_raw AND g.country_code != '??') "
            "ORDER BY v.id DESC LIMIT ?", (limit,)).fetchall()
    return [r["ip_raw"] for r in rows]


_resolve_lock = threading.Lock()


def resolve_pending(limit: int = 15) -> int:
    """后台任务：识别 pending IPs。返回识别成功（得到已知国家码）的数量。

    启动循环和后台的「访问与 IP」页可能同时触发；用非阻塞锁保证同一时刻
    只有一批出境查询，避免线程池里堆积重复任务（每个任务都会占内存和网络）。
    """
    if not _resolve_lock.acquire(blocking=False):
        return 0
    try:
        return _resolve_pending_locked(limit)
    finally:
        _resolve_lock.release()


def _resolve_pending_locked(limit: int = 15) -> int:
    try:
        from .common import get_setting
        if (get_setting("geo_lookup", "1") or "1").strip() == "0":
            return 0
    except Exception:
        pass
    ok = 0
    for ip in pending_ips(limit):
        try:
            if resolve_and_store(ip) not in ("??",):
                ok += 1
        except Exception:
            continue
    return ok


def country_totals():
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT country_code, SUM(requests) AS requests, SUM(malicious) AS malicious "
            "FROM geo_daily GROUP BY country_code ORDER BY requests DESC").fetchall()
    items = [{"cc": r["country_code"], "requests": r["requests"], "malicious": r["malicious"]} for r in rows]
    total_req = sum(i["requests"] for i in items)
    total_mal = sum(i["malicious"] for i in items)
    return {"items": items, "totals": {"requests": total_req, "malicious": total_mal,
                                       "countries": len([i for i in items if i["requests"] > 0])}}
