"""博客侧边栏留言板：公开留言 / 图片上传 / 管理员审核、回复与批量管理。

设计约束：
* 留言列表永远分页，前台侧栏只取 3 条，弹层每次取 10 条，万条留言也不会一次性渲染；
* 留言图片复用媒体管线（本地 / Telegram 都能存），用 media.purpose='comment' 与媒体库隔离；
* 后台列表同样是服务端分页 + 搜索，批量操作只处理当前页选中的 ID；
* Turnstile / 频率限制都可配置；启用人机验证但密钥缺失时 fail-closed。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
from typing import List, Optional

from fastapi import APIRouter, HTTPException, Request, UploadFile
from pydantic import BaseModel, Field
from starlette.datastructures import UploadFile as StarletteUploadFile
from starlette.formparsers import MultiPartException

from . import common, db, media_store, security, sensitive_words, turnstile
from .config import DATA_DIR
from .image_types import is_display_image_mime
from .shared_limits import SharedWindow

router = APIRouter()

MAX_IMAGES = 7
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_NAME = 40
MAX_EMAIL = 120
MAX_CONTENT = 2000
MAX_REPLY = 1000
COMMENT_PAGE_SIZE = 6

DEFAULT_RATE_LIMIT = 5
DEFAULT_RATE_WINDOW_MINUTES = 10
MAX_RATE_LIMIT = 100
MAX_RATE_WINDOW_MINUTES = 1440

COMMENT_SETTING_KEYS = [
    "comments_enabled", "comments_turnstile",
    "comments_rate_limit", "comments_rate_window_minutes",
    # 两套内置敏感词库（海外法规 / 中国大陆），独立开关，默认都不开。
    "comments_sw_overseas", "comments_sw_cn",
]

# 留言次数限流改为 SQLite 固定窗口：多 worker 时不会各算一份，且独立命名空间。
_comment_hits = SharedWindow("comment")
_comment_turnstile_hits = SharedWindow("comment-ts")
_COMMENT_TURNSTILE_WINDOW = 60.0
_COMMENT_TURNSTILE_PER_MINUTE = 20

_EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,120}$")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _to_int(value, default: int, lo: int, hi: int) -> int:
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, number))


# 单次留言图片总字节上限 + 每日全局 / 每 IP 字节配额。
# 仅按「次数」限流时，一个 IP 每次 7×8MB 就能写几百 MB；这里把字节也封顶。
COMMENT_TOTAL_BYTES = _to_int(os.environ.get("MYBLOG_COMMENT_TOTAL_MB"), 32, 1, 64) * 1024 * 1024
COMMENT_DAILY_BYTES = _to_int(os.environ.get("MYBLOG_COMMENT_DAILY_MB"), 256, 1, 4096) * 1024 * 1024
COMMENT_IP_DAILY_BYTES = _to_int(os.environ.get("MYBLOG_COMMENT_IP_DAILY_MB"), 64, 1, 1024) * 1024 * 1024
# 磁盘低水位：低于此值时匿名留言只允许文字，避免把数据盘写满后连 SQLite 都写不了。
COMMENT_DISK_MIN_BYTES = _to_int(os.environ.get("MYBLOG_COMMENT_DISK_MIN_MB"), 512, 64, 65536) * 1024 * 1024


def _settings() -> dict:
    s = common.get_settings_dict(COMMENT_SETTING_KEYS)
    enabled = (s["comments_enabled"] or "1") == "1"
    turnstile_on = (s["comments_turnstile"] or "0") == "1"
    ts = turnstile.config()
    # 开启但缺密钥时由 create_comment 返回 503；不能悄悄 fail-open。
    requested = bool(enabled and turnstile_on and ts.get("enabled"))
    effective_turnstile = bool(requested and ts.get("configured") and ts.get("site_key"))
    return {
        "enabled": enabled,
        "turnstile_enabled": turnstile_on,
        "turnstile": effective_turnstile,
        "turnstile_requested": requested,
        "site_key": (ts.get("site_key") or "") if effective_turnstile else "",
        "turnstile_ready": bool(ts.get("configured") and ts.get("enabled")),
        "turnstile_global_enabled": bool(ts.get("enabled")),
        "turnstile_configured": bool(ts.get("configured")),
        "rate_limit": _to_int(s["comments_rate_limit"], DEFAULT_RATE_LIMIT, 0, MAX_RATE_LIMIT),
        "rate_window_minutes": _to_int(
            s["comments_rate_window_minutes"], DEFAULT_RATE_WINDOW_MINUTES, 1, MAX_RATE_WINDOW_MINUTES
        ),
        # 词库开关只给后台用；public_config 不透出，博客侧看不到任何相关字样。
        "sw_overseas": (s["comments_sw_overseas"] or "0") == "1",
        "sw_cn": (s["comments_sw_cn"] or "0") == "1",
    }


def public_config() -> dict:
    cfg = _settings()
    return {
        "enabled": cfg["enabled"],
        "turnstile": cfg["turnstile"],
        "site_key": cfg["site_key"],
        "rate_limit": cfg["rate_limit"],
        "rate_window_minutes": cfg["rate_window_minutes"],
        "max_images": MAX_IMAGES,
    }


def _admin_settings() -> dict:
    cfg = _settings()
    return {
        "enabled": cfg["enabled"],
        "turnstile_enabled": cfg["turnstile_enabled"],
        "turnstile": cfg["turnstile"],
        "turnstile_ready": cfg["turnstile_ready"],
        "turnstile_global_enabled": cfg["turnstile_global_enabled"],
        "turnstile_configured": cfg["turnstile_configured"],
        "rate_limit": cfg["rate_limit"],
        "rate_window_minutes": cfg["rate_window_minutes"],
        "comments_sw_overseas": cfg["sw_overseas"],
        "comments_sw_cn": cfg["sw_cn"],
        "max_images": MAX_IMAGES,
    }


def _clean_name(value: str) -> str:
    name = " ".join(str(value or "").replace("\u3000", " ").split())[:MAX_NAME]
    if not name:
        raise HTTPException(status_code=400, detail="请填写名字")
    return name


def _clean_email(value: str) -> str:
    email = str(value or "").strip()[:MAX_EMAIL]
    if email and not _EMAIL_RE.fullmatch(email):
        raise HTTPException(status_code=400, detail="邮箱格式不对（也可以留空）")
    return email


def _clean_content(value: str) -> str:
    content = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    content = _CTRL_RE.sub("", content).strip()
    if not content:
        raise HTTPException(status_code=400, detail="留言内容不能为空")
    if len(content) > MAX_CONTENT:
        raise HTTPException(status_code=400, detail=f"留言最多 {MAX_CONTENT} 个字符")
    return content


def _clean_reply(value: str) -> str:
    reply = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    reply = _CTRL_RE.sub("", reply).strip()
    if len(reply) > MAX_REPLY:
        raise HTTPException(status_code=400, detail=f"回复最多 {MAX_REPLY} 个字符")
    return reply


def _safe_images(raw) -> list[int]:
    try:
        values = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    if not isinstance(values, list):
        return []
    out: list[int] = []
    for value in values[:MAX_IMAGES]:
        mid = common.safe_row_id(value)
        if mid and mid not in out:
            out.append(mid)
    return out


def _valid_image_ids(conn, ids: list[int]) -> set[int]:
    if not ids:
        return set()
    # 这里不能按单条留言的 7 张上限截断：一页 100 条留言最多有 700 个不同 id。
    unique = list(dict.fromkeys(ids))[:900]
    placeholders = ",".join("?" * len(unique))
    rows = conn.execute(
        f"SELECT id, mime FROM media WHERE id IN ({placeholders})",
        tuple(unique),
    ).fetchall()
    return {int(r["id"]) for r in rows if is_display_image_mime(r["mime"])}


def _public_item(row, valid: set[int]) -> dict:
    images = [mid for mid in _safe_images(row["images"]) if mid in valid]
    return {
        "id": int(row["id"]),
        "name": row["name"] or "",
        "content": row["content"] or "",
        "images": images,
        "reply": row["reply"] or "",
        "created_at": row["created_at"],
        "replied_at": row["replied_at"],
    }


def _public_rows(conn, rows) -> list[dict]:
    all_ids: list[int] = []
    for row in rows:
        all_ids.extend(_safe_images(row["images"]))
    valid = _valid_image_ids(conn, all_ids)
    return [_public_item(row, valid) for row in rows]


@router.get("/api/comments")
async def list_comments(page: int = 1, per_page: int = COMMENT_PAGE_SIZE):
    """公开留言：只返回 visible=1 的留言，不暴露邮箱 / IP。"""
    cfg = public_config()
    page = common.clamp_page(page)
    per_page = min(20, max(1, int(per_page or COMMENT_PAGE_SIZE)))
    if not cfg["enabled"]:
        return {"items": [], "total": 0, "page": 1, "pages": 0, "per_page": per_page, "config": cfg}
    offset = (page - 1) * per_page
    with db.connect() as conn:
        total = int(conn.execute("SELECT COUNT(*) FROM comments WHERE visible = 1").fetchone()[0])
        rows = conn.execute(
            "SELECT id, name, content, images, reply, created_at, replied_at "
            "FROM comments WHERE visible = 1 ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
            (per_page, offset),
        ).fetchall()
        items = _public_rows(conn, rows)
    return {
        "items": items,
        "total": total,
        "page": page,
        "pages": (total + per_page - 1) // per_page,
        "per_page": per_page,
        "config": cfg,
    }


def _quota_scopes(ip: str) -> tuple[str, str]:
    return "global", f"ip:{(ip or '')[:64]}"


def _reserve_comment_quota(ip: str, amount: int, day: str | None = None) -> bool:
    """原子预占留言图片字节；全局或单 IP 超额时返回 False。"""
    amount = max(0, int(amount or 0))
    if amount <= 0:
        return True
    day = day or security.today_str()
    global_scope, ip_scope = _quota_scopes(ip)
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute(
            "SELECT scope, bytes FROM comment_quota WHERE day = ? AND scope IN (?, ?)",
            (day, global_scope, ip_scope),
        ).fetchall()
        used = {r["scope"]: int(r["bytes"] or 0) for r in rows}
        if used.get(global_scope, 0) + amount > COMMENT_DAILY_BYTES:
            conn.rollback()
            return False
        if used.get(ip_scope, 0) + amount > COMMENT_IP_DAILY_BYTES:
            conn.rollback()
            return False
        for scope in (global_scope, ip_scope):
            conn.execute(
                "INSERT INTO comment_quota(scope, day, bytes) VALUES (?, ?, ?) "
                "ON CONFLICT(scope, day) DO UPDATE SET bytes = bytes + excluded.bytes",
                (scope, day, amount),
            )
        # 只保留最近一周，避免大量一次性 IP 让表无限增长。
        conn.execute("DELETE FROM comment_quota WHERE day < date('now', '-8 day')")
        conn.commit()
    return True


def _release_comment_quota(ip: str, amount: int, day: str | None = None) -> None:
    amount = max(0, int(amount or 0))
    if amount <= 0:
        return
    day = day or security.today_str()
    with db.connect() as conn:
        for scope in _quota_scopes(ip):
            conn.execute(
                "UPDATE comment_quota SET bytes = CASE WHEN bytes > ? THEN bytes - ? ELSE 0 END "
                "WHERE scope = ? AND day = ?",
                (amount, amount, scope, day),
            )
        conn.commit()


def _estimated_upload_bytes(files: list[UploadFile]) -> int:
    """按 UploadFile.size 预估；拿不到大小时按单文件上限保守估计。"""
    total = 0
    for upload in files:
        try:
            size = int(getattr(upload, "size", 0) or 0)
        except (TypeError, ValueError):
            size = 0
        total += min(MAX_IMAGE_BYTES, size if size > 0 else MAX_IMAGE_BYTES)
    return min(total, COMMENT_TOTAL_BYTES)


async def _delete_media_later(ids: list[int]) -> None:
    unique = [mid for mid in (common.safe_row_id(v) for v in ids) if mid]
    if not unique:
        return
    # 仅允许删除 purpose='comment' 的附件，防止异常/篡改备份将留言指向媒体库或封面后误删。
    placeholders = ",".join("?" * len(unique))
    with db.connect() as conn:
        allowed = [
            int(r["id"]) for r in conn.execute(
                f"SELECT id FROM media WHERE purpose = 'comment' AND id IN ({placeholders})",
                tuple(unique),
            ).fetchall()
        ]
    for mid in sorted(set(allowed)):
        try:
            await media_store.delete_media(mid)
        except Exception:
            # 清理失败不影响留言删除；媒体库不会再展示 purpose=comment 的孤儿。
            logging.getLogger("myblog").warning("删除留言图片 %s 失败", mid, exc_info=True)


@router.post("/api/comments")
async def create_comment(request: Request):
    """Parse the public multipart form with strict field/file-count limits."""
    try:
        async with request.form(max_files=MAX_IMAGES, max_fields=8, max_part_size=64 * 1024) as form:
            def text_field(name: str) -> str:
                value = form.get(name, "")
                return value if isinstance(value, str) else ""

            images = [item for item in form.getlist("images") if isinstance(item, StarletteUploadFile)]
            return await _create_comment_impl(
                request,
                text_field("name"), text_field("email"), text_field("content"),
                text_field("turnstile_token"), images,
            )
    except MultiPartException as exc:
        raise HTTPException(status_code=400, detail=f"留言表单超出限制或格式无效（最多 {MAX_IMAGES} 张图片）") from exc


async def _create_comment_impl(request: Request, name: str, email: str, content: str,
                               turnstile_token: str, images: list[UploadFile]):
    cfg = _settings()
    if not cfg["enabled"]:
        raise HTTPException(status_code=403, detail="留言板已关闭")
    clean_name = _clean_name(name)
    clean_email = _clean_email(email)
    clean_content = _clean_content(content)
    # 内置敏感词库（后台两套独立开关）。放在最前面：不落库、不占配额、
    # 也不再走人机验证的出站请求。回复只回一条与原因无关的通用失败信息 ——
    # 博客留言区保持原样，不出现任何「敏感词」字样（产品要求）。
    # 大词库 + 长留言的匹配是纯 CPU 工作，丢进线程池避免卡住事件循环。
    if await asyncio.to_thread(
        sensitive_words.hit, clean_name, clean_content,
        overseas=cfg["sw_overseas"], cn=cfg["sw_cn"],
    ):
        raise HTTPException(status_code=400, detail="留言发送失败，请稍后再试")
    real_files = [f for f in (images or []) if f is not None and (f.filename or "").strip()]
    if len(real_files) > MAX_IMAGES:
        raise HTTPException(status_code=400, detail=f"一次最多上传 {MAX_IMAGES} 张图片")
    if real_files:
        try:
            free = shutil.disk_usage(DATA_DIR).free
        except OSError:
            free = 0
        if free < COMMENT_DISK_MIN_BYTES:
            raise HTTPException(
                status_code=507,
                detail="服务器磁盘剩余空间不足，暂时只能发送文字留言",
            )

    ip = common.client_ip(request)
    if cfg["rate_limit"] > 0:
        window = cfg["rate_window_minutes"] * 60
        if _comment_hits.hit(ip, window=window) > cfg["rate_limit"]:
            raise HTTPException(
                status_code=429,
                detail=f"留言太频繁，请 {cfg['rate_window_minutes']} 分钟后再试",
            )
    if cfg.get("turnstile_requested") and not cfg.get("turnstile_ready"):
        raise HTTPException(status_code=503, detail="留言人机验证已开启但未配置 Site/Secret Key，请联系管理员")
    if cfg["turnstile"]:
        if _comment_turnstile_hits.hit(ip, window=_COMMENT_TURNSTILE_WINDOW) > _COMMENT_TURNSTILE_PER_MINUTE:
            raise HTTPException(status_code=429, detail="验证请求太频繁，请稍后再试")
        ok, err = await turnstile.verify_token(turnstile_token or "", ip)
        if not ok:
            raise HTTPException(status_code=403, detail=err or "人机验证未通过，请重试")

    # 先按保守大小预占每日配额，避免并发请求在「检查 → 上传」之间把额度挤爆。
    # UploadFile.size 不可用时按单文件上限估计；上传完成后再把多占的部分退回。
    reserved = _estimated_upload_bytes(real_files)
    # Keep the reservation day stable across midnight; releases must decrement the
    # exact bucket that was charged, not whichever UTC day the upload completes on.
    quota_day = security.today_str()
    if reserved and not _reserve_comment_quota(ip, reserved, quota_day):
        raise HTTPException(status_code=429, detail="今天的留言图片额度已用完，请明天再试或只发文字")
    charged = reserved
    stored: list[int] = []
    try:
        uploaded = 0
        for upload in real_files:
            remaining = COMMENT_TOTAL_BYTES - uploaded
            if remaining <= 0:
                raise HTTPException(
                    status_code=413,
                    detail=f"一次留言的图片总大小不能超过 {COMMENT_TOTAL_BYTES // 1024 // 1024}MB",
                )
            result = await media_store.store_upload(
                upload, kind="library", image_only=True,
                max_bytes=min(MAX_IMAGE_BYTES, remaining), purpose="comment",
            )
            size = int(result.get("size") or 0)
            uploaded += size
            if uploaded > COMMENT_TOTAL_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail=f"一次留言的图片总大小不能超过 {COMMENT_TOTAL_BYTES // 1024 // 1024}MB",
                )
            mid = common.safe_row_id(result.get("id"))
            if not mid:
                raise HTTPException(status_code=500, detail="图片保存失败，请重试")
            stored.append(mid)
        if charged > uploaded:
            _release_comment_quota(ip, charged - uploaded, quota_day)
            charged = uploaded
        now = security.iso_now()
        # 默认脱敏；后台关闭「访客 IP 脱敏」后，新留言按完整 IP 保存，便于
        # 管理员处理垃圾留言。历史留言已经保存的是脱敏值，无法反向还原。
        mask_enabled = (common.get_setting("ip_mask_enabled", "1") or "1").strip() != "0"
        with db.connect() as conn:
            cur = conn.execute(
                "INSERT INTO comments(name, email, content, images, reply, visible, ip_mask, ip_raw, ua, created_at) "
                "VALUES (?, ?, ?, ?, '', 1, ?, ?, ?, ?)",
                (
                    clean_name, clean_email, clean_content, json.dumps(stored, ensure_ascii=False),
                    security.mask_ip(ip), "" if mask_enabled else ip[:64], common.ua_of(request), now,
                ),
            )
            comment_id = cur.lastrowid
            conn.commit()
    except BaseException:
        if charged:
            _release_comment_quota(ip, charged, quota_day)
        await _delete_media_later(stored)
        raise
    return {"ok": True, "id": comment_id, "images": stored}


# ------------------------------ 管理后台 ------------------------------
class CommentUpdatePayload(BaseModel):
    reply: Optional[str] = None
    visible: Optional[bool] = None


class CommentBulkPayload(BaseModel):
    ids: List[int] = Field(default_factory=list)
    action: str = Field(default="delete", max_length=16)


def _row_to_admin(row, valid: set[int], mask_enabled: bool = True) -> dict:
    masked = row["ip_mask"] or ""
    raw = row["ip_raw"] if "ip_raw" in row.keys() else ""
    return {
        "id": int(row["id"]),
        "name": row["name"] or "",
        "email": row["email"] or "",
        "content": row["content"] or "",
        "images": [mid for mid in _safe_images(row["images"]) if mid in valid],
        "reply": row["reply"] or "",
        "visible": bool(row["visible"]),
        "ip_mask": masked,
        "ip_display": masked if mask_enabled else (raw or masked),
        "ua": row["ua"] or "",
        "created_at": row["created_at"],
        "replied_at": row["replied_at"],
    }


@router.get("/api/admin/comments")
async def admin_list_comments(
    request: Request, page: int = 1, per_page: int = 20,
    q: str = "", status: str = "all",
):
    common.require_cap(request, "content")
    page = common.clamp_page(page)
    per_page = min(100, max(1, int(per_page or 20)))
    offset = (page - 1) * per_page
    needle = str(q or "").strip()[:80]
    where, params = [], []
    if needle:
        escaped = needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        where.append("(name LIKE ? ESCAPE '\\' OR email LIKE ? ESCAPE '\\' OR content LIKE ? ESCAPE '\\')")
        like = f"%{escaped}%"
        params.extend([like, like, like])
    if status == "visible":
        where.append("visible = 1")
    elif status == "hidden":
        where.append("visible = 0")
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    mask_enabled = (common.get_setting("ip_mask_enabled", "1") or "1").strip() != "0"
    with db.connect() as conn:
        total = int(conn.execute(f"SELECT COUNT(*) FROM comments{clause}", tuple(params)).fetchone()[0])
        rows = conn.execute(
            f"SELECT * FROM comments{clause} ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
            (*params, per_page, offset),
        ).fetchall()
        all_ids: list[int] = []
        for row in rows:
            all_ids.extend(_safe_images(row["images"]))
        valid = _valid_image_ids(conn, all_ids)
        items = [_row_to_admin(row, valid, mask_enabled) for row in rows]
    return {
        "items": items,
        "total": total,
        "page": page,
        "pages": (total + per_page - 1) // per_page,
        "per_page": per_page,
        "q": needle,
        "settings": _admin_settings(),
    }


@router.put("/api/admin/comments/{comment_id}")
async def update_comment(comment_id: int, payload: CommentUpdatePayload, request: Request):
    common.require_cap(request, "content")
    comment_id = common.safe_row_id(comment_id)
    if not comment_id:
        raise HTTPException(status_code=404, detail="留言不存在")
    updates, values = [], []
    if payload.reply is not None:
        reply = _clean_reply(payload.reply)
        updates.extend(["reply = ?", "replied_at = ?"])
        values.extend([reply, security.iso_now() if reply else None])
    if payload.visible is not None:
        updates.append("visible = ?")
        values.append(1 if payload.visible else 0)
    if not updates:
        raise HTTPException(status_code=400, detail="没有需要修改的内容")
    values.append(comment_id)
    with db.connect() as conn:
        cur = conn.execute(f"UPDATE comments SET {', '.join(updates)} WHERE id = ?", tuple(values))
        if not cur.rowcount:
            raise HTTPException(status_code=404, detail="留言不存在")
        conn.commit()
    return {"ok": True}


@router.delete("/api/admin/comments/{comment_id}")
async def delete_comment(comment_id: int, request: Request):
    common.require_cap(request, "content")
    comment_id = common.safe_row_id(comment_id)
    if not comment_id:
        raise HTTPException(status_code=404, detail="留言不存在")
    with db.connect() as conn:
        row = conn.execute("SELECT images FROM comments WHERE id = ?", (comment_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="留言不存在")
        images = _safe_images(row["images"])
        conn.execute("DELETE FROM comments WHERE id = ?", (comment_id,))
        conn.commit()
    await _delete_media_later(images)
    return {"ok": True}


@router.post("/api/admin/comments/bulk")
async def bulk_comments(payload: CommentBulkPayload, request: Request):
    common.require_cap(request, "content")
    ids: list[int] = []
    for value in (payload.ids or [])[:500]:
        mid = common.safe_row_id(value)
        if mid and mid not in ids:
            ids.append(mid)
    if not ids:
        raise HTTPException(status_code=400, detail="请先选择留言")
    action = (payload.action or "").strip().lower()
    if action not in ("delete", "show", "hide"):
        raise HTTPException(status_code=400, detail="不支持的批量操作")
    placeholders = ",".join("?" * len(ids))
    images: list[int] = []
    with db.connect() as conn:
        if action == "delete":
            rows = conn.execute(
                f"SELECT images FROM comments WHERE id IN ({placeholders})", tuple(ids)
            ).fetchall()
            for row in rows:
                images.extend(_safe_images(row["images"]))
            cur = conn.execute(f"DELETE FROM comments WHERE id IN ({placeholders})", tuple(ids))
        else:
            cur = conn.execute(
                f"UPDATE comments SET visible = ? WHERE id IN ({placeholders})",
                (1 if action == "show" else 0, *ids),
            )
        conn.commit()
    if action == "delete":
        await _delete_media_later(images)
    return {"ok": True, "affected": cur.rowcount, "action": action}
