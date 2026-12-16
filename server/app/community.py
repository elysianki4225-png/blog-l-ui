"""友链与相册：后台可配置，博客前台只读取启用/已加入相册的内容。

这里刻意不依赖 public.py：public.py 会反过来调用本模块取友链和相册摘要，
保持依赖单向，避免循环导入。
"""
import asyncio
import re
from typing import Optional

from fastapi import APIRouter, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, RedirectResponse
from pydantic import BaseModel, Field

from . import common, db, media_store, security, thumbs
from .config import safe_local_media_path
from .image_types import DISPLAY_IMAGE_MIMES_SQL, display_image_url_ok, is_display_image_mime

router = APIRouter()

FRIEND_LIMIT = 200
PUBLIC_FRIEND_LIMIT = 60
ALBUM_BATCH_LIMIT = 200
ALBUM_MAX = 20000
ALBUM_PAGE_SIZE = 24


# ---------- 友链 ----------
def _clean_text(value, limit: int) -> str:
    return str(value or "").strip()[:limit]


def _safe_friend_url(url: str) -> bool:
    return bool(re.match(r"^https?://[^\s]+$", url, re.I))


def _safe_avatar(url: str) -> bool:
    return bool(
        url.startswith("/media/")
        or url.startswith("/static/")
        or re.match(r"^https?://", url, re.I)
    )


def _media_mime_lookup(media_id: int):
    with db.connect() as conn:
        row = conn.execute("SELECT mime FROM media WHERE id = ?", (media_id,)).fetchone()
    return row["mime"] if row else None


def _prepare_friend(data: dict, check_media: bool = True) -> dict:
    name = _clean_text(data.get("name"), 60)
    url = _clean_text(data.get("url"), 500)
    if not name:
        raise ValueError("友链名称不能为空")
    if not url or not _safe_friend_url(url):
        raise ValueError("友链链接必须以 http:// 或 https:// 开头")
    description = _clean_text(data.get("description"), 200)
    avatar = _clean_text(data.get("avatar"), 500)
    if avatar and not _safe_avatar(avatar):
        raise ValueError("友链头像只支持 /media/…、/static/… 或 http(s) 链接")
    # 备份恢复时媒体行还没提交，另一个连接看不到；这时只校验路径形态，
    # 等恢复完成后再由前台 <img> 的 onerror 兜底。
    if check_media and avatar and not display_image_url_ok(avatar, _media_mime_lookup):
        raise ValueError("友链头像只支持浏览器能显示的位图（PNG / JPG / WebP / GIF / AVIF / BMP / ICO）")
    try:
        order = int(data.get("sort_order") or 0)
    except (TypeError, ValueError, OverflowError):
        order = 0
    order = max(-9999, min(9999, order))
    enabled = data.get("enabled", True)
    if isinstance(enabled, str):
        enabled = enabled.strip().lower() in ("1", "true", "yes", "on")
    return {
        "name": name,
        "url": url,
        "description": description,
        "avatar": avatar,
        "sort_order": order,
        "enabled": 1 if enabled else 0,
    }


def _friend_dict(row) -> dict:
    return {
        "id": int(row["id"]),
        "name": row["name"],
        "url": row["url"],
        "description": row["description"] or "",
        "avatar": row["avatar"] or "",
        "sort_order": int(row["sort_order"] or 0),
        "enabled": bool(row["enabled"]),
    }


def _public_friends(conn, limit: int = PUBLIC_FRIEND_LIMIT) -> list:
    rows = conn.execute(
        "SELECT id, name, url, description, avatar, sort_order, enabled "
        "FROM friend_links WHERE enabled = 1 ORDER BY sort_order ASC, id ASC LIMIT ?",
        (max(1, min(FRIEND_LIMIT, int(limit))),),
    ).fetchall()
    return [_friend_dict(r) for r in rows]


def get_public_friends(limit: int = PUBLIC_FRIEND_LIMIT, conn=None) -> list:
    if conn is not None:
        return _public_friends(conn, limit)
    with db.connect() as owned:
        return _public_friends(owned, limit)


def export_friends(conn=None) -> list:
    own = conn is None
    if own:
        conn = db.connect()
    try:
        rows = conn.execute(
            "SELECT id, name, url, description, avatar, sort_order, enabled, created_at "
            "FROM friend_links ORDER BY sort_order ASC, id ASC"
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        if own:
            conn.close()


def restore_friends(conn, rows) -> int:
    count = 0
    for raw in rows if rows is not None else []:
        if not isinstance(raw, dict):
            continue
        try:
            item = _prepare_friend(raw, check_media=False)
        except (ValueError, TypeError):
            continue
        try:
            conn.execute(
                "INSERT INTO friend_links(name, url, description, avatar, sort_order, enabled, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (item["name"], item["url"], item["description"], item["avatar"], item["sort_order"],
                 item["enabled"], str(raw.get("created_at") or security.iso_now())[:40]),
            )
            count += 1
        except Exception:
            continue
    return count


class FriendPayload(BaseModel):
    name: str = ""
    url: str = ""
    description: str = ""
    avatar: str = ""
    sort_order: int = 0
    enabled: bool = True


@router.post("/api/admin/friends/avatar")
async def upload_friend_avatar(request: Request, file: UploadFile = File(...)):
    common.require_cap(request, "settings")
    mime = (file.content_type or "").split(";", 1)[0].strip().lower()
    # 部分移动端上传会把合法图片标成空类型或 octet-stream；让 store_upload
    # 按文件扩展名回退判断。明确报成文本/视频等其它 MIME 时仍直接拒绝。
    if mime not in ("", "application/octet-stream") and not is_display_image_mime(mime):
        raise HTTPException(status_code=400, detail="请上传 PNG / JPG / WebP / GIF / AVIF / BMP / ICO 图片")
    return await media_store.store_upload(
        file, kind="library", image_only=True, max_bytes=8 * 1024 * 1024
    )


@router.get("/api/friends")
async def public_friends():
    return {"items": get_public_friends()}


@router.get("/api/admin/friends")
async def admin_friends(request: Request):
    common.require_cap(request, "settings")
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT id, name, url, description, avatar, sort_order, enabled "
            "FROM friend_links ORDER BY sort_order ASC, id ASC LIMIT ?",
            (FRIEND_LIMIT,),
        ).fetchall()
    return {"items": [_friend_dict(r) for r in rows], "limit": FRIEND_LIMIT}


@router.post("/api/admin/friends")
async def add_friend(payload: FriendPayload, request: Request):
    common.require_cap(request, "settings")
    try:
        item = _prepare_friend(payload.model_dump())
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    with db.connect() as conn:
        total = conn.execute("SELECT COUNT(*) FROM friend_links").fetchone()[0]
        if total >= FRIEND_LIMIT:
            raise HTTPException(status_code=400, detail=f"友链最多 {FRIEND_LIMIT} 条，请先删除不用的")
        cur = conn.execute(
            "INSERT INTO friend_links(name, url, description, avatar, sort_order, enabled, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (item["name"], item["url"], item["description"], item["avatar"], item["sort_order"],
             item["enabled"], security.iso_now()),
        )
        conn.commit()
        row = conn.execute(
            "SELECT id, name, url, description, avatar, sort_order, enabled FROM friend_links WHERE id = ?",
            (cur.lastrowid,),
        ).fetchone()
    return {"ok": True, "item": _friend_dict(row)}


@router.put("/api/admin/friends/{friend_id}")
async def update_friend(friend_id: int, payload: FriendPayload, request: Request):
    common.require_cap(request, "settings")
    try:
        item = _prepare_friend(payload.model_dump())
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    with db.connect() as conn:
        cur = conn.execute(
            "UPDATE friend_links SET name = ?, url = ?, description = ?, avatar = ?, "
            "sort_order = ?, enabled = ? WHERE id = ?",
            (item["name"], item["url"], item["description"], item["avatar"], item["sort_order"],
             item["enabled"], friend_id),
        )
        if not cur.rowcount:
            raise HTTPException(status_code=404, detail="这条友链不存在")
        conn.commit()
    return {"ok": True}


@router.delete("/api/admin/friends/{friend_id}")
async def delete_friend(friend_id: int, request: Request):
    common.require_cap(request, "settings")
    with db.connect() as conn:
        cur = conn.execute("DELETE FROM friend_links WHERE id = ?", (friend_id,))
        if not cur.rowcount:
            raise HTTPException(status_code=404, detail="这条友链不存在")
        conn.commit()
    return {"ok": True}


# ---------- 相册 ----------
def _album_item(row, admin: bool = False) -> dict:
    item = {
        "id": int(row["id"]),
        "album_id": int(row["album_id"]),
        "media_id": int(row["media_id"]),
        "caption": row["caption"] or "",
        "sort_order": int(row["sort_order"] or 0),
        "filename": row["filename"] or "",
        "size": int(row["size"] or 0),
        "thumb_url": f"/api/album/{int(row['id'])}/thumb",
        "url": f"/media/{int(row['media_id'])}",
    }
    if admin:
        item["storage"] = row["storage"] or "local"
        item["created_at"] = row["created_at"] or ""
        item["album_name"] = row["album_name"] if "album_name" in row.keys() else ""
        # 后台可能开着博客入口验证；缩略图走 /api/admin 前缀，避免图片被 Turnstile 挡住。
        item["thumb_url"] = f"/api/admin/album/{int(row['id'])}/thumb"
    return item


def _album_query(admin: bool, page: int, per_page: int, album_id: Optional[int] = None):
    page = common.clamp_page(page)
    per_page = max(1, min(100 if admin else 60, int(per_page or (48 if admin else ALBUM_PAGE_SIZE))))
    offset = (page - 1) * per_page
    where = ""
    params = []
    if album_id is not None:
        # 超大主键直接绑给 SQLite 会 OverflowError；按「没有这个相册」处理，
        # 公开接口返回空列表而不是 500。
        album_id = common.safe_row_id(album_id)
        where = " WHERE a.album_id = ?"
        params.append(album_id)
    with db.connect() as conn:
        total = conn.execute(
            "SELECT COUNT(*) FROM album_photos a JOIN media m ON m.id = a.media_id" + where,
            tuple(params),
        ).fetchone()[0]
        rows = conn.execute(
            "SELECT a.id, a.album_id, a.media_id, a.caption, a.sort_order, a.created_at, "
            "al.name AS album_name, m.filename, m.size, m.storage "
            "FROM album_photos a JOIN media m ON m.id = a.media_id "
            "JOIN albums al ON al.id = a.album_id" + where +
            " ORDER BY a.sort_order ASC, a.id DESC LIMIT ? OFFSET ?",
            (*params, per_page, offset),
        ).fetchall()
    pages = max(1, (int(total) + per_page - 1) // per_page)
    return {
        "items": [_album_item(r, admin=admin) for r in rows],
        "total": int(total),
        "page": page,
        "pages": pages,
        "per_page": per_page,
        "album_id": album_id,
    }


def get_album_summary(preview: int = 6, conn=None) -> dict:
    preview = max(0, min(12, int(preview or 0)))
    def _read(owned):
        total = owned.execute(
            "SELECT COUNT(*) FROM album_photos a JOIN media m ON m.id = a.media_id"
        ).fetchone()[0]
        # 前台侧栏已不再展示最近照片；preview=0 时只回计数，省掉一次照片查询。
        rows = []
        if preview:
            rows = owned.execute(
                "SELECT a.id, a.album_id, a.media_id, a.caption, a.sort_order, a.created_at, "
                "m.filename, m.size, m.storage "
                "FROM album_photos a JOIN media m ON m.id = a.media_id "
                "ORDER BY a.id DESC LIMIT ?",
                (preview,),
            ).fetchall()
        return {"count": int(total), "preview": [_album_item(r) for r in rows]}
    if conn is not None:
        return _read(conn)
    with db.connect() as owned:
        return _read(owned)


def _album_dict(row) -> dict:
    return {
        "id": int(row["id"]),
        "name": row["name"],
        "description": row["description"] or "",
        "sort_order": int(row["sort_order"] or 0),
        "count": int(row["count"] or 0),
        "cover": (
            f"/api/album/{int(row['cover_photo_id'])}/thumb"
            if row["cover_photo_id"] else ""
        ),
    }


def get_public_albums(conn=None) -> list:
    def _read(owned):
        rows = owned.execute(
            "SELECT al.id, al.name, al.description, al.sort_order, COUNT(a.id) AS count, "
            "(SELECT p.id FROM album_photos p WHERE p.album_id = al.id "
            " ORDER BY p.sort_order ASC, p.id DESC LIMIT 1) AS cover_photo_id "
            "FROM albums al LEFT JOIN album_photos a ON a.album_id = al.id "
            "GROUP BY al.id ORDER BY al.sort_order ASC, al.id ASC"
        ).fetchall()
        return [_album_dict(r) for r in rows]
    if conn is not None:
        return _read(conn)
    with db.connect() as owned:
        return _read(owned)


def export_albums(conn=None) -> list:
    own = conn is None
    if own:
        conn = db.connect()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT id, name, description, sort_order, created_at FROM albums "
            "ORDER BY sort_order ASC, id ASC"
        ).fetchall()]
    finally:
        if own:
            conn.close()


def restore_albums(conn, rows) -> int:
    count = 0
    for raw in rows if rows is not None else []:
        if not isinstance(raw, dict):
            continue
        name = str(raw.get("name") or "").strip()[:80]
        if not name:
            continue
        raw_album_id = raw.get("id")
        album_id = common.safe_row_id(raw_album_id) if raw_album_id is not None else 0
        if not album_id:
            album_id = None
        try:
            sort_order = max(-999999, min(999999, int(raw.get("sort_order") or 0)))
        except (TypeError, ValueError, OverflowError):
            sort_order = 0
        try:
            cur = conn.execute(
                "INSERT INTO albums(id, name, description, sort_order, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (album_id, name, str(raw.get("description") or "")[:300], sort_order,
                 str(raw.get("created_at") or security.iso_now())[:40]),
            )
            if album_id is None:
                album_id = cur.lastrowid
            count += 1
        except Exception:
            continue
    return count


class AlbumPayload(BaseModel):
    name: str = ""
    description: str = ""
    sort_order: int = 0


@router.get("/api/albums")
async def public_albums():
    return {"items": get_public_albums()}


@router.get("/api/admin/albums")
async def admin_albums(request: Request):
    common.require_cap(request, "content")
    return {"items": get_public_albums()}


@router.post("/api/admin/albums")
async def create_album(payload: AlbumPayload, request: Request):
    common.require_cap(request, "content")
    name = str(payload.name or "").strip()[:80]
    if not name:
        raise HTTPException(status_code=400, detail="相册名称不能为空")
    try:
        order = max(-9999, min(9999, int(payload.sort_order or 0)))
    except (TypeError, ValueError):
        order = 0
    description = str(payload.description or "").strip()[:300]
    with db.connect() as conn:
        total = conn.execute("SELECT COUNT(*) FROM albums").fetchone()[0]
        if total >= 200:
            raise HTTPException(status_code=400, detail="相册最多 200 个")
        cur = conn.execute(
            "INSERT INTO albums(name, description, sort_order, created_at) VALUES (?, ?, ?, ?)",
            (name, description, order, security.iso_now()),
        )
        conn.commit()
        album_id = cur.lastrowid
    return {"ok": True, "album": {"id": album_id, "name": name, "description": description,
                                  "sort_order": order, "count": 0, "cover": ""}}


@router.put("/api/admin/albums/{album_id}")
async def update_album(album_id: int, payload: AlbumPayload, request: Request):
    common.require_cap(request, "content")
    name = str(payload.name or "").strip()[:80]
    if not name:
        raise HTTPException(status_code=400, detail="相册名称不能为空")
    try:
        order = max(-9999, min(9999, int(payload.sort_order or 0)))
    except (TypeError, ValueError):
        order = 0
    with db.connect() as conn:
        cur = conn.execute(
            "UPDATE albums SET name = ?, description = ?, sort_order = ? WHERE id = ?",
            (name, str(payload.description or "").strip()[:300], order, album_id),
        )
        if not cur.rowcount:
            raise HTTPException(status_code=404, detail="这个相册不存在")
        conn.commit()
    return {"ok": True}


@router.delete("/api/admin/albums/{album_id}")
async def delete_album(album_id: int, request: Request):
    common.require_cap(request, "content")
    with db.connect() as conn:
        if not conn.execute("SELECT 1 FROM albums WHERE id = ?", (album_id,)).fetchone():
            raise HTTPException(status_code=404, detail="这个相册不存在")
        total = conn.execute("SELECT COUNT(*) FROM albums").fetchone()[0]
        if total <= 1:
            raise HTTPException(status_code=400, detail="至少保留一个相册")
        # 只删分组与关联；照片继续留在媒体库，不删文件。
        conn.execute("DELETE FROM albums WHERE id = ?", (album_id,))
        conn.commit()
    return {"ok": True}


def export_album(conn=None) -> list:
    own = conn is None
    if own:
        conn = db.connect()
    try:
        rows = conn.execute(
            "SELECT id, album_id, media_id, caption, sort_order, created_at FROM album_photos "
            "ORDER BY album_id ASC, sort_order ASC, id ASC"
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        if own:
            conn.close()


def restore_album(conn, rows) -> int:
    count = 0
    for raw in rows if rows is not None else []:
        if not isinstance(raw, dict):
            continue
        media_id = common.safe_row_id(raw.get("media_id"))
        if not media_id:
            continue
        album_id = common.safe_row_id(raw.get("album_id")) or 1
        try:
            sort_order = max(-999999, min(999999, int(raw.get("sort_order") or 0)))
        except (TypeError, ValueError, OverflowError):
            sort_order = 0
        if not conn.execute("SELECT 1 FROM albums WHERE id = ?", (album_id,)).fetchone():
            row = conn.execute("SELECT id FROM albums ORDER BY sort_order ASC, id ASC LIMIT 1").fetchone()
            if not row:
                continue
            album_id = int(row["id"])
        # 和相册上传/公开接口使用同一份可展示图片白名单；只按
        # image/% 放行会把 SVG、TIFF 等无法安全展示的格式塞进相册。
        if not conn.execute(
            "SELECT 1 FROM media WHERE id = ? AND LOWER(mime) IN " + DISPLAY_IMAGE_MIMES_SQL,
            (media_id,),
        ).fetchone():
            continue
        try:
            cur = conn.execute(
                "INSERT OR IGNORE INTO album_photos(album_id, media_id, caption, sort_order, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (album_id, media_id, str(raw.get("caption") or "")[:200], sort_order,
                 str(raw.get("created_at") or security.iso_now())[:40]),
            )
            count += max(0, int(cur.rowcount))
        except Exception:
            continue
    return count


@router.post("/api/admin/album/upload")
async def upload_album_photo(request: Request, file: UploadFile = File(...)):
    """相册上传入口：只接受图片，落库为 kind=album；照片同时会出现在媒体库里。"""
    common.require_cap(request, "content")
    return await media_store.store_upload(file, kind="album", image_only=True)


class AlbumAddPayload(BaseModel):
    media_ids: list[int] = Field(default_factory=list)
    caption: str = ""
    album_id: Optional[int] = None


class AlbumUpdatePayload(BaseModel):
    caption: Optional[str] = None
    sort_order: Optional[int] = None


@router.get("/api/album")
async def public_album(page: int = Query(default=1), per_page: int = Query(default=ALBUM_PAGE_SIZE),
                       album_id: Optional[int] = Query(default=None)):
    return _album_query(False, page, per_page, album_id)


@router.get("/api/admin/album")
async def admin_album(request: Request, page: int = Query(default=1), per_page: int = Query(default=48),
                      album_id: Optional[int] = Query(default=None)):
    common.require_cap(request, "content")
    return _album_query(True, page, per_page, album_id)


def _ensure_local_thumbs(ids: list[int]) -> None:
    """把刚加入相册的本地图片补一份缩略图；TG 图片由上传时生成的缓存提供。"""
    if not ids:
        return
    with db.connect() as conn:
        placeholders = ",".join("?" * len(ids))
        rows = conn.execute(
            f"SELECT id, filename, mime, size, storage, local_path, created_at FROM media "
            f"WHERE id IN ({placeholders}) AND storage = 'local'",
            tuple(ids),
        ).fetchall()
    for row in rows:
        stamp = f"{row['size']}:{row['created_at']}:{row['mime']}"
        if thumbs.for_media(row["id"], stamp):
            continue
        path = safe_local_media_path(row["local_path"])
        if path is not None:
            thumbs.save_for_media(path, row["id"], stamp)


@router.post("/api/admin/album")
async def add_album_photos(payload: AlbumAddPayload, request: Request):
    common.require_cap(request, "content")
    raw_ids = []
    for value in payload.media_ids[:ALBUM_BATCH_LIMIT]:
        mid = common.safe_row_id(value)
        if mid and mid not in raw_ids:
            raw_ids.append(mid)
    if not raw_ids:
        raise HTTPException(status_code=400, detail="请先选择图片")
    caption = str(payload.caption or "").strip()[:200]
    with db.connect() as conn:
        album_id = payload.album_id
        if album_id is None:
            row = conn.execute("SELECT id FROM albums ORDER BY sort_order ASC, id ASC LIMIT 1").fetchone()
            album_id = int(row["id"]) if row else 1
        else:
            album_id = common.safe_row_id(album_id)
        if not conn.execute("SELECT 1 FROM albums WHERE id = ?", (album_id,)).fetchone():
            raise HTTPException(status_code=404, detail="相册不存在")
        placeholders = ",".join("?" * len(raw_ids))
        good = {
            int(r["id"]) for r in conn.execute(
                f"SELECT id, mime FROM media WHERE id IN ({placeholders})",
                tuple(raw_ids),
            ).fetchall()
            if is_display_image_mime(r["mime"])
        }
        if not good:
            raise HTTPException(status_code=400, detail="请选择浏览器能显示的图片（PNG / JPG / WebP / GIF / AVIF / BMP / ICO）")
        good_ids = tuple(good)
        good_placeholders = ",".join("?" * len(good_ids))
        existing = {
            int(r["media_id"]) for r in conn.execute(
                f"SELECT media_id FROM album_photos WHERE album_id = ? AND media_id IN ({good_placeholders})",
                (album_id, *good_ids),
            ).fetchall()
        }
        next_order = conn.execute(
            "SELECT COALESCE(MAX(sort_order), 0) FROM album_photos WHERE album_id = ?", (album_id,)
        ).fetchone()[0] + 1
        added = 0
        for mid in raw_ids:
            if mid not in good or mid in existing:
                continue
            conn.execute(
                "INSERT OR IGNORE INTO album_photos(album_id, media_id, caption, sort_order, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (album_id, mid, caption, next_order + added, security.iso_now()),
            )
            added += 1
        if added:
            # 达到上限后用 LIMIT/OFFSET 探测第 ALBUM_MAX+1 行即可，
            # 不再对大表做全量 COUNT(*)；插入在同一事务里，超限会整体回滚。
            over = conn.execute(
                "SELECT 1 FROM album_photos LIMIT 1 OFFSET ?", (ALBUM_MAX,)
            ).fetchone()
            if over is not None:
                raise HTTPException(status_code=400, detail=f"相册最多 {ALBUM_MAX} 张照片")
        conn.commit()
    if added:
        # 缩略图不是必须成功：失败时公开缩略图接口会回退原图，不影响照片可用。
        try:
            await asyncio.to_thread(_ensure_local_thumbs, [mid for mid in raw_ids if mid in good])
        except Exception:
            pass
    return {"ok": True, "added": added, "skipped": len(raw_ids) - added}


@router.put("/api/admin/album/{photo_id}")
async def update_album_photo(photo_id: int, payload: AlbumUpdatePayload, request: Request):
    common.require_cap(request, "content")
    updates = {}
    if payload.caption is not None:
        updates["caption"] = str(payload.caption).strip()[:200]
    if payload.sort_order is not None:
        updates["sort_order"] = max(-999999, min(999999, int(payload.sort_order)))
    if not updates:
        return {"ok": True}
    sql = ", ".join(f"{key} = ?" for key in updates)
    with db.connect() as conn:
        cur = conn.execute(
            f"UPDATE album_photos SET {sql} WHERE id = ?", (*updates.values(), photo_id)
        )
        if not cur.rowcount:
            raise HTTPException(status_code=404, detail="这张照片不在相册里")
        conn.commit()
    return {"ok": True}


@router.delete("/api/admin/album/{photo_id}")
async def delete_album_photo(photo_id: int, request: Request):
    common.require_cap(request, "content")
    with db.connect() as conn:
        cur = conn.execute("DELETE FROM album_photos WHERE id = ?", (photo_id,))
        if not cur.rowcount:
            raise HTTPException(status_code=404, detail="这张照片不在相册里")
        conn.commit()
    # 只从相册移除；照片本身仍留在媒体库。
    return {"ok": True}


async def _album_thumb_response(photo_id: int, request: Request):
    with db.connect() as conn:
        row = conn.execute(
            "SELECT a.id, m.id AS media_id, m.mime, m.size, m.storage, m.local_path, m.created_at "
            "FROM album_photos a JOIN media m ON m.id = a.media_id WHERE a.id = ?",
            (photo_id,),
        ).fetchone()
    if not row or not is_display_image_mime(row["mime"]):
        raise HTTPException(status_code=404, detail="照片不存在")
    stamp = f"{row['size']}:{row['created_at']}:{row['mime']}"
    path = thumbs.for_media(row["media_id"], stamp)
    if path is None and row["storage"] == "local":
        local = safe_local_media_path(row["local_path"])
        if local is not None:
            path = await asyncio.to_thread(thumbs.for_local, local)
    if path is not None:
        return FileResponse(
            path,
            media_type="image/jpeg",
            headers={"Cache-Control": "public, max-age=604800, immutable"},
        )
    # 老图片可能没有缩略图缓存；退回相对路径原图，避免反代/CF Flexible 下
    # request.base_url 为 http:// 导致 HTTPS 页面触发混合内容拦截。
    return RedirectResponse(url=f"/media/{int(row['media_id'])}", status_code=307)


@router.get("/api/album/{photo_id}/thumb")
async def album_thumb(photo_id: int, request: Request):
    return await _album_thumb_response(photo_id, request)


@router.get("/api/admin/album/{photo_id}/thumb")
async def admin_album_thumb(photo_id: int, request: Request):
    common.require_cap(request, "content")
    return await _album_thumb_response(photo_id, request)
