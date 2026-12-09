"""管理后台 API（二）：文章 CRUD（FTS 秒搜索）、媒体上传（Telegram 落盘）"""
import re
import secrets
from pathlib import Path

from fastapi import APIRouter, File, HTTPException, Request, UploadFile
from pydantic import BaseModel, Field

from . import common, db, security
from .config import LOCAL_MEDIA_DIR
from .telegram import MAX_BOT_DOWNLOAD, MAX_UPLOAD, TelegramClient, TelegramError, upload_to_storage

router = APIRouter()

_slug_re = re.compile(r"^[a-z0-9][a-z0-9-]{1,80}$")
_ascii_words = re.compile(r"[a-z0-9]+")


def _gen_slug(title: str) -> str:
    words = _ascii_words.findall((title or "").lower())
    base = "-".join(words)[:40].strip("-")
    suffix = secrets.token_hex(3)
    if base and _slug_re.match(base + "-" + suffix):
        return f"{base}-{suffix}"
    return f"p-{security.today_str().replace('-', '')}-{suffix}"


class PostPayload(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    content_md: str = Field(default="", max_length=2_000_000)
    excerpt: str | None = Field(default=None, max_length=500)
    status: str | None = None  # draft | published
    slug: str | None = None
    cover_media_id: int | None = None


def _normalize_excerpt(excerpt: str | None, content: str) -> str:
    if excerpt and excerpt.strip():
        return excerpt.strip()[:500]
    text = re.sub(r"```[\s\S]*?```", " ", content)
    text = re.sub(r"[#>*`\-\[\]!()]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:160]


def _row_to_post(r) -> dict:
    return {
        "id": r["id"], "title": r["title"], "slug": r["slug"],
        "excerpt": r["excerpt"], "status": r["status"],
        "view_count": r["view_count"], "cover_media_id": r["cover_media_id"],
        "created_at": r["created_at"], "updated_at": r["updated_at"], "published_at": r["published_at"],
    }


async def _maybe_auto_backup(request: Request, title: str) -> str | None:
    """尽量落 tgbot：发布时自动把文章 JSON 发到存储频道（失败不影响发布）。"""
    try:
        s = common.get_settings_dict(["auto_backup", "tg_bot_token", "tg_chat_id"])
        if s["auto_backup"] == "1" and s["tg_bot_token"] and s["tg_chat_id"]:
            from .admin_core import build_backup_payload
            payload = build_backup_payload()
            client = TelegramClient(s["tg_bot_token"])
            fname = f"auto-backup-{security.today_str()}.json"
            await client.send_document_bytes(s["tg_chat_id"], fname, payload, "application/json",
                                             caption=f"自动备份（发布/更新《{title[:40]}》）{security.iso_now()} UTC")
            return None
    except Exception as e:  # 备份失败不阻断主流程
        return f"自动备份到 Telegram 失败：{e}"
    return None


@router.get("/posts")
async def list_posts(request: Request, q: str = "", status: str = "all", page: int = 1, per_page: int = 20):
    common.require_admin(request)
    page = max(1, page)
    per_page = min(100, max(1, per_page))
    offset = (page - 1) * per_page
    st = None if status == "all" else status
    with db.connect() as conn:
        rows, total = db.fts_search(conn, q, only_published=False, status=st, limit=per_page, offset=offset)
    items = [_row_to_post(r) for r in rows]
    # 搜索相关性：按更新时间稳定返回即可
    return {"items": items, "total": total, "page": page, "pages": (total + per_page - 1) // per_page}


@router.get("/posts/{post_id}")
async def get_post(post_id: int, request: Request):
    common.require_admin(request)
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM posts WHERE id = ?", (post_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="文章不存在")
    data = _row_to_post(row)
    data["content_md"] = row["content_md"]
    return data


@router.post("/posts")
async def create_post(payload: PostPayload, request: Request):
    user = common.require_admin(request)
    status = payload.status if payload.status in ("draft", "published") else "draft"
    slug = (payload.slug or "").strip().lower()
    if slug and not _slug_re.match(slug):
        raise HTTPException(status_code=400, detail="链接只能包含小写字母、数字和连字符（2-80 位）")
    with db.connect() as conn:
        if not slug:
            slug = _gen_slug(payload.title)
        while conn.execute("SELECT 1 FROM posts WHERE slug = ?", (slug,)).fetchone():
            slug = _gen_slug(payload.title)
        now = security.iso_now()
        published_at = now if status == "published" else None
        excerpt = _normalize_excerpt(payload.excerpt, payload.content_md)
        cur = conn.execute(
            "INSERT INTO posts(title, slug, content_md, excerpt, status, cover_media_id, created_at, updated_at, published_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (payload.title.strip(), slug, payload.content_md, excerpt, status, payload.cover_media_id, now, now, published_at),
        )
        post_id = cur.lastrowid
        db.fts_sync(conn, post_id, payload.title.strip(), excerpt, payload.content_md)
        conn.commit()
    warning = await _maybe_auto_backup(request, payload.title) if status == "published" else None
    return {"ok": True, "id": post_id, "slug": slug, "warning": warning}


@router.put("/posts/{post_id}")
async def update_post(post_id: int, payload: PostPayload, request: Request):
    common.require_admin(request)
    status = payload.status if payload.status in ("draft", "published") else None
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM posts WHERE id = ?", (post_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="文章不存在")
        slug = (payload.slug or row["slug"]).strip().lower()
        if not _slug_re.match(slug):
            raise HTTPException(status_code=400, detail="链接只能包含小写字母、数字和连字符（2-80 位）")
        clash = conn.execute("SELECT id FROM posts WHERE slug = ? AND id != ?", (slug, post_id)).fetchone()
        if clash:
            raise HTTPException(status_code=409, detail="该链接已被其他文章占用")
        new_status = status or row["status"]
        now = security.iso_now()
        published_at = row["published_at"]
        if new_status == "published" and not published_at:
            published_at = now
        excerpt = _normalize_excerpt(payload.excerpt, payload.content_md)
        conn.execute(
            "UPDATE posts SET title=?, slug=?, content_md=?, excerpt=?, status=?, cover_media_id=?, updated_at=?, published_at=? "
            "WHERE id=?",
            (payload.title.strip(), slug, payload.content_md, excerpt, new_status, payload.cover_media_id, now, published_at, post_id),
        )
        db.fts_sync(conn, post_id, payload.title.strip(), excerpt, payload.content_md)
        conn.commit()
    title = payload.title.strip()
    warning = await _maybe_auto_backup(request, title) if new_status == "published" else None
    return {"ok": True, "slug": slug, "warning": warning}


@router.post("/posts/{post_id}/toggle")
async def toggle_post(post_id: int, request: Request):
    common.require_admin(request)
    with db.connect() as conn:
        row = conn.execute("SELECT status, title FROM posts WHERE id = ?", (post_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="文章不存在")
        new_status = "draft" if row["status"] == "published" else "published"
        now = security.iso_now()
        if new_status == "published":
            conn.execute("UPDATE posts SET status='published', published_at=COALESCE(published_at, ?), updated_at=? WHERE id=?",
                         (now, now, post_id))
        else:
            conn.execute("UPDATE posts SET status='draft', updated_at=? WHERE id=?", (now, post_id))
        conn.commit()
    warning = await _maybe_auto_backup(request, row["title"]) if new_status == "published" else None
    return {"ok": True, "status": new_status, "warning": warning}


@router.delete("/posts/{post_id}")
async def delete_post(post_id: int, request: Request):
    common.require_admin(request)
    with db.connect() as conn:
        cur = conn.execute("DELETE FROM posts WHERE id = ?", (post_id,))
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="文章不存在")
        db.fts_remove(conn, post_id)
        conn.commit()
    return {"ok": True}


# ---------- 媒体 ----------
@router.get("/media")
async def list_media(request: Request, page: int = 1, per_page: int = 30):
    common.require_admin(request)
    page = max(1, page)
    per_page = min(100, max(1, per_page))
    offset = (page - 1) * per_page
    with db.connect() as conn:
        total = conn.execute("SELECT COUNT(*) AS c FROM media").fetchone()["c"]
        rows = conn.execute("SELECT * FROM media ORDER BY id DESC LIMIT ? OFFSET ?", (per_page, offset)).fetchall()
    items = [{
        "id": r["id"], "filename": r["filename"], "mime": r["mime"], "size": r["size"],
        "storage": r["storage"], "created_at": r["created_at"], "url": f"/media/{r['id']}",
    } for r in rows]
    return {"items": items, "total": total, "page": page}


@router.post("/media")
async def upload_media(request: Request, file: UploadFile = File(...)):
    common.require_admin(request)
    content = await file.read(MAX_UPLOAD + 1)
    if len(content) > MAX_UPLOAD:
        raise HTTPException(status_code=413, detail=f"文件超过 {MAX_UPLOAD // 1024 // 1024}MB 上限")
    if not content:
        raise HTTPException(status_code=400, detail="空文件")
    filename = (file.filename or "file").replace("/", "_").replace("\\", "_")[:120] or "file"
    mime = file.content_type or "application/octet-stream"
    s = common.get_settings_dict(["tg_bot_token", "tg_chat_id"])
    warning = None
    storage = "local"
    tg_file_id = tg_unique = None

    # Telegram 文件下载上限 20MB —— 超过就落服务器磁盘
    if s["tg_bot_token"] and s["tg_chat_id"] and len(content) <= MAX_BOT_DOWNLOAD:
        try:
            client = TelegramClient(s["tg_bot_token"])
            tg_file_id, tg_unique, storage = await upload_to_storage(client, s["tg_chat_id"], filename, content, mime)
        except TelegramError as e:
            warning = f"Telegram 上传失败（{e}），已改存服务器磁盘"
    elif s["tg_bot_token"] and s["tg_chat_id"] and len(content) > MAX_BOT_DOWNLOAD:
        warning = "文件超过 Telegram Bot 20MB 下载上限，已存服务器磁盘"

    if storage == "local":
        ext = Path(filename).suffix[:10]
        name = f"{security.today_str()}_{secrets.token_hex(6)}{ext}"
        path = LOCAL_MEDIA_DIR / name
        path.write_bytes(content)
        local_path = str(path)
    else:
        local_path = None

    with db.connect() as conn:
        cur = conn.execute(
            "INSERT INTO media(filename, mime, size, storage, tg_file_id, tg_file_unique_id, local_path, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (filename, mime, len(content), storage, tg_file_id, tg_unique, local_path, security.iso_now()),
        )
        conn.commit()
        media_id = cur.lastrowid
    return {"ok": True, "id": media_id, "url": f"/media/{media_id}", "storage": storage, "warning": warning}


@router.delete("/media/{media_id}")
async def delete_media(media_id: int, request: Request):
    common.require_admin(request)
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM media WHERE id = ?", (media_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="媒体不存在")
        conn.execute("DELETE FROM media WHERE id = ?", (media_id,))
        conn.commit()
    if row["storage"] == "local" and row["local_path"]:
        try:
            Path(row["local_path"]).unlink(missing_ok=True)
        except OSError:
            pass
    return {"ok": True}
