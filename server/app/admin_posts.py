"""管理后台 API（二）：文章 CRUD（FTS 秒搜索）、媒体上传（Telegram 落盘）"""
from typing import List, Optional
import asyncio
import mimetypes
import os
import re
import secrets
import shutil
import tempfile
import time
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx
from fastapi import APIRouter, File, HTTPException, Request, UploadFile
from pydantic import BaseModel, Field

from . import ads, common, db, security, thumbs
from . import parts as parts_mod
from .config import LOCAL_MEDIA_DIR, PROXY_CACHE_DIR, safe_local_media_path
from .telegram import MAX_BOT_DOWNLOAD, TelegramClient, TelegramError, upload_to_storage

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


MAX_POST_CSS = 8000
MAX_POST_JS = 20000
# 自定义 JS 的「安全红线」：这些 API 一旦写在文章里，可能把访客的登录态/数据带出去
JS_FORBIDDEN = (
    "document.cookie", "localstorage", "sessionstorage", "indexeddb",
    "fetch(", "xmlhttprequest", "websocket", "sendbeacon",
    "eval(", "new function", "import(", "window.open", "document.write",
    "document.domain", "serviceworker",
)


MAX_TAGS = 8
MAX_TAG_LEN = 20


class PostPayload(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    content_md: str = Field(default="", max_length=2_000_000)
    excerpt: Optional[str] = Field(default=None, max_length=500)
    status: Optional[str] = None  # draft | published
    slug: Optional[str] = None
    cover_media_id: Optional[int] = None
    # 不传 = 不修改（兼容旧客户端）；传 [] = 清空
    tags: Optional[List[str]] = None
    post_css: str = Field(default="", max_length=MAX_POST_CSS)
    post_js: str = Field(default="", max_length=MAX_POST_JS)
    # 不传 = 保持原状；显式 true / false 才改置顶状态（旧客户端不受影响）。
    pinned: Optional[bool] = None


def _clean_post_css(css: str) -> str:
    css = (css or "").strip()
    if not css:
        return ""
    if "</" in css:
        raise HTTPException(status_code=400, detail="自定义 CSS 里不能出现「</」")
    # @import 不区分大小写；用 lower 防止 @IMPORT 绕过
    if "@import" in css.lower():
        raise HTTPException(status_code=400, detail="自定义 CSS 不支持 @import")
    depth, bad = common.css_brace_scan(css)
    if bad is not None:
        raise HTTPException(status_code=400, detail="自定义 CSS 的花括号不配平：多了一个 }")
    if depth != 0:
        raise HTTPException(status_code=400, detail=f"自定义 CSS 的花括号不配平：还差 {depth} 个 }}")
    return css


def _clean_post_js(js: str, user: dict) -> str:
    js = (js or "").strip()
    if not js:
        return ""
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="只有管理员可以给文章加自定义 JS（可以用自定义 CSS）")
    low = js.lower()
    for bad in JS_FORBIDDEN:
        if bad in low:
            raise HTTPException(status_code=400, detail=f"自定义 JS 里不允许出现 {bad}（防止把访客登录态或数据带出去）")
    if "</" in js:
        raise HTTPException(status_code=400, detail="自定义 JS 里不能出现「</」")
    return js


def _pin_stamp() -> str:
    """微秒级置顶时间：同一秒内连续置顶多篇时也能稳定排序。"""
    return security.utcnow().strftime("%Y-%m-%dT%H:%M:%S.%f")


def _clean_cover(media_id):
    """封面必须是媒体库里的图片；传 None 表示不设封面。"""
    if not media_id:
        return None
    with db.connect() as conn:
        row = conn.execute("SELECT id, mime FROM media WHERE id = ?", (media_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=400, detail="封面图片不存在（可能已被删除），请重新选择")
    if not ads.image_mime_ok(row["mime"]):
        raise HTTPException(status_code=400, detail="封面必须是可显示的图片（SVG 不能作为封面）")
    return media_id


def _clean_tags(raw) -> list:
    """标签：去重、去空白、限制数量与长度；大小写不同视为同一个。"""
    if raw is None:
        return []
    if isinstance(raw, str):
        raw = [raw]
    out, seen = [], set()
    for item in raw:
        tag = re.sub(r"\s+", " ", str(item or "")).strip().lstrip("#").strip()
        if not tag:
            continue
        if any(ch in tag for ch in "/?#\\") or any(ord(ch) < 32 for ch in tag):
            raise HTTPException(status_code=400, detail="标签里不能带 / ? # 或换行，换一个写法试试")
        if tag == "全部":
            raise HTTPException(status_code=400, detail="「全部」是标签栏的保留词，换一个名字")
        if len(tag) > MAX_TAG_LEN:
            raise HTTPException(status_code=400, detail=f"单个标签最多 {MAX_TAG_LEN} 个字")
        key = tag.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(tag)
    if len(out) > MAX_TAGS:
        raise HTTPException(status_code=400, detail=f"标签最多 {MAX_TAGS} 个，删掉几个再保存")
    return out


def _clean_title(title: str) -> str:
    value = (title or "").strip()
    if not value:
        raise HTTPException(status_code=400, detail="标题不能为空，写两个字也行")
    return value


def _normalize_excerpt(excerpt: Optional[str], content: str) -> str:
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
        "pinned": bool(r["pinned_at"]), "pinned_at": r["pinned_at"],
    }


async def _maybe_auto_backup(request: Request, title: str) -> Optional[str]:
    """尽量落 tgbot：发布时自动把文章 JSON 发到存储频道（失败不影响发布）。"""
    try:
        s = common.get_settings_dict(["auto_backup", "tg_bot_token", "tg_chat_id"])
        if s["auto_backup"] == "1" and s["tg_bot_token"] and s["tg_chat_id"]:
            # 正文总体积太大就跳过（JSON 备份要在内存里拼出来，小内存机器扛不住）
            with db.connect() as conn:
                # SQLite 的 length(TEXT) 数的是字符数；中文一个字 3 字节，按字符
                # 比较会把 24MB 正文误判成 8MB 以内，自动备份在小内存 VPS 上仍可能爆。
                content_bytes = conn.execute(
                    "SELECT COALESCE(SUM(length(CAST(content_md AS BLOB))), 0) FROM posts"
                ).fetchone()[0]
            if content_bytes > 8 * 1024 * 1024:
                return "文章正文已超过 8MB，这次自动备份跳过了；需要时请在「备份与数据」里手动导出"
            # 一小时最多自动备份一次。先条件 UPDATE 原子地「抢占」这次配额：
            # 并发发布两篇文章时，只有一个请求会真正序列化整库并发送，
            # 不会两个都读到旧时间、各自发一份大备份。
            now = int(time.time())
            stamp = security.iso_now()
            with db.connect() as conn:
                conn.execute(
                    "INSERT OR IGNORE INTO settings(key, value, updated_at) VALUES ('auto_backup_last_ts', '0', ?)",
                    (stamp,),
                )
                claimed = conn.execute(
                    "UPDATE settings SET value = ?, updated_at = ? WHERE key = 'auto_backup_last_ts' "
                    "AND (COALESCE(CAST(value AS INTEGER), 0) = 0 "
                    "OR ? - COALESCE(CAST(value AS INTEGER), 0) >= 3600)",
                    (now, stamp, now),
                ).rowcount
                conn.commit()
            if not claimed:
                return None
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


VIDEO_SHORT_HOSTS = {
    "b23.tv", "www.b23.tv",
    "bili2233.cn", "www.bili2233.cn",
    "bili22.cn", "www.bili22.cn",
    "bili23.cn", "www.bili23.cn",
}


class VideoResolvePayload(BaseModel):
    url: str = Field(min_length=1, max_length=2048)


def _safe_video_short_url(value: str) -> str:
    raw = (value or "").strip()
    if raw.startswith("//"):
        raw = "https:" + raw
    if not re.match(r"^[a-z][a-z0-9+.-]*://", raw, re.I):
        raw = "https://" + raw
    try:
        parts = urlsplit(raw)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="这个链接格式不对") from exc
    if parts.scheme.lower() not in ("http", "https"):
        raise HTTPException(status_code=400, detail="只支持 http / https 链接")
    if parts.username or parts.password:
        raise HTTPException(status_code=400, detail="链接里不能带账号信息")
    host = (parts.hostname or "").lower().rstrip(".")
    if host not in VIDEO_SHORT_HOSTS:
        raise HTTPException(status_code=400, detail="目前只会展开 b23.tv / bili2233.cn 这类 B 站短链")
    try:
        port = parts.port
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="这个短链端口不对") from exc
    if port not in (None, 80, 443):
        raise HTTPException(status_code=400, detail="这个短链端口不对")
    # 重新拼一个干净的 URL，避免把原始字符串里的奇怪字符带进请求。
    # 默认端口不写进 netloc，避免 https://b23.tv:80 这种自相矛盾的地址。
    scheme = "http" if port == 80 else "https"
    return urlunsplit((scheme, host, parts.path or "/", parts.query, ""))


@router.post("/video/resolve")
async def resolve_video_short(request: Request, payload: VideoResolvePayload):
    """只展开白名单里的 B 站短链；不抓正文、不跟随站外域名。"""
    common.require_admin(request)
    current = _safe_video_short_url(payload.url)
    headers = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Referer": "https://www.bilibili.com/",
    }
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(3.0), follow_redirects=False) as client:
            for _ in range(4):
                async with client.stream("GET", current, headers=headers) as resp:
                    location = resp.headers.get("location") or ""
                    status = resp.status_code
                if not (300 <= status < 400) or not location:
                    break
                current = urljoin(current, location)
                parts = urlsplit(current)
                host = (parts.hostname or "").lower().rstrip(".")
                if parts.scheme.lower() not in ("http", "https") or not host:
                    raise HTTPException(status_code=400, detail="短链跳转到了不支持的地址")
                if parts.username or parts.password:
                    raise HTTPException(status_code=400, detail="短链跳转到了带账号信息的地址")
                try:
                    redirect_port = parts.port
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail="短链跳转到了不支持的端口") from exc
                if redirect_port not in (None, 80, 443):
                    raise HTTPException(status_code=400, detail="短链跳转到了不支持的端口")
                if host in VIDEO_SHORT_HOSTS:
                    continue
                if not (host == "bilibili.com" or host.endswith(".bilibili.com")):
                    raise HTTPException(status_code=400, detail="短链跳转到了非 B 站域名，已停止")
            else:
                raise HTTPException(status_code=400, detail="短链跳转次数太多，先手动打开看看")
    except HTTPException:
        raise
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(status_code=502, detail=f"短链解析失败：{exc}") from exc
    return {"url": current}


@router.get("/posts")
async def list_posts(request: Request, q: str = "", status: str = "all", tag: str = "",
                     page: int = 1, per_page: int = 20):
    common.require_admin(request)
    page = max(1, page)
    per_page = min(100, max(1, per_page))
    offset = (page - 1) * per_page
    st = None if status == "all" else status
    tag = (tag or "").strip()[:40]
    with db.connect() as conn:
        rows, total = db.fts_search(conn, q, only_published=False, status=st,
                                    limit=per_page, offset=offset, tag=tag or None)
        tag_map = db.tags_for(conn, [r["id"] for r in rows])
    items = []
    for r in rows:
        item = _row_to_post(r)
        item["tags"] = tag_map.get(r["id"], [])
        items.append(item)
    # 与前台一致：置顶优先，其余按发布时间倒序；搜索时也保持这个顺序，
    # 方便管理员在结果里直接看到哪篇是置顶文章。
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
    data["post_css"] = row["post_css"] or ""
    data["post_js"] = row["post_js"] or ""
    with db.connect() as conn:
        data["tags"] = [t["tag"] for t in conn.execute(
            "SELECT tag FROM post_tags WHERE post_id = ? ORDER BY tag", (post_id,)
        ).fetchall()]
    return data


@router.post("/posts")
async def create_post(payload: PostPayload, request: Request):
    user = common.require_cap(request, "content")
    title = _clean_title(payload.title)
    tags = _clean_tags(payload.tags or [])
    status = payload.status if payload.status in ("draft", "published") else "draft"
    slug = (payload.slug or "").strip().lower()
    if slug and not _slug_re.match(slug):
        raise HTTPException(status_code=400, detail="链接只能包含小写字母、数字和连字符（2-80 位）")
    with db.connect() as conn:
        if slug:
            # 用户自己填的链接被占用时要明确报冲突；不能悄悄换成另一个地址，
            # 否则保存成功但分享出去的 URL 和输入的不一样。
            if conn.execute("SELECT 1 FROM posts WHERE slug = ?", (slug,)).fetchone():
                raise HTTPException(status_code=409, detail="该链接已被其他文章占用，换一个或留空自动生成")
        else:
            slug = _gen_slug(payload.title)
            while conn.execute("SELECT 1 FROM posts WHERE slug = ?", (slug,)).fetchone():
                slug = _gen_slug(payload.title)
        now = security.iso_now()
        published_at = now if status == "published" else None
        excerpt = _normalize_excerpt(payload.excerpt, payload.content_md)
        post_css = _clean_post_css(payload.post_css)
        post_js = _clean_post_js(payload.post_js, user)
        cover_id = _clean_cover(payload.cover_media_id)
        pinned_at = _pin_stamp() if payload.pinned and status == "published" else None
        cur = conn.execute(
            "INSERT INTO posts(title, slug, content_md, excerpt, status, cover_media_id, post_css, post_js, created_at, updated_at, published_at, pinned_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (title, slug, payload.content_md, excerpt, status, cover_id, post_css, post_js, now, now, published_at, pinned_at),
        )
        post_id = cur.lastrowid
        db.set_post_tags(conn, post_id, tags)
        db.fts_sync(conn, post_id, title, excerpt, payload.content_md)
        conn.commit()
    warning = await _maybe_auto_backup(request, payload.title) if status == "published" else None
    return {"ok": True, "id": post_id, "slug": slug, "warning": warning}


@router.put("/posts/{post_id}")
async def update_post(post_id: int, payload: PostPayload, request: Request):
    user = common.require_cap(request, "content")
    title = _clean_title(payload.title)
    tags = _clean_tags(payload.tags) if payload.tags is not None else None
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
        post_css = _clean_post_css(payload.post_css)
        existing_js = row["post_js"] or ""
        if user.get("role") == "admin":
            post_js = _clean_post_js(payload.post_js, user)
        else:
            # 编辑员可以正常改标题/正文，但不能改或清掉管理员给文章加的自定义 JS
            incoming_js = (payload.post_js or "").strip()
            if incoming_js and incoming_js != existing_js.strip():
                raise HTTPException(status_code=403, detail="只有管理员可以修改文章的自定义 JS")
            post_js = existing_js
        # 不传 cover_media_id = 保持原封面；显式传 null = 清空。update 接口
        # 以前对“只改标题”的调用也会把封面清掉。
        sent_fields = getattr(payload, "model_fields_set", None)
        if sent_fields is None:
            sent_fields = getattr(payload, "__fields_set__", set())
        cover_id = _clean_cover(payload.cover_media_id) if "cover_media_id" in sent_fields else row["cover_media_id"]
        # 转为草稿时顺手取消置顶：否则重新发布后它会突然又跑到首页最前面。
        if new_status != "published":
            pinned_at = None
        elif payload.pinned is None:
            pinned_at = row["pinned_at"]
        elif payload.pinned:
            pinned_at = row["pinned_at"] or _pin_stamp()
        else:
            pinned_at = None
        conn.execute(
            "UPDATE posts SET title=?, slug=?, content_md=?, excerpt=?, status=?, cover_media_id=?, "
            "post_css=?, post_js=?, updated_at=?, published_at=?, pinned_at=? WHERE id=?",
            (title, slug, payload.content_md, excerpt, new_status, cover_id,
             post_css, post_js, now, published_at, pinned_at, post_id),
        )
        if tags is not None:
            db.set_post_tags(conn, post_id, tags)
        db.fts_sync(conn, post_id, title, excerpt, payload.content_md)
        conn.commit()
    warning = await _maybe_auto_backup(request, title) if new_status == "published" else None
    return {"ok": True, "slug": slug, "warning": warning}


@router.post("/posts/{post_id}/toggle")
async def toggle_post(post_id: int, request: Request):
    common.require_cap(request, "content")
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
            # 取消发布时一并取消置顶，避免重新发布后意外回到首页最前面。
            conn.execute("UPDATE posts SET status='draft', pinned_at=NULL, updated_at=? WHERE id=?",
                         (now, post_id))
        conn.commit()
    warning = await _maybe_auto_backup(request, row["title"]) if new_status == "published" else None
    return {"ok": True, "status": new_status, "warning": warning}


@router.post("/posts/{post_id}/pin")
async def toggle_pin(post_id: int, request: Request):
    """置顶 / 取消置顶。只有已发布文章可以置顶到博客首页。"""
    common.require_cap(request, "content")
    with db.connect() as conn:
        row = conn.execute("SELECT status, pinned_at FROM posts WHERE id = ?", (post_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="文章不存在")
        pinned = not bool(row["pinned_at"])
        if pinned and row["status"] != "published":
            raise HTTPException(status_code=400, detail="只有已发布的文章可以置顶，先发布再试")
        # 微秒级时间戳：同一秒内连续置顶多篇时也能稳定按「最近置顶」排序。
        pinned_at = _pin_stamp() if pinned else None
        conn.execute("UPDATE posts SET pinned_at=? WHERE id=?", (pinned_at, post_id))
        conn.commit()
    return {"ok": True, "pinned": pinned}


@router.delete("/posts/{post_id}")
async def delete_post(post_id: int, request: Request):
    common.require_cap(request, "content")
    with db.connect() as conn:
        cur = conn.execute("DELETE FROM posts WHERE id = ?", (post_id,))
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="文章不存在")
        db.fts_remove(conn, post_id)
        conn.commit()
    return {"ok": True}


@router.get("/tags")
async def list_all_tags(request: Request, limit: int = 100):
    """后台标签建议：草稿也算，方便复用已有标签。"""
    common.require_admin(request)
    with db.connect() as conn:
        return {"items": db.tag_cloud(conn, only_published=False, limit=min(300, max(1, limit)))}


# ---------- 媒体 ----------
@router.get("/media")
async def list_media(request: Request, page: int = 1, per_page: int = 30,
                     q: str = "", images: int = 0):
    common.require_admin(request)
    page = max(1, page)
    per_page = min(100, max(1, per_page))
    offset = (page - 1) * per_page
    where = []
    params = []
    needle = str(q or "").strip()[:120]
    if needle:
        # 转义 LIKE 通配符，避免用户输入 % 时把整个媒体库都匹配出来
        escaped = needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        where.append("filename LIKE ? ESCAPE '\\'")
        params.append(f"%{escaped}%")
    if images:
        where.append("mime LIKE 'image/%'")
        # SVG 会被 /media/ 当成附件下载，<img> 显示不了，选择器里直接不展示
        where.append("mime NOT LIKE 'image/svg%'")
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    with db.connect() as conn:
        total = conn.execute(f"SELECT COUNT(*) AS c FROM media{clause}", tuple(params)).fetchone()["c"]
        rows = conn.execute(
            f"SELECT * FROM media{clause} ORDER BY id DESC LIMIT ? OFFSET ?",
            tuple(params + [per_page, offset]),
        ).fetchall()
    items = [{
        "id": r["id"], "filename": r["filename"], "mime": r["mime"], "size": r["size"],
        "storage": r["storage"], "created_at": r["created_at"], "url": f"/media/{r['id']}",
        "thumb_url": f"/media/{r['id']}?thumb=1",
    } for r in rows]
    return {
        "items": items,
        "total": total,
        "page": page,
        "pages": max(1, (total + per_page - 1) // per_page),
        "q": needle,
    }


@router.post("/media")
async def upload_media(request: Request, file: UploadFile = File(...)):
    common.require_cap(request, "content")
    # 先落临时文件，最大 2GB；之后按大小分流，避免整个文件读进内存。
    # 必须放在数据盘的 localmedia 下：默认的 /tmp 在小 VPS 上经常是 tmpfs，
    # 传一个 2GB 视频会直接吃掉内存，而不是写到磁盘。
    tmp_fd, tmp_path = tempfile.mkstemp(prefix=".upload-", dir=str(LOCAL_MEDIA_DIR))
    size = 0
    try:
        with os.fdopen(tmp_fd, "wb") as out:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > parts_mod.MAX_PARTS_TOTAL:
                    raise HTTPException(status_code=413,
                                        detail=f"文件超过 {parts_mod.MAX_PARTS_TOTAL // 1024 // 1024 // 1024}GB 上限")
                out.write(chunk)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    try:
        if size == 0:
            raise HTTPException(status_code=400, detail="这个文件是空的，换一个再试")
        filename = (file.filename or "file").replace("/", "_").replace("\\", "_")[:120] or "file"
        mime = (file.content_type or "").strip()
        # 有些浏览器 / 客户端上传音频时 content_type 是空的或 octet-stream，
        # 这样 <audio> 拿不到 audio/* 会拒绝播放；按扩展名补一次。
        if not mime or mime == "application/octet-stream":
            mime = mimetypes.guess_type(filename)[0] or mime or "application/octet-stream"
        s = common.get_settings_dict(["tg_bot_token", "tg_chat_id"])
        tg_ready = bool(s["tg_bot_token"] and s["tg_chat_id"])
        pref = (common.get_setting("media_storage", "auto").strip().lower() or "auto")
        if pref == "telegram" and not tg_ready:
            raise HTTPException(
                status_code=400,
                detail="媒体存储位置已选择“始终使用 Telegram”，但尚未绑定 Bot Token / 存储频道——请先在 设置 → Telegram 绑定；或改选“自动 / 始终用服务器磁盘”。",
            )
        warning = None
        storage = "local"
        tg_file_id = tg_unique = None
        tg_message_id = None
        sent_parts = None
        # pref=local → 全走落盘；pref=telegram → 必须走 TG（失败直接报错，不静默落盘）；
        # pref=auto   → TG 绑定时存 TG，未绑定则落盘（>20MB 必须绑定 TG）
        use_tg = pref in ("telegram", "auto") and tg_ready

        if use_tg and size <= MAX_BOT_DOWNLOAD:
            # ≤20MB：走 Bot API（访客中转可直接 getFile）
            content = Path(tmp_path).read_bytes()
            try:
                client = TelegramClient(s["tg_bot_token"])
                tg_file_id, tg_unique, storage, tg_message_id, tg_size = await upload_to_storage(
                    client, s["tg_chat_id"], filename, content, mime
                )
                # Telegram 可能压缩图片 / 视频，媒体库要记录实际大小
                size = tg_size
            except TelegramError as e:
                if pref == "telegram":
                    raise HTTPException(status_code=502, detail=f"上传到 Telegram 失败：{e}。文件未保存。") from e
                warning = f"Telegram 上传失败（{e}），已改存服务器磁盘"
        elif pref in ("telegram", "auto") and size > MAX_BOT_DOWNLOAD:
            # >20MB：切 16MB 分片落 TG（频道内每文件多条分片消息），访客按需拉取重组；绝不落盘
            if not tg_ready:
                raise HTTPException(
                    status_code=400,
                    detail="文件超过 20MB。大文件通过“切分分片存 Telegram”支持（单文件最大 2GB），"
                           "需要先在 设置 → Telegram 绑定 Bot Token 和存储会话（频道）；"
                           "或先把文件压缩到 20MB 以内；或者在 设置 → 媒体存储位置 中改选“始终用服务器磁盘”。",
                )
            try:
                client = TelegramClient(s["tg_bot_token"])
                sent_parts = await parts_mod.send_parts(client, s["tg_chat_id"], filename, tmp_path, size)
                storage = "telegram"
            except TelegramError as e:
                raise HTTPException(status_code=502,
                                    detail=f"分片上传 Telegram 失败：{e}。文件未保存，请重试。") from e

        local_file = None
        if storage == "local":
            ext = Path(filename).suffix[:10]
            name = f"{security.today_str()}_{secrets.token_hex(6)}{ext}"
            path = LOCAL_MEDIA_DIR / name
            # 先生成好临时文件再分块拷贝，不能 read_bytes()：媒体上限 2GB，
            # 一次性读进内存会直接把小内存 VPS 打爆。
            shutil.copyfile(tmp_path, path)
            local_file = path
            local_path = str(path)
        else:
            local_path = None

        if sent_parts:
            # 分片实际字节总和才是访客看到的媒体大小；用上传前的大小会让 Range /
            # Content-Length 与真实内容不一致（尤其源文件在读取期间被改动时）。
            size = sum(int(p["size"] or 0) for p in sent_parts)

        created_at = security.iso_now()
        try:
            with db.connect() as conn:
                cur = conn.execute(
                    "INSERT INTO media(filename, mime, size, storage, tg_file_id, tg_file_unique_id, tg_message_id, local_path, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (filename, mime, size, storage, tg_file_id, tg_unique, tg_message_id, local_path, created_at),
                )
                media_id = cur.lastrowid
                if sent_parts:
                    conn.executemany(
                        "INSERT INTO media_parts(media_id, seq, tg_file_id, tg_file_unique_id, size, message_id) VALUES (?, ?, ?, ?, ?, ?)",
                        [(media_id, p["seq"], p["file_id"], p["unique_id"], p["size"], p.get("message_id")) for p in sent_parts],
                    )
                conn.commit()
        except BaseException:
            # 落盘文件已经复制好、但写库失败：删掉它，别留下没有数据库记录的孤儿文件。
            if local_file is not None:
                try:
                    local_file.unlink(missing_ok=True)
                except OSError:
                    pass
            raise
        # 图片上传时就生成缩略图：后台媒体库 / 封面选择器只拿小图，几千张也不会
        # 一次下载几千张原图。Telegram 存储同样生效（源文件此时还在临时目录）。
        if (mime or "").lower().startswith("image/"):
            try:
                stamp = f"{size or 0}:{created_at}:{mime or ''}"
                await asyncio.to_thread(thumbs.save_for_media, Path(tmp_path), media_id, stamp)
            except Exception:
                pass
        # 以最终真正落库的位置为准：auto 模式下 Telegram 上传失败会回退磁盘，
        # 此时 use_tg 仍是 True，不能把它误报成 bot_api。
        via = "parts" if sent_parts else ("local" if storage == "local" else "bot_api")
        result = {"ok": True, "id": media_id, "url": f"/media/{media_id}", "storage": storage,
                  "warning": warning, "via": via}
        if sent_parts:
            result["parts"] = len(sent_parts)
        return result
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


@router.delete("/media/{media_id}")
async def delete_media(media_id: int, request: Request):
    common.require_cap(request, "content")
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM media WHERE id = ?", (media_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="媒体不存在")
        # 文章封面是对媒体 id 的普通引用（没有外键）。删掉媒体后如果还留着
        # cover_media_id，首页卡片和文章页会一直请求一个已经 404 的地址。
        # 同一个事务里先清空引用，再删除媒体，避免出现悬空封面。
        conn.execute("UPDATE posts SET cover_media_id = NULL WHERE cover_media_id = ?", (media_id,))
        conn.execute("DELETE FROM media_parts WHERE media_id = ?", (media_id,))
        conn.execute("DELETE FROM media WHERE id = ?", (media_id,))
        conn.commit()
    if row["storage"] == "local" and row["local_path"]:
        local = safe_local_media_path(row["local_path"])
        if local is not None:
            try:
                local.unlink(missing_ok=True)
            except OSError:
                pass
    # Telegram 媒体的代理缓存（{id}_{unique} / {id}_parts）也要删掉；
    # 否则删得越多、proxycache 里的孤儿文件越多，小磁盘迟早被占满。
    try:
        for cached in PROXY_CACHE_DIR.glob(f"{media_id}_*"):
            cached.unlink(missing_ok=True)
    except OSError:
        pass
    thumbs.drop_for_media(media_id)
    return {"ok": True}
