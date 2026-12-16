"""管理后台 API（三）：访客日志（默认脱敏，可关闭）、IP 封禁（单个/CIDR/批量）、账号批量管理"""
from typing import Optional
import asyncio
import json
import re
import sqlite3
import secrets
import string

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field

from . import common, db, security, site_guard

router = APIRouter()


def _fingerprint_obj(raw) -> dict:
    if not isinstance(raw, (str, bytes)) or len(raw) > 4096:
        return {}
    try:
        data = json.loads(raw or "{}")
        if not isinstance(data, dict):
            return {}
        return {str(k)[:64]: str(v)[:256] for k, v in list(data.items())[:32]}
    except (TypeError, ValueError):
        return {}


def _self_hit(cidr: str, request: Request) -> bool:
    """返回 True 表示管理员封的正是自己当前的 IP（前端给出醒目提示）。"""
    import ipaddress

    try:
        net = ipaddress.ip_network(cidr, strict=False)
        addr = ipaddress.ip_address(common.client_ip(request))
        return addr.version == net.version and addr in net
    except Exception:
        return False


_username_re = re.compile(r"^[A-Za-z0-9_.\-一-龥]{2,32}$")


def _valid_username(u: str) -> bool:
    return bool(_username_re.match(u))


def _gen_password(n: int = 12) -> str:
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(n))


_geo_task: Optional[asyncio.Task] = None


def _consume_geo_task(task: asyncio.Task) -> None:
    global _geo_task
    if _geo_task is task:
        _geo_task = None
    try:
        task.exception()
    except (asyncio.CancelledError, Exception):
        pass


def _kick_geo_lookup(limit: int = 8) -> None:
    """后台识别一批 IP 的国家码。

    两个 IP 页面可能同时刷新，以前每次都会 create_task，既没有持引用，也可能
    在后台堆出几十个重复任务。这里同一时刻只保留一个：正在跑就复用，跑完
    再允许下一批。
    """
    global _geo_task
    if _geo_task is not None and not _geo_task.done():
        return
    try:
        from . import geo
        task = asyncio.create_task(asyncio.to_thread(geo.resolve_pending, limit))
    except Exception:
        return
    _geo_task = task
    task.add_done_callback(_consume_geo_task)


class ChangePasswordPayload(BaseModel):
    old_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(min_length=8, max_length=256)


@router.post("/change-password")
async def change_password(payload: ChangePasswordPayload, request: Request):
    """修改当前登录账号自己的密码（任何角色可用；作废其他会话，保留当前会话）"""
    actor = common.require_admin(request)
    with db.connect() as conn:
        row = conn.execute(
            "SELECT id, password_hash FROM admin_users WHERE id = ?", (actor["id"],)
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="账号不存在")
    # PBKDF2 很贵（校验旧密码 + 生成新哈希 ~0.4s）：放线程池跑，别在事件循环上
    # 卡整个后台；也别拿着写事务算哈希。
    ok = await asyncio.to_thread(security.verify_password, payload.old_password, row["password_hash"])
    if not ok:
        raise HTTPException(status_code=400, detail="当前密码不正确")
    new_hash = await asyncio.to_thread(security.hash_password, payload.new_password)
    # 同名 cookie 可能有多条影子条目：全部当作「当前会话」保留
    keep = {security.session_token_hash(t) for t in common.session_tokens(request)}
    with db.connect() as conn:
        conn.execute(
            "UPDATE admin_users SET password_hash = ? WHERE id = ?",
            (new_hash, row["id"]),
        )
        # 其他设备/浏览器的会话全部作废，当前会话保留
        marks = ",".join("?" for _ in keep) or "''"
        conn.execute(
            f"DELETE FROM sessions WHERE user_id = ? AND token_hash NOT IN ({marks})",
            [row["id"], *sorted(keep)],
        )
        conn.commit()
    return {"ok": True}


# ---------- 访客日志（默认脱敏，可在设置里关闭） ----------
@router.get("/visits")
async def list_visits(request: Request, malicious: int = 0, page: int = 1, per_page: int = 50):
    common.require_cap(request, "ip")
    page = common.clamp_page(page)
    per_page = min(100, max(1, per_page))
    offset = (page - 1) * per_page
    where = "WHERE v.malicious = 1" if malicious else ""
    # 后台悄悄识别一批未出境查询过的 IP（不阻塞本次请求）
    _kick_geo_lookup(8)
    # 脱敏开关默认开启；关闭后仅在后台返回完整 IP，访客日志里的 ip_mask
    # 列仍然保持脱敏值，数据库/导出数据不会因为查看方式而改变。
    mask_enabled = (common.get_setting("ip_mask_enabled", "1") or "1").strip() != "0"
    with db.connect() as conn:
        total = conn.execute(f"SELECT COUNT(*) AS c FROM visit_log v {where}").fetchone()["c"]
        rows = conn.execute(
            f"SELECT v.id, v.ts, v.ip_raw, v.ip_mask, v.ip_tag, v.ua, v.fingerprint, v.path, v.score, "
            f"v.malicious, v.reasons, COALESCE(g.country_code, '') AS cc, "
            f"g.is_hosting, g.is_proxy, g.org "
            f"FROM visit_log v LEFT JOIN visit_geo g ON g.ip_raw = v.ip_raw "
            f"{where} ORDER BY v.id DESC LIMIT ? OFFSET ?",
            (per_page, offset),
        ).fetchall()
    items = []
    for r in rows:
        raw_ip = str(r["ip_raw"] or "")
        masked_ip = r["ip_mask"] or security.mask_ip(raw_ip)
        fingerprint = _fingerprint_obj(r["fingerprint"])
        items.append({
            "id": r["id"], "ts": r["ts"],
            "ip_mask": masked_ip,
            "ip_display": masked_ip if mask_enabled else (raw_ip or masked_ip),
            "ip_tag": r["ip_tag"],
            "ua": (r["ua"] or "")[:200], "fingerprint": fingerprint,
            "path": (r["path"] or "")[:200],
            "score": r["score"], "malicious": bool(r["malicious"]), "reasons": r["reasons"],
            "cc": r["cc"],
            "is_hosting": r["is_hosting"] == 1,
            "is_proxy": r["is_proxy"] == 1,
            "org": (r["org"] or "")[:120],
        })
    return {
        "items": items, "total": total, "page": page,
        "pages": (total + per_page - 1) // per_page,
        "ip_masked": mask_enabled,
        "retention_hours": site_guard.log_retention_hours(),
    }


@router.get("/visits/{visit_id}/details")
async def visit_details(
    request: Request, visit_id: int,
    fingerprint_offset: int = 0, activity_offset: int = 0,
):
    """展开某条访客记录：列出该 IP 留存期内的不同指纹，以及前台页面停留片段。"""
    common.require_cap(request, "ip")
    fingerprint_offset = min(10_000_000, max(0, int(fingerprint_offset)))
    activity_offset = min(10_000_000, max(0, int(activity_offset)))
    page_size = 20
    with db.connect() as conn:
        selected = conn.execute("SELECT ip_raw FROM visit_log WHERE id = ?", (visit_id,)).fetchone()
        if not selected:
            raise HTTPException(status_code=404, detail="访问记录不存在或已过期")
        ip = str(selected["ip_raw"] or "")
        fp_total = conn.execute(
            "SELECT COUNT(*) AS c FROM ("
            "SELECT fingerprint, ua FROM ("
            "SELECT fingerprint, ua FROM visit_log WHERE ip_raw = ? "
            "UNION ALL SELECT fingerprint, ua FROM visit_activity WHERE ip_raw = ?"
            ") GROUP BY fingerprint, ua)",
            (ip, ip),
        ).fetchone()["c"]
        fp_rows = conn.execute(
            "SELECT fingerprint, ua, COUNT(*) AS records, MAX(ts) AS last_seen FROM ("
            "SELECT fingerprint, ua, ts FROM visit_log WHERE ip_raw = ? "
            "UNION ALL SELECT fingerprint, ua, ts FROM visit_activity WHERE ip_raw = ?"
            ") GROUP BY fingerprint, ua ORDER BY last_seen DESC, fingerprint, ua LIMIT ? OFFSET ?",
            (ip, ip, page_size, fingerprint_offset),
        ).fetchall()
        activity_total = conn.execute(
            "SELECT COUNT(*) AS c FROM visit_activity WHERE ip_raw = ?", (ip,),
        ).fetchone()["c"]
        activity_rows = conn.execute(
            "SELECT ts, path, duration_seconds FROM visit_activity "
            "WHERE ip_raw = ? ORDER BY id DESC LIMIT ? OFFSET ?",
            (ip, page_size, activity_offset),
        ).fetchall()
    mask_enabled = (common.get_setting("ip_mask_enabled", "1") or "1").strip() != "0"
    fp_items = [{
        "last_seen": r["last_seen"], "records": r["records"], "ua": (r["ua"] or "")[:200],
        "fingerprint": _fingerprint_obj(r["fingerprint"]),
    } for r in fp_rows]
    activity_items = [{
        "ts": r["ts"], "path": (r["path"] or "")[:200],
        "duration_seconds": min(3600, max(0, int(r["duration_seconds"] or 0))),
    } for r in activity_rows]
    return {
        "ip_display": security.mask_ip(ip) if mask_enabled else ip,
        "fingerprints": fp_items, "fingerprints_total": fp_total,
        "fingerprint_offset": fingerprint_offset, "fingerprint_page_size": page_size,
        "activities": activity_items, "activities_total": activity_total,
        "activity_offset": activity_offset, "activity_page_size": page_size,
    }


@router.get("/visits/geo")
async def visits_geo(request: Request):
    """各国家访问累计（geo_daily，不随访客日志清理）。"""
    common.require_cap(request, "ip")
    from . import geo
    _kick_geo_lookup(8)
    return geo.country_totals()


class BanFromLogPayload(BaseModel):
    scope: str = Field(default="ip")  # ip | subnet（v4 封 /24，v6 封 /48）
    reason: str = Field(default="", max_length=200)


@router.post("/visits/{visit_id}/ban")
async def ban_from_visit(visit_id: int, payload: BanFromLogPayload, request: Request):
    user = common.require_cap(request, "ip")
    import ipaddress

    with db.connect() as conn:
        row = conn.execute("SELECT ip_raw FROM visit_log WHERE id = ?", (visit_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail=f"日志已过期（当前只保留 {site_guard.log_retention_hours()} 小时）")
        try:
            addr = ipaddress.ip_address(row["ip_raw"])
        except ValueError:
            raise HTTPException(status_code=400, detail="IP 无法解析")
        if payload.scope == "subnet":
            cidr = f"{addr}/24" if addr.version == 4 else f"{addr}/48"
            cidr = str(ipaddress.ip_network(cidr, strict=False))
        else:
            cidr = f"{addr}/{'32' if addr.version == 4 else '128'}"
        reason = (payload.reason or "管理员从访客日志封禁").strip()[:200]
        conn.execute(
            "INSERT OR IGNORE INTO ip_blocks(cidr, reason, created_at, created_by) VALUES (?, ?, ?, ?)",
            (cidr, reason, security.iso_now(), user["username"]),
        )
        conn.commit()
    security.invalidate_blocklist()
    return {"ok": True, "cidr": cidr, "self": _self_hit(cidr, request)}


# ---------- IP 封禁（支持 IPv4/IPv6/CIDR/批量） ----------
@router.get("/blocks")
async def list_blocks(request: Request):
    common.require_cap(request, "ip")
    with db.connect() as conn:
        rows = conn.execute("SELECT id, cidr, reason, created_at, created_by FROM ip_blocks ORDER BY id DESC").fetchall()
    return {"items": [dict(r) for r in rows], "total": len(rows)}


class BlockPayload(BaseModel):
    entry: str = Field(min_length=1, max_length=64)
    reason: str = Field(default="", max_length=200)


class BlockBulkPayload(BaseModel):
    text: str = Field(min_length=1, max_length=100_000)
    reason: str = Field(default="", max_length=200)


@router.post("/blocks")
async def add_block(payload: BlockPayload, request: Request):
    user = common.require_cap(request, "ip")
    cidr = security.normalize_ip_or_cidr(payload.entry)
    if not cidr:
        raise HTTPException(status_code=400, detail="无法识别的 IP/CIDR（支持 IPv4、IPv6，如 1.2.3.4 或 203.0.113.0/24）")
    with db.connect() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO ip_blocks(cidr, reason, created_at, created_by) VALUES (?, ?, ?, ?)",
            (cidr, payload.reason.strip()[:200] or "手动封禁", security.iso_now(), user["username"]),
        )
        conn.commit()
    security.invalidate_blocklist()
    return {"ok": True, "cidr": cidr, "self": _self_hit(cidr, request)}


@router.post("/blocks/bulk")
async def add_blocks_bulk(payload: BlockBulkPayload, request: Request):
    user = common.require_cap(request, "ip")
    entries, invalid = security.parse_block_list(payload.text)
    if not entries:
        return {"ok": True, "added": 0, "invalid": invalid}
    added = 0
    with db.connect() as conn:
        for cidr in entries:
            cur = conn.execute(
                "INSERT OR IGNORE INTO ip_blocks(cidr, reason, created_at, created_by) VALUES (?, ?, ?, ?)",
                (cidr, payload.reason.strip()[:200] or "批量封禁", security.iso_now(), user["username"]),
            )
            added += cur.rowcount or 0
        conn.commit()
    security.invalidate_blocklist()
    self_hit = any(_self_hit(c, request) for c in entries)
    return {"ok": True, "added": added, "total_parsed": len(entries), "invalid": invalid, "self": self_hit}


@router.delete("/blocks/{block_id}")
async def remove_block(block_id: int, request: Request):
    common.require_cap(request, "ip")
    with db.connect() as conn:
        cur = conn.execute("DELETE FROM ip_blocks WHERE id = ?", (block_id,))
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="封禁记录不存在")
        conn.commit()
    security.invalidate_blocklist()
    return {"ok": True}


@router.get("/blocks/export")
async def export_blocks(request: Request):
    common.require_cap(request, "ip")
    with db.connect() as conn:
        rows = conn.execute("SELECT cidr, reason, created_at FROM ip_blocks ORDER BY id").fetchall()
    lines = ["# 我的博客 - IP 封禁清单（CIDR）"]
    lines += [f"{r['cidr']}  # {r['reason']}（{r['created_at']}）" for r in rows]
    return Response(
        content="\n".join(lines) + "\n",
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="ip-blocks.txt"'},
    )


# ---------- 账号批量管理 ----------
@router.get("/accounts")
async def list_accounts(request: Request):
    common.require_full_admin(request)
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT id, username, role, disabled, created_at FROM admin_users ORDER BY id"
        ).fetchall()
    return {"items": [dict(r) for r in rows]}


class AccountPayload(BaseModel):
    username: str = Field(min_length=2, max_length=32)
    password: Optional[str] = Field(default=None, min_length=common.MIN_PASSWORD_LEN, max_length=256)
    role: str = Field(default="editor")


@router.post("/accounts")
async def create_account(payload: AccountPayload, request: Request):
    common.require_full_admin(request)
    username = payload.username.strip()
    if not _valid_username(username):
        raise HTTPException(status_code=400, detail="用户名需为 2-32 位字母、数字、-_. 或中文")
    role = payload.role if payload.role in common.ROLES else "editor"
    password = payload.password or _gen_password()
    # PBKDF2 先在线程池里算好，再进写事务（检查 + 插入原子，同 setup）
    pw_hash = await asyncio.to_thread(security.hash_password, password)
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM admin_users WHERE username = ?", (username,)).fetchone():
            conn.rollback()
            raise HTTPException(status_code=409, detail="用户名已存在")
        conn.execute(
            "INSERT INTO admin_users(username, password_hash, role, disabled, created_at) VALUES (?, ?, ?, 0, ?)",
            (username, pw_hash, role, security.iso_now()),
        )
        conn.commit()
    return {"ok": True, "username": username, "password": None if payload.password else password}


class AccountBulkPayload(BaseModel):
    text: str = Field(min_length=1, max_length=100_000)
    role: str = Field(default="editor")
    default_password: Optional[str] = Field(default=None, min_length=common.MIN_PASSWORD_LEN, max_length=256)


@router.post("/accounts/bulk")
async def create_accounts_bulk(payload: AccountBulkPayload, request: Request):
    """批量建号：每行一个用户名，或 用户名:密码；缺省密码时自动生成随机密码。"""
    common.require_full_admin(request)
    role = payload.role if payload.role in common.ROLES else "editor"
    # 先解析全部条目，再在线程池里批量算好 PBKDF2（每条 ~0.2s，几百行就是分钟级）：
    # 既不能在事件循环上逐条算，也不能拿着写事务逐条算。
    prepared: list = []  # (username, password, gen)
    seen_names: set[str] = set()
    invalid: list[str] = []  # 保留旧响应字段的字符串数组形状，不回传明文密码
    invalid_details: list[dict] = []
    skipped: list[str] = []
    with db.connect() as conn:
        existing_names = {
            str(r["username"]).casefold()
            for r in conn.execute("SELECT username FROM admin_users").fetchall()
        }
    for line_number, raw in enumerate(payload.text.splitlines(), start=1):
        # 仅整行注释：# 是合法密码字符，不能把行内内容静默截断。
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        line = raw
        if ":" in line:
            username, password = line.split(":", 1)
            username = username.strip()
        elif "：" in line:
            username, password = line.split("：", 1)
            username = username.strip()
        else:
            username, password = line.strip(), (payload.default_password or "")
        if not _valid_username(username):
            safe_username = username[:32] or "（无法识别）"
            invalid.append(safe_username)
            invalid_details.append({"line": line_number, "username": safe_username, "reason": "用户名格式无效"})
            continue
        # 批量建号也必须遵守和单个建号一样的密码长度限制：以前这里只校验
        # 用户名，`用户名:x` 会绕过 MIN_PASSWORD_LEN 建出 1 位密码的账号。
        if password and not (common.MIN_PASSWORD_LEN <= len(password) <= 256):
            invalid.append(username)
            invalid_details.append({"line": line_number, "username": username, "reason": f"密码长度须为 {common.MIN_PASSWORD_LEN}–256 位"})
            continue
        # 先去重并跳过已存在账号，避免重复行浪费 PBKDF2 算力。
        name_key = username.casefold()
        if name_key in seen_names or name_key in existing_names:
            skipped.append(username)
            continue
        seen_names.add(name_key)
        gen = None
        if not password:
            password = _gen_password()
            gen = password
        prepared.append((username, password, gen))
        if len(prepared) >= 500:
            break

    def _hash_all():
        return [(u, security.hash_password(p), p, g) for u, p, g in prepared]

    hashed = await asyncio.to_thread(_hash_all)
    created, failed = [], []
    with db.connect() as conn:
        # 检查 + 插入必须在一个写事务里：并发建号 / 重复导入不能绕过同名检查
        conn.execute("BEGIN IMMEDIATE")
        for username, pw_hash, _password, gen in hashed:
            if conn.execute("SELECT 1 FROM admin_users WHERE username = ?", (username,)).fetchone():
                skipped.append(username)
                continue
            try:
                conn.execute(
                    "INSERT INTO admin_users(username, password_hash, role, disabled, created_at) VALUES (?, ?, ?, 0, ?)",
                    (username, pw_hash, role, security.iso_now()),
                )
            except sqlite3.IntegrityError:
                failed.append({"username": username, "reason": "数据库约束冲突；请检查用户名是否已存在"})
                continue
            created.append({"username": username, "password": gen})
        conn.commit()
    return {"ok": True, "created": created, "skipped": skipped, "invalid": invalid, "invalid_details": invalid_details, "failed": failed}


class AccountUpdatePayload(BaseModel):
    role: Optional[str] = None
    disabled: Optional[bool] = None
    password: Optional[str] = Field(default=None, min_length=common.MIN_PASSWORD_LEN, max_length=256)


@router.put("/accounts/{user_id}")
async def update_account(user_id: int, payload: AccountUpdatePayload, request: Request):
    actor = common.require_full_admin(request)
    # PBKDF2 先在线程池里算好，别拿着 BEGIN IMMEDIATE 写锁做 ~0.2s 的哈希
    pw_hash = await asyncio.to_thread(security.hash_password, payload.password) if payload.password else None
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT id, role, disabled FROM admin_users WHERE id = ?", (user_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="账号不存在")
        if actor["id"] == user_id and payload.disabled:
            raise HTTPException(status_code=400, detail="不能禁用自己")
        updates, params = [], []
        if payload.role in common.ROLES:
            if user_id == actor["id"] and payload.role != "admin":
                raise HTTPException(status_code=400, detail="不能把自己降级（避免把自己锁在门外）")
            updates.append("role = ?")
            params.append(payload.role)
        if payload.disabled is not None:
            updates.append("disabled = ?")
            params.append(1 if payload.disabled else 0)
        resulting_role = payload.role if payload.role in common.ROLES else row["role"]
        resulting_disabled = int(payload.disabled) if payload.disabled is not None else int(row["disabled"])
        if (row["role"] == "admin" and not row["disabled"]
                and (resulting_role != "admin" or resulting_disabled)):
            active_admins = conn.execute(
                "SELECT COUNT(*) FROM admin_users WHERE role = 'admin' AND disabled = 0"
            ).fetchone()[0]
            if active_admins <= 1:
                raise HTTPException(status_code=400, detail="至少需要保留一个可用的管理员账号")
        password_changed = False
        if payload.password:
            updates.append("password_hash = ?")
            params.append(pw_hash)
            password_changed = True
        if updates:
            params.append(user_id)
            conn.execute(f"UPDATE admin_users SET {', '.join(updates)} WHERE id = ?", params)
            if payload.disabled:
                conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
            elif password_changed:
                # 改密码必须让旧会话失效，否则拿到过 cookie 的人还能继续用；
                # 管理员改自己的密码时保留当前会话（含同名影子 cookie 对应的会话），
                # 避免刚保存就被踢回登录页。
                keep = ({security.session_token_hash(t) for t in common.session_tokens(request)}
                        if user_id == actor["id"] else set())
                marks = ",".join("?" for _ in keep) or "''"
                conn.execute(
                    f"DELETE FROM sessions WHERE user_id = ? AND token_hash NOT IN ({marks})",
                    [user_id, *sorted(keep)],
                )
            conn.commit()
    return {"ok": True}


@router.delete("/accounts/{user_id}")
async def delete_account(user_id: int, request: Request):
    actor = common.require_full_admin(request)
    if actor["id"] == user_id:
        raise HTTPException(status_code=400, detail="不能删除自己")
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT role, disabled FROM admin_users WHERE id = ?", (user_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="账号不存在")
        if row["role"] == "admin" and not row["disabled"]:
            admins = conn.execute("SELECT COUNT(*) AS c FROM admin_users WHERE role='admin' AND disabled=0").fetchone()["c"]
            if admins <= 1:
                raise HTTPException(status_code=400, detail="至少需要保留一个可用的管理员账号")
        conn.execute("DELETE FROM admin_users WHERE id = ?", (user_id,))
        conn.commit()
    return {"ok": True}


class BulkActionPayload(BaseModel):
    ids: list[int] = Field(min_length=1, max_length=1000)
    action: str  # disable | enable | delete | reset_password


@router.post("/accounts/bulk-action")
async def bulk_action_accounts(payload: BulkActionPayload, request: Request):
    actor = common.require_full_admin(request)
    action = payload.action
    if action not in ("disable", "enable", "delete", "reset_password"):
        raise HTTPException(status_code=400, detail="不支持的批量操作")
    results = []
    # reset_password 的 PBKDF2 很贵（每账号 ~0.2s）：先在事务外、在线程池里批量
    # 算好哈希，别拿着 BEGIN IMMEDIATE 写锁逐个算——1000 个账号 ≈ 200 秒写锁
    # 外加事件循环假死，整个后台「没反应」。
    reset_pw: dict[int, tuple[str, str]] = {}
    if action == "reset_password":
        def _hash_all() -> dict[int, tuple[str, str]]:
            out: dict[int, tuple[str, str]] = {}
            for uid in dict.fromkeys(payload.ids):
                pw = _gen_password()
                out[uid] = (pw, security.hash_password(pw))
            return out

        reset_pw = await asyncio.to_thread(_hash_all)
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        for uid in dict.fromkeys(payload.ids):
            row = conn.execute("SELECT id, username, role, disabled FROM admin_users WHERE id = ?", (uid,)).fetchone()
            if row is None:
                results.append({"id": uid, "ok": False, "detail": "不存在"})
                continue
            if uid == actor["id"] and action in ("disable", "delete"):
                results.append({"id": uid, "username": row["username"], "ok": False, "detail": "不能对自己执行该操作"})
                continue
            if action == "disable":
                if row["role"] == "admin" and not row["disabled"]:
                    active_admins = conn.execute(
                        "SELECT COUNT(*) FROM admin_users WHERE role = 'admin' AND disabled = 0"
                    ).fetchone()[0]
                    if active_admins <= 1:
                        results.append({"id": uid, "username": row["username"], "ok": False,
                                        "detail": "至少保留一个可用管理员"})
                        continue
                conn.execute("UPDATE admin_users SET disabled = 1 WHERE id = ?", (uid,))
                conn.execute("DELETE FROM sessions WHERE user_id = ?", (uid,))
                results.append({"id": uid, "username": row["username"], "ok": True})
            elif action == "enable":
                conn.execute("UPDATE admin_users SET disabled = 0 WHERE id = ?", (uid,))
                results.append({"id": uid, "username": row["username"], "ok": True})
            elif action == "delete":
                if row["role"] == "admin" and not row["disabled"]:
                    admins = conn.execute("SELECT COUNT(*) AS c FROM admin_users WHERE role='admin' AND disabled=0").fetchone()["c"]
                    if admins <= 1:
                        results.append({"id": uid, "username": row["username"], "ok": False, "detail": "至少保留一个管理员"})
                        continue
                conn.execute("DELETE FROM admin_users WHERE id = ?", (uid,))
                results.append({"id": uid, "username": row["username"], "ok": True})
            elif action == "reset_password":
                new_pw, new_hash = reset_pw[uid]
                conn.execute("UPDATE admin_users SET password_hash = ? WHERE id = ?", (new_hash, uid))
                conn.execute("DELETE FROM sessions WHERE user_id = ?", (uid,))
                results.append({"id": uid, "username": row["username"], "ok": True, "password": new_pw})
        conn.commit()
    return {"ok": True, "results": results}


# ---------- 登录设备与会话（安全页） ----------
@router.get("/sessions")
async def list_sessions(request: Request):
    """当前账号的登录设备：创建时间、到期时间、IP、UA，可单独下线。"""
    user = common.require_admin(request)
    # 与 current_admin / change_password 一致：兼容同名影子 Cookie，避免把当前会话误标成非当前。
    current_hashes = {security.session_token_hash(t) for t in common.session_tokens(request)}
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT rowid AS sid, token_hash, created_at, expires_at, ua, ip "
            "FROM sessions WHERE user_id = ? ORDER BY created_at DESC",
            (user["id"],),
        ).fetchall()
    items = []
    for r in rows:
        items.append({
            "id": r["sid"],
            "created_at": r["created_at"],
            "expires_at": r["expires_at"],
            "ua": r["ua"] or "",
            "ip": r["ip"] or "",
            "current": r["token_hash"] in current_hashes,
        })
    return {"items": items}


@router.delete("/sessions/{sid}")
async def revoke_session(sid: int, request: Request):
    user = common.require_admin(request)
    with db.connect() as conn:
        row = conn.execute("SELECT user_id FROM sessions WHERE rowid = ?", (sid,)).fetchone()
        if row is None or row["user_id"] != user["id"]:
            raise HTTPException(status_code=404, detail="会话不存在")
        conn.execute("DELETE FROM sessions WHERE rowid = ?", (sid,))
        conn.commit()
    return {"ok": True}


@router.post("/sessions/revoke-others")
async def revoke_other_sessions(request: Request):
    user = common.require_admin(request)
    keep = {security.session_token_hash(t) for t in common.session_tokens(request)}
    marks = ",".join("?" for _ in keep) or "''"
    with db.connect() as conn:
        cur = conn.execute(
            f"DELETE FROM sessions WHERE user_id = ? AND token_hash NOT IN ({marks})",
            [user["id"], *sorted(keep)],
        )
        conn.commit()
        removed = cur.rowcount
    return {"ok": True, "removed": removed}


@router.get("/security/audit")
async def security_audit(request: Request, limit: int = 20):
    """最近的后台登录记录（含失败原因、IP、UA），只给管理员 / 副管理员看。"""
    common.require_cap(request, "settings")
    limit = min(100, max(1, limit))
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT ts, username, ip, ok, reason, ua FROM admin_login_log ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return {"items": [dict(r) for r in rows]}
