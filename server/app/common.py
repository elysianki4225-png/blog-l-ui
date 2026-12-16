"""公共助手：设置读写、客户端真实 IP、管理员会话鉴权"""
from datetime import datetime, timezone
import ipaddress
import json
import re
import threading
import time
from typing import Optional

from fastapi import HTTPException, Request

from . import db, security
from .site_config import CF_IPV4, CF_IPV6
from .config import DEV_MODE

COOKIE_NAME = "myblog_session"
MIN_PASSWORD_LEN = 8

# 分页 / 主键都来自 URL，必须限制在 SQLite 能接受的范围内：
# Python 的 int 没有上限，直接绑给 sqlite3 会抛 OverflowError 变成 500。
MAX_PAGE = 1_000_000
MAX_SQLITE_INT = 2**63 - 1


def clamp_page(page, default: int = 1) -> int:
    try:
        value = int(page)
    except (TypeError, ValueError):
        return default
    return min(MAX_PAGE, max(1, value))


def safe_row_id(value) -> int:
    """把外部传进来的主键收敛成 0（不存在）或合法 SQLite 正整数。"""
    if isinstance(value, bool):
        return 0
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    return number if 1 <= number <= MAX_SQLITE_INT else 0


# ---------- 角色与权限 ----------
# 四个等级：管理员（admin）> 副管理员（manager）> 编辑（editor）> 只读（viewer）。
# 权限点按「功能域」划分，后端每个接口都要求对应的点；前端只负责把菜单藏起来，
# 真正的拦截永远在服务端（直接调接口也会 403）。
ROLE_LABELS = {
    "admin": "管理员",
    "manager": "副管理员",
    "editor": "编辑",
    "viewer": "只读",
}
ROLE_DESCRIPTIONS = {
    "admin": "管理员：全部权限，账号与权限、站点、网络、备份都在这一级",
    "manager": "副管理员：日常运营全部权限（内容、外观、广告、安全、存储、站点、网络），不能管账号",
    "editor": "只能管理文章与媒体：写、改、发布、上传、删除",
    "viewer": "只读：能看概览、文章列表与媒体库，不能修改任何东西",
}
CAP_LABELS = {
    "content": "内容（文章 / 媒体）",
    "ip": "访问与 IP 封禁",
    "settings": "站点设置",
    "storage": "存储与备份",
    "site": "域名与访问",
    "network": "网络与代理",
    "backup": "导出 / 导入 / 恢复",
    "accounts": "账号与权限",
}
_ALL_CAPS = frozenset(CAP_LABELS)
ROLE_CAPS = {
    "admin": _ALL_CAPS,
    "manager": _ALL_CAPS - {"accounts"},
    "editor": frozenset({"content"}),
    "viewer": frozenset(),
}
ROLES = tuple(ROLE_CAPS)


def css_brace_scan(css: str) -> tuple[int, Optional[int]]:
    """扫描 CSS 花括号：忽略字符串和 /* */ 注释里的括号，返回 (净深度, 第一次多出来的 } 的位置)。

    直接用 str.count 会把 content: "}" / /* } */ 也当成结构括号，导致正常 CSS 被拒。
    """
    depth = 0
    i = 0
    n = len(css or "")
    while i < n:
        ch = css[i]
        if ch in ('"', "'"):
            quote = ch
            i += 1
            while i < n:
                if css[i] == "\\":
                    i += 2
                    continue
                if css[i] == quote:
                    i += 1
                    break
                i += 1
            continue
        if ch == "/" and i + 1 < n and css[i + 1] == "*":
            end = css.find("*/", i + 2)
            if end == -1:
                break
            i = end + 2
            continue
        if ch == "\\":
            i += 2
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth < 0:
                return depth, i
        i += 1
    return depth, None




def css_scope_ok(css: str, scope: str = ".avatar-frame-host") -> bool:
    """检查一段 CSS 的每个顶层选择器都限定在 ``scope`` 下。

    除 ``my-frame-*`` 的 ``@keyframes`` 外禁止其它 ``@`` 规则（``@media``
    等）和嵌套规则：头像框样式是简单的选择器 + 声明，不需要也不应该改
    整站布局。注释和字符串里的括号/分号会被跳过，避免把
    ``content: "}"`` 当成结构。
    """
    text = css or ""
    n = len(text)
    i = 0
    scope = scope.strip()

    def _skip_comment(pos: int) -> int:
        end = text.find("*/", pos + 2)
        return n if end < 0 else end + 2

    def _find_brace(pos: int) -> int:
        quote = ""
        while pos < n:
            ch = text[pos]
            if quote:
                if ch == "\\":
                    pos += 2
                    continue
                if ch == quote:
                    quote = ""
                pos += 1
                continue
            if ch in ("'", '"'):
                quote = ch
                pos += 1
                continue
            if ch == "/" and pos + 1 < n and text[pos + 1] == "*":
                pos = _skip_comment(pos)
                continue
            if ch == "{":
                return pos
            if ch == "}":
                return -1
            pos += 1
        return -1

    while i < n:
        while i < n:
            if text[i].isspace():
                i += 1
            elif text.startswith("/*", i):
                i = _skip_comment(i)
            else:
                break
        if i >= n:
            break
        if text.startswith("@", i):
            # 只允许带固定前缀的 keyframes；其它 @ 规则（@media / @import
            # / @font-face 等）都可能作用到整站，直接拒绝。
            head_end = i + len("@-webkit-keyframes") if text.startswith("@-webkit-keyframes", i) else i + len("@keyframes")
            if not (text.startswith("@keyframes", i) or text.startswith("@-webkit-keyframes", i)):
                return False
            brace = _find_brace(head_end)
            if brace < 0:
                return False
            header = text[i:brace].strip()
            parts = header.split()
            if len(parts) != 2 or not re.fullmatch(r"my-frame-[A-Za-z0-9_-]{1,64}", parts[1]):
                return False
            pos = brace + 1
            depth = 1
            quote = ""
            while pos < n and depth:
                ch = text[pos]
                if quote:
                    if ch == "\\":
                        pos += 2
                        continue
                    if ch == quote:
                        quote = ""
                    pos += 1
                    continue
                if ch in ("'", '"'):
                    quote = ch
                elif ch == "/" and pos + 1 < n and text[pos + 1] == "*":
                    pos = _skip_comment(pos)
                    continue
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                pos += 1
            if depth:
                return False
            i = pos
            continue
        brace = _find_brace(i)
        if brace < 0:
            return False
        prelude = text[i:brace].strip()
        if not prelude:
            return False
        selectors = []
        buf = []
        depth = 0
        quote = ""
        for ch in prelude:
            if quote:
                buf.append(ch)
                if ch == quote:
                    quote = ""
                continue
            if ch in ("'", '"'):
                quote = ch
                buf.append(ch)
            elif ch in "([":
                depth += 1
                buf.append(ch)
            elif ch in ")]":
                depth = max(0, depth - 1)
                buf.append(ch)
            elif ch == "," and depth == 0:
                selectors.append("".join(buf))
                buf = []
            else:
                buf.append(ch)
        selectors.append("".join(buf))
        for raw_selector in selectors:
            selector = raw_selector.strip()
            if not selector.startswith(scope):
                return False
            tail = selector[len(scope):len(scope) + 1]
            # 防止 .avatar-frame-hostile 这类前缀绕过；允许后代/伪类/属性选择器。
            if tail and tail not in (" ", ">", "+", "~", ":", "[", ".", "#"):
                return False
            if any(ch in selector for ch in ("<", "}")):
                return False
        # 声明块：按字符串/注释找到配对的 }；不允许嵌套规则。
        pos = brace + 1
        quote = ""
        nested = False
        while pos < n:
            ch = text[pos]
            if quote:
                if ch == "\\":
                    pos += 2
                    continue
                if ch == quote:
                    quote = ""
                pos += 1
                continue
            if ch in ("'", '"'):
                quote = ch
                pos += 1
                continue
            if ch == "/" and pos + 1 < n and text[pos + 1] == "*":
                pos = _skip_comment(pos)
                continue
            if ch == "{":
                nested = True
                break
            if ch == "}":
                break
            pos += 1
        if nested or pos >= n or text[pos] != "}":
            return False
        i = pos + 1
    return True


def get_setting(key: str, default: str = "") -> str:
    with db.connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    if row is None or row["value"] is None:
        return default
    return row["value"]


def set_setting(key: str, value: str) -> None:
    set_settings({key: value})


# 设置读取缓存：后台多个中间件（Turnstile / SiteGuard / RiskGuard / 首页首屏）每条
# 请求都会读一批 settings；缓存 5s 可把首页请求的设置连接数从约 3 降到 0（热身后）。
# 写入走 set_settings，会立即失效，保证后台改设置即时生效。
_SETTING_CACHE: "dict[tuple, tuple[dict, float]]" = {}
_SETTING_CACHE_LOCK = threading.Lock()
_SETTING_CACHE_VERSION = 0
_SETTING_CACHE_TTL = 5.0


def invalidate_settings_cache() -> None:
    """设置由非 set_settings 的事务写入时显式调用，保证缓存即时失效。"""
    global _SETTING_CACHE_VERSION
    with _SETTING_CACHE_LOCK:
        _SETTING_CACHE_VERSION += 1
        _SETTING_CACHE.clear()


def settings_cache_version() -> int:
    with _SETTING_CACHE_LOCK:
        return _SETTING_CACHE_VERSION


def set_settings(values: dict[str, str]) -> None:
    """一次事务写入多项设置；广告配置这种「要么全生效、要么全不生效」的场景用。"""
    if not values:
        return
    now = security.iso_now()
    with db.connect() as conn:
        conn.executemany(
            "INSERT INTO settings(key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            [(key, str(value), now) for key, value in values.items()],
        )
        conn.commit()
    # 写入后立即失效缓存，后台改设置不依赖 5s TTL；版本号也防止并发旧读回填缓存。
    invalidate_settings_cache()


def get_settings_dict(keys: list[str], conn=None) -> dict:
    # 空列表会生成 ``IN ()`` —— SQLite 直接报语法错误；调用方偶尔会传空集合。
    # 允许复用调用方连接，首页首屏可在同一连接中批量读取设置与站点资料。
    if not keys:
        return {}
    # 调用方已持有连接（同一事务内）时不做缓存，直接读，避免读到过期快照。
    if conn is not None:
        return _read_settings_dict(keys, conn)
    now = time.time()
    ck = tuple(sorted(keys))
    with _SETTING_CACHE_LOCK:
        cached = _SETTING_CACHE.get(ck)
        version = _SETTING_CACHE_VERSION
        if cached is not None and now - cached[1] < _SETTING_CACHE_TTL:
            return dict(cached[0])
    result = _read_settings_dict(keys, None)
    with _SETTING_CACHE_LOCK:
        if version == _SETTING_CACHE_VERSION:
            _SETTING_CACHE[ck] = (result, now)
    return dict(result)


def _read_settings_dict(keys: list[str], conn=None) -> dict:
    if conn is not None:
        rows = conn.execute(
            f"SELECT key, value FROM settings WHERE key IN ({','.join('?' * len(keys))})", keys
        ).fetchall()
    else:
        with db.connect() as owned:
            rows = owned.execute(
                f"SELECT key, value FROM settings WHERE key IN ({','.join('?' * len(keys))})", keys
            ).fetchall()
    found = {r["key"]: r["value"] for r in rows}
    return {k: found.get(k, "") for k in keys}


def setup_done() -> bool:
    """初始化状态：settings 是主来源，admin_users 是兜底来源。

    旧版本可能先插入管理员、后写 setup_done；如果第二步失败，只查 settings
    会把已初始化的实例永远显示成「未初始化」。这里优先读设置，缺失时再看
    有没有管理员账号。
    """
    if get_setting("setup_done", "0") == "1":
        return True
    try:
        with db.connect() as conn:
            return conn.execute("SELECT 1 FROM admin_users LIMIT 1").fetchone() is not None
    except Exception:
        return False


_CF_NETS = tuple(ipaddress.ip_network(n) for n in (CF_IPV4 + CF_IPV6))


def _ip_or_none(value: str):
    try:
        return ipaddress.ip_address(str(value or "").strip().split("%")[0].strip("[]"))
    except ValueError:
        return None


def _canonical_ip(value: str) -> str:
    """返回规范化的 IP 字符串；非法输入返回空串。

    Uvicorn / Cloudflare 可能给出 ``[::ffff:1.2.3.4]`` 这类带方括号、或者
    IPv4-mapped IPv6 形式。原样存进 visit_log / 限流键会让后面的
    ``ipaddress.ip_address`` 解析失败，从而绕过 IPv4 封禁或造成同一访客
    被拆成多个来源。这里统一成 IPv4 或普通 IPv6 文本。
    """
    ip = _ip_or_none(value)
    if ip is None:
        return ""
    if getattr(ip, "ipv4_mapped", None):
        ip = ip.ipv4_mapped
    return str(ip)


def _is_cf_ip(value: str) -> bool:
    ip = _ip_or_none(value)
    if ip is None:
        return False
    if getattr(ip, "ipv4_mapped", None):
        ip = ip.ipv4_mapped
    return any(ip in net for net in _CF_NETS)


def is_loopback_ip(value: str) -> bool:
    """判断地址是否为回环（兼容 IPv4-mapped IPv6，如 ::ffff:127.0.0.1）。"""
    ip = _ip_or_none(value)
    if ip is None:
        return False
    if getattr(ip, "ipv4_mapped", None):
        ip = ip.ipv4_mapped
    return bool(ip.is_loopback)


def trusted_cloudflare_scheme(peer: str, headers) -> str:
    """从经验证的 Cloudflare 代理请求读取访客协议（Flexible 模式会用到）。

    Cloudflare Flexible 会以 HTTP 回源，即使浏览器到 Cloudflare 的连接是 HTTPS；
    只在代理链末端确实是 Cloudflare 网段、且 CF-Connecting-IP / CF-Visitor 格式
    有效时才采信外部协议，避免客户端直接伪造这些头绕过同源校验。
    """
    peer_raw = str(peer or "").strip()
    peer_ip = _canonical_ip(peer_raw) or peer_raw
    xff = str((headers.get("x-forwarded-for", "") if headers else "") or "").split(",")
    last_hop = xff[-1].strip() if xff else ""
    through_cloudflare = _is_cf_ip(peer_ip) or (is_loopback_ip(peer_ip) and _is_cf_ip(last_hop))
    if not through_cloudflare:
        return ""
    try:
        cf_ip = str((headers.get("cf-connecting-ip", "") if headers else "") or "").strip()
        if _ip_or_none(cf_ip) is None:
            return ""
        visitor = json.loads(str((headers.get("cf-visitor", "") if headers else "") or ""))
    except (ValueError, TypeError, json.JSONDecodeError):
        return ""
    scheme = visitor.get("scheme") if isinstance(visitor, dict) else ""
    return scheme.lower() if scheme in ("http", "https") else ""


def trusted_request_scheme(peer: str, headers, fallback: str = "http") -> str:
    """解析对外协议：仅对已验证的 Cloudflare 边缘或本机回环反代采信转发头。"""
    cf_scheme = trusted_cloudflare_scheme(peer, headers)
    if cf_scheme:
        return cf_scheme
    if is_loopback_ip(peer) and headers:
        proto = str(headers.get("x-forwarded-proto") or "").split(",", 1)[0].strip().lower()
        if proto in ("http", "https"):
            return proto
    fb = str(fallback or "http").strip().lower()
    return fb if fb in ("http", "https") else "http"


def client_ip_from_parts(peer: str, headers) -> str:
    """从反代传来的 peer + XFF 还原访客 IP。

    不依赖 Caddy 2.7+ 的 trusted_proxies：只有确认代理链末段属于 Cloudflare
    官方网段，才使用 ``CF-Connecting-IP``；直连访客伪造这个头会被忽略，因为
    其 XFF 末段不是 CF 地址。

    注意 Uvicorn 若开启 proxy-headers，会把 ``scope["client"]`` 改写成 XFF 里的
    地址，经 Cloudflare 时 peer 可能是 CF 边缘节点本身（此时 XFF 也可能为空）。
    因此同时接受「peer 是回环地址且 XFF 末段是 CF」和「peer 本身是 CF 网段」。
    """
    peer_raw = str(peer or "").strip()
    # 先把 peer 规范成普通 IP 文本，再判断它是不是回环 / CF 边缘。
    peer = _canonical_ip(peer_raw) or peer_raw
    xff = headers.get("x-forwarded-for", "") if headers else ""
    candidate = str(xff).split(",")[-1].strip() if xff else ""
    peer_is_loopback = peer in ("127.0.0.1", "::1")
    peer_is_cf = _is_cf_ip(peer)
    if peer_is_cf or (peer_is_loopback and candidate and _is_cf_ip(candidate)):
        cf_ip = headers.get("cf-connecting-ip", "") if headers else ""
        if cf_ip and _ip_or_none(cf_ip):
            return _canonical_ip(cf_ip) or str(cf_ip).strip()
    if (peer_is_loopback or peer_is_cf) and candidate:
        # 只规范化“确实是 IP”的值；非法 XFF 保持原样，避免把它回退成
        # 本机 peer（那会让伪造 X-Forwarded-For 的请求被当成 self 跳过风控）。
        return _canonical_ip(candidate) or candidate
    return _canonical_ip(peer) or peer or "0.0.0.0"


def client_ip(request: Request) -> str:
    peer = request.client.host if request.client else ""
    return client_ip_from_parts(peer, request.headers)


def ua_of(request: Request, limit: int = 200) -> str:
    return (request.headers.get("user-agent") or "")[:limit]


def session_cookie_secure() -> bool:
    from .config import CONFIG
    return (CONFIG.get("https") and not DEV_MODE)


def cookie_secure(request: Request) -> bool:
    """按浏览器实际访问的协议决定 Cookie 的 Secure 属性。

    配置里 https=True 但实际通过 HTTP 访问（证书签发失败、反代异常、临时用 IP）
    时，若仍写 Secure 浏览器会拒收 Cookie，导致登录后或过完 Turnstile 后死循环。
    优先读取 Origin/Referer（浏览器如实报告地址栏协议），再按受信任转发头判断。
    """
    origin = (request.headers.get("origin") or request.headers.get("referer") or "").strip().lower()
    if origin.startswith("http"):
        return origin.startswith("https://")
    peer = request.client.host if request.client else ""
    fallback = request.url.scheme or ("https" if session_cookie_secure() else "http")
    return trusted_request_scheme(peer, request.headers, fallback=fallback) == "https"


def make_session(conn, user_id: int, ua: str, days: int = 7, ip: str = "") -> tuple[str, str]:
    token, token_hash = security.new_session_token()
    conn.execute(
        "INSERT INTO sessions(token_hash, user_id, created_at, expires_at, ua, ip) VALUES (?, ?, ?, ?, ?, ?)",
        (token_hash, user_id, security.iso_now(), security.iso_in(days=days), ua[:200], (ip or "")[:64]),
    )
    return token, token_hash


def current_admin(request: Request) -> dict:
    tokens = session_tokens(request)
    if not tokens:
        raise HTTPException(status_code=401, detail="未登录")
    # 同名 cookie 可能有多条（Secure / 非 Secure 影子条目），逐个找有效会话，
    # 避免失效旧 token 排在前面把正常登录误判成 401（「登录后又弹回登录页」）。
    last_detail = "会话不存在，请重新登录"
    with db.connect() as conn:
        for token in tokens:
            th = security.session_token_hash(token)
            row = conn.execute(
                "SELECT s.expires_at, u.id, u.username, u.role, u.disabled "
                "FROM sessions s JOIN admin_users u ON u.id = s.user_id WHERE s.token_hash = ?",
                (th,),
            ).fetchone()
            if row is None:
                continue
            try:
                exp = datetime.strptime(row["expires_at"], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
            except (TypeError, ValueError):
                # 手工改库 / 旧数据里出现坏时间时不要冒 500；直接当过期会话清掉
                exp = datetime.fromtimestamp(0, tz=timezone.utc)
            if exp < datetime.now(timezone.utc):
                conn.execute("DELETE FROM sessions WHERE token_hash = ?", (th,))
                conn.commit()
                last_detail = "会话已过期，请重新登录"
                continue
            if row["disabled"]:
                last_detail = "该账号已被禁用"
                continue
            role = row["role"] if row["role"] in ROLE_CAPS else "viewer"
            return {"id": row["id"], "username": row["username"], "role": role, "caps": sorted(ROLE_CAPS[role])}
    if last_detail == "该账号已被禁用":
        raise HTTPException(status_code=403, detail=last_detail)
    raise HTTPException(status_code=401, detail=last_detail)


_COOKIE_TOKEN_RE = re.compile(r"(?:^|;\s*)myblog_session=(\"[^\"]*\"|[^;]*)")
MAX_SESSION_COOKIES = 16


def session_tokens(request: Request) -> list[str]:
    """按出现顺序返回 Cookie 头里全部 myblog_session 值（去重、去引号，有界）。

    浏览器把同名的 Secure / 非 Secure cookie 当成两个条目（cookie shadowing），
    Cookie 头里就可能出现两个 myblog_session。只取第一个时，失效的旧 token
    排在前面就会把正常登录误判成未登录。限制最多 16 个，避免重复 Cookie 放大查询。
    """
    raw = request.headers.get("cookie", "") or ""
    out: list[str] = []
    for m in _COOKIE_TOKEN_RE.finditer(raw):
        value = (m.group(1) or "").strip()
        if len(value) >= 2 and value.startswith('"') and value.endswith('"'):
            value = value[1:-1]
        if value and value not in out:
            out.append(value)
            if len(out) >= MAX_SESSION_COOKIES:
                break
    return out


def user_payload(user: dict) -> dict:
    """后台会话用户的统一公开字段。

    /login、/passkeys/login/finish、/setup、/me 必须返回同一套权限字段：
    前端只靠登录响应渲染侧栏，少了 caps 时副管理员会只剩下「内容」菜单，
    看起来就是登录后点设置没反应。这里顺便把非法角色归一成只读，
    和 current_admin() 的行为保持一致。
    """
    role = (user or {}).get("role")
    if role not in ROLE_CAPS:
        role = "viewer"
    return {
        "username": (user or {}).get("username", ""),
        "role": role,
        "role_label": ROLE_LABELS.get(role, role),
        "caps": sorted(ROLE_CAPS[role]),
        "all_caps": list(CAP_LABELS),
    }


def caps_of(user: dict) -> frozenset:
    role = (user or {}).get("role", "")
    return ROLE_CAPS.get(role, frozenset())


def has_cap(user: dict, cap: str) -> bool:
    return cap in caps_of(user)


def require_cap(request: Request, *caps: str) -> dict:
    """要求当前账号至少拥有其中任意一个权限点；返回用户（含 caps）。"""
    user = current_admin(request)
    owned = caps_of(user)
    if caps and not any(c in owned for c in caps):
        raise HTTPException(status_code=403, detail="权限不足：这个功能需要更高等级的管理员账号")
    return user


def require_admin(request: Request) -> dict:
    """任何已登录后台的账号（含只读）。写操作必须再加 require_cap。"""
    return current_admin(request)


def require_full_admin(request: Request) -> dict:
    """需要账号管理权限（等价于管理员）。保留旧名字，避免漏改的接口默认放宽。"""
    return require_cap(request, "accounts")


def mask_token(token: str) -> str:
    token = (token or "").strip()
    if len(token) <= 10:
        return "已设置" if token else ""
    return token[:6] + "…" + token[-4:]
