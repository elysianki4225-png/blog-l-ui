"""管理后台 API（二）：文章 CRUD（FTS 秒搜索）、媒体上传（Telegram 落盘）"""
from typing import List, Optional
import asyncio
import logging
import re
import secrets
import sqlite3
import time
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx
from fastapi import APIRouter, File, HTTPException, Request, UploadFile
from pydantic import BaseModel, Field

from . import ads, common, db, media_store, security
from .image_types import DISPLAY_IMAGE_MIMES_SQL
from .telegram import TelegramClient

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
    if "</" in css.lower():
        raise HTTPException(status_code=400, detail="自定义 CSS 里不能出现 HTML 结束标签")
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
    if "</" in js.lower():
        raise HTTPException(status_code=400, detail="自定义 JS 里不能出现 HTML 结束标签")
    return js


def _pin_stamp() -> str:
    """微秒级置顶时间：同一秒内连续置顶多篇时也能稳定排序。"""
    return security.utcnow().strftime("%Y-%m-%dT%H:%M:%S.%f")


def _clean_cover(media_id):
    """封面必须是媒体库里的图片；传 None 表示不设封面。"""
    if not media_id:
        return None
    # Pydantic 的 int 没有上限；直接绑给 SQLite 会 OverflowError 变成 500。
    media_id = common.safe_row_id(media_id)
    if not media_id:
        raise HTTPException(status_code=400, detail="封面图片不存在（可能已被删除），请重新选择")
    with db.connect() as conn:
        row = conn.execute(
            "SELECT id, mime FROM media WHERE id = ?", (media_id,)
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=400, detail="封面图片不存在（可能已被删除），请重新选择")
    if not ads.image_mime_ok(row["mime"]):
        raise HTTPException(status_code=400, detail="封面必须是浏览器能显示的图片（PNG / JPG / WebP / GIF / AVIF / BMP / ICO）")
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
            # 大站整库序列化放线程池，别在事件循环上卡发布请求
            payload = await asyncio.to_thread(build_backup_payload)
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
    except (httpx.HTTPError, ValueError):
        # 只回稳定错误，不把 httpx 的内部网络文本/目标站片段带进 API 响应。
        logging.getLogger("myblog").warning("B 站短链解析失败", exc_info=True)
        raise HTTPException(status_code=502, detail="短链解析失败，请稍后重试或手动打开链接")
    return {"url": current}


@router.get("/posts")
async def list_posts(request: Request, q: str = "", status: str = "all", tag: str = "",
                     page: int = 1, per_page: int = 20):
    user = common.require_admin(request)
    page = common.clamp_page(page)
    per_page = min(100, max(1, per_page))
    offset = (page - 1) * per_page
    # viewer 是只读账号，只能看已发布内容；不能通过 status=draft 列出草稿。
    if user.get("role") == "viewer":
        status = "published"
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
    user = common.require_admin(request)
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM posts WHERE id = ?", (post_id,)).fetchone()
        if row is None or (user.get("role") == "viewer" and row["status"] != "published"):
            raise HTTPException(status_code=404, detail="文章不存在")
        tags = [t["tag"] for t in conn.execute(
            "SELECT tag FROM post_tags WHERE post_id = ? ORDER BY tag", (post_id,)
        ).fetchall()]
    data = _row_to_post(row)
    data["content_md"] = row["content_md"]
    data["post_css"] = row["post_css"] or ""
    data["post_js"] = row["post_js"] or ""
    data["tags"] = tags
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
        try:
            cur = conn.execute(
                "INSERT INTO posts(title, slug, content_md, excerpt, status, cover_media_id, post_css, post_js, created_at, updated_at, published_at, pinned_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (title, slug, payload.content_md, excerpt, status, cover_id, post_css, post_js, now, now, published_at, pinned_at),
            )
        except sqlite3.IntegrityError as exc:
            raise HTTPException(status_code=409, detail="该链接已被其他文章占用，换一个或留空自动生成") from exc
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
        # 这个接口一直是“只传要改的字段”的语义（封面、标签、置顶都按是否出现判断）；
        # 正文 / 摘要 / 自定义 CSS 也要保持一致。否则只改标题的 PATCH/PUT 会把正文
        # 和文章自定义样式清空，属于静默数据丢失。
        sent_fields = getattr(payload, "model_fields_set", None)
        if sent_fields is None:
            sent_fields = getattr(payload, "__fields_set__", set())
        content_md = payload.content_md if "content_md" in sent_fields else (row["content_md"] or "")
        if "content_md" in sent_fields or "excerpt" in sent_fields:
            excerpt = _normalize_excerpt(payload.excerpt, content_md)
        else:
            excerpt = row["excerpt"] or ""
        post_css = _clean_post_css(payload.post_css) if "post_css" in sent_fields else (row["post_css"] or "")
        existing_js = row["post_js"] or ""
        if "post_js" not in sent_fields:
            # 没有传 post_js = 保持原值；显式传空字符串才表示清空。
            post_js = existing_js
        elif user.get("role") == "admin":
            post_js = _clean_post_js(payload.post_js, user)
        else:
            # 编辑员可以正常改标题/正文，但不能改或清掉管理员给文章加的自定义 JS
            incoming_js = (payload.post_js or "").strip()
            if incoming_js and incoming_js != existing_js.strip():
                raise HTTPException(status_code=403, detail="只有管理员可以修改文章的自定义 JS")
            post_js = existing_js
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
        try:
            conn.execute(
                "UPDATE posts SET title=?, slug=?, content_md=?, excerpt=?, status=?, cover_media_id=?, "
                "post_css=?, post_js=?, updated_at=?, published_at=?, pinned_at=? WHERE id=?",
                (title, slug, content_md, excerpt, new_status, cover_id,
                 post_css, post_js, now, published_at, pinned_at, post_id),
            )
        except sqlite3.IntegrityError as exc:
            raise HTTPException(status_code=409, detail="该链接已被其他文章占用") from exc
        if tags is not None:
            db.set_post_tags(conn, post_id, tags)
        db.fts_sync(conn, post_id, title, excerpt, content_md)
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
    """后台标签建议：只读账号仅看已发布文章标签，其余角色含草稿以方便复用。"""
    user = common.require_admin(request)
    only_pub = user.get("role") == "viewer"
    with db.connect() as conn:
        return {"items": db.tag_cloud(conn, only_published=only_pub, limit=min(300, max(1, limit)))}


# ---------- 媒体 ----------
@router.get("/media")
async def list_media(request: Request, page: int = 1, per_page: int = 30,
                     q: str = "", images: int = 0):
    common.require_admin(request)
    page = common.clamp_page(page)
    per_page = min(100, max(1, per_page))
    offset = (page - 1) * per_page
    # 相册上传的照片也保存在媒体库里；媒体库上传的照片只是不会自动加入相册。
    # 留言图片也走同一张 media 表，但用 purpose=comment 标记并在媒体库里隐藏。
    where = ["purpose = 'library'"]
    params = []
    needle = str(q or "").strip()[:120]
    if needle:
        # 转义 LIKE 通配符，避免用户输入 % 时把整个媒体库都匹配出来
        escaped = needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        where.append("filename LIKE ? ESCAPE '\\'")
        params.append(f"%{escaped}%")
    if images:
        # 只列出浏览器能显示的位图：SVG 会被 /media/ 当成附件下载，TIFF / HEIC
        # 等 <img> 也显示不了，选择器里直接不展示。
        where.append(f"LOWER(mime) IN {DISPLAY_IMAGE_MIMES_SQL}")
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    with db.connect() as conn:
        total = conn.execute(f"SELECT COUNT(*) AS c FROM media{clause}", tuple(params)).fetchone()["c"]
        rows = conn.execute(
            f"SELECT * FROM media{clause} ORDER BY id DESC LIMIT ? OFFSET ?",
            (*params, per_page, offset),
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
    return await media_store.store_upload(file, kind="library")


@router.delete("/media/{media_id}")
async def delete_media(media_id: int, request: Request):
    common.require_cap(request, "content")
    row = await media_store.delete_media(media_id)
    if row is None:
        raise HTTPException(status_code=404, detail="媒体不存在")
    return {"ok": True}
