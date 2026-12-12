"""IP → 国家码 / 网络类型识别（「访问与 IP」页的国旗、世界地图与智能封禁）。

隐私与网络策略：
- 原始 IP 只在本服务器内处理；识别时向 ipapi.co（HTTPS）发一次查询，
  失败时回退 ip-api.com（HTTP）。结果持久化到 visit_geo，同一 IP 不再重复出境查询。
- 私网 / 保留地址不查询网络，直接记为 'LAN'。
- 查询失败记为 '??'（6 小时后可重试），不会无限打外网。
- 配置项 geo_lookup=0 可整体关闭出境查询（访客页显示“未识别”，智能封禁
  只使用本地日志信号，不再补充机房 / 代理画像）。
- 机房 / 代理 / 移动网络画像只用于「智能自动封禁」的辅助判断，不对外展示
  原始 IP；ipapi.co 没有布尔字段时用 ASN / org 中的云厂商关键词近似判断。
"""
from __future__ import annotations

import ipaddress
import json
import queue
import re
import threading
import urllib.request

from . import db, security
from .limits import ExpiringSet

_LOOKUP_TIMEOUT = 2.5
_UA = "myblog-geo/1.0"

# ipapi.co 的 JSON 里有 asn / org，但没有 hosting / proxy 布尔字段；
# 这些关键词用于把「云厂商 / 机房 ASN」与普通家宽区分开。宁可判不出来
# （None），也不要把 China Telecom 这类家庭宽带误判成机房。
_HOSTING_SIGNS = (
    "amazon", "aws", "google cloud", "google llc", "microsoft", "azure",
    "digitalocean", "digital ocean", "linode", "akamai", "vultr", "choopa",
    "hetzner", "ovh", "scaleway", "leaseweb", "contabo", "hostinger",
    "alibaba", "aliyun", "tencent cloud", "huawei cloud", "oracle cloud",
    "cloudflare", "m247", "psychz", "colocrossing", "datacamp", "serverius",
    "worldstream", "hostwinds", "ionos", "equinix", "coresite", "gcore",
    "netcup", "strato", "racknerd", "hostdare", "aeza", "pq hosting",
    "stark industries", "chang way", "ucloud", "kingsoft cloud", "baidu cloud",
    "ksyun", "qingcloud", "volcengine", "bytedance", "zenlayer", "cogent",
    "level3", "ntt communications", "gtt", "telia", "datacenter", "data center",
    "dedicated server", "vps", "virtual server", "hosting", "cloud hosting",
)


def _classify_hosting(org: str, asn: str):
    """根据 ASN / 组织名猜测是否机房 / 云服务。无法判断返回 None。"""
    text = f"{org or ''} {asn or ''}".strip().lower()
    if not text:
        return None
    return True if any(sign in text for sign in _HOSTING_SIGNS) else False


def _clean_country(value) -> str:
    code = str(value or "").strip().upper()
    return code if re.fullmatch(r"[A-Z]{2}", code) else ""


def _lookup_ipapi_co_profile(ip: str) -> dict:
    """ipapi.co HTTPS 全量 JSON；只取国家 / ASN / 组织，不保存其它字段。"""
    try:
        req = urllib.request.Request(
            f"https://ipapi.co/{ip}/json/", headers={"User-Agent": _UA})
        with urllib.request.urlopen(req, timeout=_LOOKUP_TIMEOUT) as resp:
            data = json.loads(resp.read(8192).decode("utf-8", "ignore"))
        if not isinstance(data, dict) or data.get("error"):
            return {}
        country = _clean_country(data.get("country_code"))
        if not country:
            return {}
        org = str(data.get("org") or "").strip()[:120]
        asn = str(data.get("asn") or "").strip()[:40]
        return {
            "country_code": country,
            "hosting": _classify_hosting(org, asn),
            "proxy": None,
            "mobile": None,
            "asn": asn,
            "org": org,
            "details_known": True,
        }
    except Exception:
        return {}


def _lookup_ip_api_com_profile(ip: str) -> dict:
    """ip-api.com 回退源；它的 hosting / proxy / mobile 布尔值比 ASN 关键词准。"""
    try:
        req = urllib.request.Request(
            f"http://ip-api.com/json/{ip}?fields=status,countryCode,hosting,proxy,mobile,as,isp,org",
            headers={"User-Agent": _UA})
        with urllib.request.urlopen(req, timeout=_LOOKUP_TIMEOUT) as resp:
            data = json.loads(resp.read(2048).decode("utf-8", "ignore"))
        if not isinstance(data, dict) or data.get("status") != "success":
            return {}
        country = _clean_country(data.get("countryCode"))
        if not country:
            return {}
        org = str(data.get("org") or data.get("isp") or "").strip()[:120]
        asn = str(data.get("as") or "").strip()[:40]
        hosting = data.get("hosting")
        if hosting is None:
            hosting = _classify_hosting(org, asn)
        return {
            "country_code": country,
            "hosting": bool(hosting) if hosting is not None else None,
            "proxy": bool(data["proxy"]) if data.get("proxy") is not None else None,
            "mobile": bool(data["mobile"]) if data.get("mobile") is not None else None,
            "asn": asn,
            "org": org,
            "details_known": True,
        }
    except Exception:
        return {}


def _lookup_ipapi_co(ip: str) -> str:
    return str(_lookup_ipapi_co_profile(ip).get("country_code") or "")


def _lookup_ip_api_com(ip: str) -> str:
    return str(_lookup_ip_api_com_profile(ip).get("country_code") or "")


def _geo_lookup_enabled() -> bool:
    try:
        from .common import get_setting
        return (get_setting("geo_lookup", "1") or "1").strip() != "0"
    except Exception:
        return True  # 设置读不到时按开启处理


def lookup_profile(ip: str) -> dict:
    """识别国家 + 机房 / 代理画像。返回空 dict 表示关闭查询或无法识别。"""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return {}
    if (addr.is_private or addr.is_reserved or addr.is_loopback or addr.is_link_local
            or addr.is_multicast or addr.is_unspecified):
        return {"country_code": "LAN", "hosting": None, "proxy": None,
                "mobile": None, "asn": "", "org": "", "details_known": True}
    if not _geo_lookup_enabled():
        return {}
    profile = _lookup_ipapi_co_profile(str(addr))
    if profile.get("country_code"):
        return profile
    return _lookup_ip_api_com_profile(str(addr))


def lookup_country_code(ip: str) -> str:
    """本地策略 + 外网查询。返回 ISO 3166-1 alpha-2（大写）；'LAN'=内网；'??'=未知。"""
    return str(lookup_profile(ip).get("country_code") or "??")


def cached_country(conn, ip: str) -> str:
    row = conn.execute("SELECT country_code FROM visit_geo WHERE ip_raw = ?", (ip,)).fetchone()
    return row["country_code"] if row else ""


def cached_profile(conn, ip: str) -> dict:
    """读取已经落库的 IP 画像；没有记录时返回空 dict。"""
    row = conn.execute(
        "SELECT country_code, is_hosting, is_proxy, is_mobile, asn, org, details_at "
        "FROM visit_geo WHERE ip_raw = ?", (ip,)).fetchone()
    if row is None:
        return {}
    return {
        "country_code": row["country_code"] or "",
        "hosting": None if row["is_hosting"] is None else bool(row["is_hosting"]),
        "proxy": None if row["is_proxy"] is None else bool(row["is_proxy"]),
        "mobile": None if row["is_mobile"] is None else bool(row["is_mobile"]),
        "asn": row["asn"] or "",
        "org": row["org"] or "",
        "details_known": bool(row["details_at"]),
    }


def _flag(value):
    return 1 if value is True else 0 if value is False else None


def resolve_and_store(ip: str) -> str:
    """解析（或读缓存）一个 IP，并在新识别到时回填 geo_daily。返回国家码。

    回填规则：仅当旧值是 NULL 或 '??'（未识别）而新值已知时，才把 visit_log 里
    该 IP 的历史请求按天计入 geo_daily——保证每条日志只计一次。
    """
    with db.connect() as conn:
        row = conn.execute(
            "SELECT country_code, resolved_at, details_at FROM visit_geo WHERE ip_raw = ?", (ip,)).fetchone()
        old = row["country_code"] if row else None
        if old and old != "??" and row["details_at"]:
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
    profile = lookup_profile(ip)
    code = str(profile.get("country_code") or "??")
    now = security.iso_now()
    details_at = now if profile.get("details_known") else None
    with db.connect() as conn:
        # 外网查询期间可能有另一个请求也解析了同一个 IP（后台轮询 + 打开访客页
        # 都会触发）。用 IMMEDIATE 串行化写入，并重新读一次当前值，避免两个请求
        # 都以为「之前是未知」，把同一批历史访问重复计入 geo_daily。
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT country_code, details_at FROM visit_geo WHERE ip_raw = ?", (ip,)).fetchone()
        current = row["country_code"] if row else None
        if current and current != "??" and current != code:
            if code == "??":
                return current
            # 两个数据源国家码不一致时保留已落库的国家，只补画像字段，
            # 避免因为数据源差异反复出境查询同一个 IP。
            code = current
        if code == "??" and current == "??" and not profile.get("details_known"):
            # 已经确认失败过：不再刷新 resolved_at，让 6 小时重试窗口自然到期
            return "??"
        conn.execute(
            "INSERT INTO visit_geo(ip_raw, country_code, is_hosting, is_proxy, is_mobile, "
            "asn, org, resolved_at, details_at) VALUES (?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(ip_raw) DO UPDATE SET country_code=excluded.country_code, "
            "is_hosting=COALESCE(excluded.is_hosting, visit_geo.is_hosting), "
            "is_proxy=COALESCE(excluded.is_proxy, visit_geo.is_proxy), "
            "is_mobile=COALESCE(excluded.is_mobile, visit_geo.is_mobile), "
            "asn=CASE WHEN excluded.asn != '' THEN excluded.asn ELSE visit_geo.asn END, "
            "org=CASE WHEN excluded.org != '' THEN excluded.org ELSE visit_geo.org END, "
            "resolved_at=excluded.resolved_at, "
            "details_at=COALESCE(excluded.details_at, visit_geo.details_at)",
            (ip, code, _flag(profile.get("hosting")), _flag(profile.get("proxy")),
             _flag(profile.get("mobile")), profile.get("asn") or "", profile.get("org") or "",
             now, details_at),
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


# 智能封禁需要的画像查询与后台国家识别走同一个“同一 IP 只查一次”的缓存；
# 但可疑 IP 不能等 2 分钟一轮的后台任务，所以这里加一个单线程小队列，
# 在响应结束后慢慢补查。队列有上限，攻击者换 IP 也不会堆出无限线程 / 请求。
_profile_queue: "queue.Queue[str]" = queue.Queue(maxsize=256)
_profile_pending: set[str] = set()
_profile_lock = threading.Lock()
_profile_worker: threading.Thread | None = None
# 补查失败（数据源超时 / 不支持）的 IP 冷却 1 小时，避免可疑请求每 5 秒
# 就把同一个 IP 重新打一遍外网。
_profile_cooldown = ExpiringSet(ttl=3600.0, max_keys=2048)


def _ensure_profile_worker() -> None:
    global _profile_worker
    with _profile_lock:
        if _profile_worker is not None and _profile_worker.is_alive():
            return
        _profile_worker = threading.Thread(
            target=_profile_loop, name="geo-profile", daemon=True)
        _profile_worker.start()


def _profile_loop() -> None:
    while True:
        ip = _profile_queue.get()
        ok = False
        try:
            resolve_and_store(ip)
            with db.connect() as conn:
                ok = bool(cached_profile(conn, ip).get("details_known"))
        except Exception:
            pass
        finally:
            if not ok:
                _profile_cooldown.add(ip)
            with _profile_lock:
                _profile_pending.discard(ip)
            _profile_queue.task_done()


def request_profile(ip: str) -> None:
    """异步补查一个可疑 IP 的机房 / 代理画像；已有画像或排过队就直接返回。"""
    if not ip or not _geo_lookup_enabled() or _profile_cooldown.seen(ip):
        return
    try:
        if security.is_internal_ip(ip):
            return
    except Exception:
        return
    try:
        with db.connect() as conn:
            row = conn.execute(
                "SELECT country_code, details_at, resolved_at FROM visit_geo WHERE ip_raw = ?", (ip,)).fetchone()
            if row and row["details_at"]:
                return
            # 国家码都没识别出来的失败记录已有 6 小时重试窗口，不再额外排队；
            # 已有国家码但缺画像的 IP 允许补查一次（失败由上面的冷却兜底）。
            if (row and (row["country_code"] or "??") == "??"
                    and row["resolved_at"] and row["resolved_at"] >= security.iso_in(hours=-6)):
                return
    except Exception:
        pass
    with _profile_lock:
        if ip in _profile_pending:
            return
        _profile_pending.add(ip)
    try:
        _profile_queue.put_nowait(ip)
    except queue.Full:
        with _profile_lock:
            _profile_pending.discard(ip)
        return
    _ensure_profile_worker()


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
    if not _geo_lookup_enabled():
        return 0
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
