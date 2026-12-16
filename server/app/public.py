"""博客公开 API：文章列表/全文搜索/阅读、访问统计、媒体经 VPS 代理（绝不外露 t.me 链接）"""
import asyncio
import hashlib
import json
import os
import re
import weakref
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, Response, StreamingResponse

from . import ads, common, community, cors, db, security, thumbs
from .shared_limits import SharedWindow
from .config import PROXY_CACHE_DIR, safe_local_media_path
from .image_types import DISPLAY_IMAGE_MIMES, display_image_url_ok, image_signature_matches, is_display_image_mime
from .limits import ExpiringSet
from .telegram import TelegramClient, TelegramError

router = APIRouter()

# 媒体下载单飞锁，防止同一文件被并发回源打爆 Telegram
# 同一张 TG 图只允许一个请求回源；弱引用让没人等待的锁自动消失，避免媒体越多内存越大。
_flight: "weakref.WeakValueDictionary[str, asyncio.Lock]" = weakref.WeakValueDictionary()
_flight_guard = asyncio.Lock()

# 阅读计数去重：同一 IP 对同一篇文章 6 小时内只 +1。
# 以前每次 GET 都 UPDATE posts，爬虫 / 反复刷新会把 SQLite 写放大；
# 这里用进程内有界 TTL 集合兜底（多 worker 时每个进程各算一次，仍比每请求写库好）。
_VIEWED = ExpiringSet(ttl=6 * 3600, max_keys=20000)
_visit_activity_hits = SharedWindow("visit-activity")


@router.post("/api/visit/activity", status_code=204)
async def record_visit_activity(request: Request):
    """记录浏览器前台停留时长；IP/UA/指纹只取自服务端请求头，不信任客户端声明。"""
    raw = await request.body()
    if len(raw) > 2048:
        raise HTTPException(status_code=413, detail="访问记录数据过大")
    try:
        payload = json.loads(raw or b"{}")
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="访问记录格式无效") from None
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="访问记录格式无效")

    raw_origin = request.headers.get("origin", "")
    origin = cors.safe_origin(raw_origin)
    if raw_origin and not origin:
        raise HTTPException(status_code=403, detail="访问来源无效")
    if origin:
        host = request.headers.get("host", "")
        peer = request.client.host if request.client else ""
        scheme = common.trusted_request_scheme(peer, request.headers, fallback=request.scope.get("scheme") or "http")
        targets = [f"{scheme}://{host}", *cors.site_origins()]
        same_site = any(cors.same_origin(origin, target) for target in targets)
        cors_cfg = cors.snapshot()
        explicitly_allowed = (cors_cfg.get("enabled") and cors_cfg.get("mode") == "whitelist"
                              and cors.origin_allowed(origin, cors_cfg))
        if not same_site and not explicitly_allowed:
            raise HTTPException(status_code=403, detail="跨站访问记录已拒绝")
    elif (request.headers.get("sec-fetch-site", "") or "").lower() == "cross-site":
        raise HTTPException(status_code=403, detail="跨站访问记录已拒绝")

    event_id = str(payload.get("event_id") or "")
    if not re.fullmatch(r"[0-9a-f]{32}", event_id):
        raise HTTPException(status_code=400, detail="访问记录标识无效")
    try:
        duration = int(payload.get("duration_seconds"))
    except (TypeError, ValueError, OverflowError):
        raise HTTPException(status_code=400, detail="停留时长无效") from None
    if isinstance(payload.get("duration_seconds"), bool) or not 1 <= duration <= 3600:
        raise HTTPException(status_code=400, detail="停留时长超出范围")

    path = str(payload.get("path") or "")
    if (len(path) > 200 or not re.fullmatch(r"/[A-Za-z0-9._~/%+\-]*", path)
            or any(part in (".", "..") for part in path.split("/"))
            or path.startswith(("/api", "/admin"))):
        raise HTTPException(status_code=400, detail="页面路径无效")

    ip = common.client_ip(request)
    if security.is_self_ip(ip):
        return Response(status_code=204)
    if _visit_activity_hits.hit(ip, window=60) > 120:
        raise HTTPException(status_code=429, detail="访问记录提交过于频繁")
    headers = {k.lower(): v for k, v in request.headers.items()}
    now = security.iso_now()
    with db.connect() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO visit_activity(event_id, ts, ip_raw, ip_mask, ip_tag, path, "
            "duration_seconds, ua, fingerprint) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (event_id, now, ip, security.mask_ip(ip), security.ip_tag(ip), path,
             duration, (headers.get("user-agent", "") or "")[:200], security.browser_fingerprint(headers)),
        )
        conn.commit()
    return Response(status_code=204)


def _media_cache_name(row) -> str:
    unique = str(row["tg_file_unique_id"] or "").strip()
    key = unique or hashlib.sha256(str(row["tg_file_id"] or "").encode()).hexdigest()[:24]
    # 备份文件是用户上传的，tg_file_unique_id 可能被改成 ../../etc/passwd 之类；
    # 代理缓存文件名只允许安全字符，避免借 path traversal 读到缓存目录外的文件。
    key = re.sub(r"[^A-Za-z0-9_.-]", "_", str(key))[:120].strip(".") or "cache"
    return f"{row['id']}_{key}"


def _enforce_cache_limit(cap_mb: int) -> None:
    """简单 LRU：超过容量时按 mtime 删除最旧文件，避免无界增长（内存/磁盘都不泄漏）。"""
    cap = max(0, cap_mb) * 1024 * 1024
    try:
        entries = []
        total = 0
        with os.scandir(PROXY_CACHE_DIR) as it:
            for e in it:
                if e.is_file():
                    st = e.stat()
                    total += st.st_size
                    entries.append((st.st_mtime, e.path, st.st_size))
        if total <= cap:
            return
        import time

        fresh_after = time.time() - 60
        entries.sort(key=lambda x: x[0])
        for mtime, path, size in entries:
            if total <= cap:
                break
            if mtime > fresh_after:
                continue  # 刚写入的文件不淘汰
            try:
                os.remove(path)
                total -= size
            except OSError:
                pass
    except OSError:
        pass


async def _flight_lock(name: str) -> asyncio.Lock:
    async with _flight_guard:
        lock = _flight.get(name)
        if lock is None:
            lock = asyncio.Lock()
            _flight[name] = lock
        return lock


def _safe_count(value, default: int = 0) -> int:
    """数据库里的统计值来自历史数据 / 备份，坏值不能让公开接口 500。"""
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return default


def _parse_range(request: Request, size: int):
    """解析 Range 头 → (start, end, error)。无 Range 时返回 (None, None, None)。

    Range 是外部输入，必须是「完整合法的单个范围」才处理；超过 18 位的数字
    不能直接 int()（几千位数字会让 int 抛 ValueError 变成 500）。按 RFC 9110
    的语义：起点越界 / 起点大于终点 → 416；终点或后缀长度大得离谱 → 截到文件头尾。
    """
    range_header = (request.headers.get("range", "") or "").strip()
    m = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header)
    if not m or not (m.group(1) or m.group(2)):
        return None, None, None
    start_s, end_s = m.group(1), m.group(2)
    # 去掉前导 0 再判长度：``bytes=0000000000000000001-`` 是合法的第 1 字节，
    # 不能因为字符串长就误判成超界；同时几千位数字仍不会进入 int()。
    start_s = start_s.lstrip("0") or ("0" if start_s else "")
    end_s = end_s.lstrip("0") or ("0" if end_s else "")
    try:
        if start_s:
            # 起点超出文件大小（包括几千位数字）直接 416，绝不进入 int() 的超大数计算
            if len(start_s) > 18:
                return None, None, "unsatisfiable"
            start = int(start_s)
            end = size - 1 if (not end_s or len(end_s) > 18) else int(end_s)
        else:  # suffix: bytes=-N；N 比文件还大表示整个文件，N=0 无法满足
            if len(end_s) > 18:
                start = 0
            else:
                length = int(end_s)
                if length <= 0:
                    return None, None, "unsatisfiable"
                start = max(0, size - length)
            end = size - 1
    except (TypeError, ValueError):
        return None, None, "unsatisfiable"
    end = min(end, size - 1)
    if start >= size or start > end:
        return None, None, "unsatisfiable"
    return start, end, None


# 只允许浏览器预览明确支持的栅格图片 / 音视频 MIME。媒体 MIME 来自上传方
# 或导入备份的元数据；denylist 容易漏掉 application/x-javascript 等别名，
# 所以任何未明确列出的类型都按附件下载，避免同源 /media 变成主动内容执行点。
INLINE_SAFE_MEDIA_MIMES = DISPLAY_IMAGE_MIMES | frozenset({
    "audio/aac", "audio/flac", "audio/mp4", "audio/mpeg", "audio/ogg",
    "audio/wav", "audio/webm", "audio/x-m4a", "audio/x-wav",
    "video/3gpp", "video/mp2t", "video/mp4", "video/mpeg",
    "video/ogg", "video/quicktime", "video/webm", "video/x-m4v",
})


def _safe_media_mime(raw: str) -> tuple[str, bool]:
    """返回 (安全预览 Content-Type, 是否强制下载)；未知类型默认不 inline。"""
    mime = (raw or "").split(";", 1)[0].strip().lower()
    # 备份导入的 mime 是外部数据，不能带控制字符 / 引号进响应头。
    mime = re.sub(r"[^a-z0-9!#$&^_.+/-]", "", mime)
    if mime not in INLINE_SAFE_MEDIA_MIMES:
        return "application/octet-stream", True
    return mime, False


def _range_response(path: Path, mime: str, request: Request, attachment: bool = False,
                    cache_control: str = "public, max-age=86400, immutable") -> Response:
    """支持 Range 的文件响应（视频 seek）。"""
    size = path.stat().st_size
    headers = {"Accept-Ranges": "bytes", "Cache-Control": cache_control,
               "X-Content-Type-Options": "nosniff"}
    if attachment:
        headers["Content-Disposition"] = f'attachment; filename="media-{path.stem}"'
    start, end, err = _parse_range(request, size)
    if err:
        return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
    if start is not None:
        # 不能把整个 Range 一次性读进内存：视频播放器常发 ``Range: bytes=0-``，
        # 对 1–2GB 的本地视频会把整部文件读爆 VPS 内存。分块流式返回即可。
        length = end - start + 1

        def _iter_range():
            with path.open("rb") as fh:
                fh.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = fh.read(min(1024 * 1024, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    yield chunk

        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
        headers["Content-Length"] = str(length)
        return StreamingResponse(_iter_range(), status_code=206, media_type=mime, headers=headers)
    return FileResponse(path, media_type=mime, headers=headers)


def _thumb_response(path: Path, cache_control: str = "private, max-age=604800, immutable") -> Response:
    return FileResponse(
        path,
        media_type="image/jpeg",
        headers={
            # Admin thumbnails are private; comment attachments use no-store because
            # moderation can revoke their visibility after a client first fetches them.
            "Cache-Control": cache_control,
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/media/{media_id}")
async def media_proxy(media_id: int, request: Request, thumb: int = 0):
    media_id = common.safe_row_id(media_id)
    if not media_id:
        raise HTTPException(status_code=404, detail="媒体不存在")
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM media WHERE id = ?", (media_id,)).fetchone()
        if row is not None and row["purpose"] == "comment":
            # Comment attachments are public only while referenced by a visible
            # comment. Otherwise hidden/deleted moderation images could still be
            # fetched directly by enumerating the public media IDs.
            linked = conn.execute(
                "SELECT 1 FROM comments c "
                "JOIN json_each(CASE WHEN json_valid(c.images) THEN "
                "CASE WHEN json_type(c.images) = 'array' THEN c.images ELSE '[]' END ELSE '[]' END) image_id "
                "WHERE c.visible = 1 AND ((image_id.type = 'integer' AND image_id.value = ?) "
                "OR (image_id.type = 'text' AND image_id.value = ?)) LIMIT 1",
                (media_id, str(media_id)),
            ).fetchone()
        else:
            linked = None
    comment_media = row is not None and row["purpose"] == "comment"
    if comment_media and linked is None:
        # 隐藏留言的图片不对公众开放；允许具备 content 权限的已登录管理员在审核时预览（仍带 private, no-store）。
        try:
            common.require_cap(request, "content")
        except HTTPException:
            raise HTTPException(status_code=404, detail="媒体不存在") from None
    if row is None:
        raise HTTPException(status_code=404, detail="媒体不存在")
    # Comment visibility is mutable, so neither browser nor shared caches may retain
    # an image after moderation hides its source comment.
    media_cache_control = "private, no-store" if comment_media else "public, max-age=86400, immutable"
    mime, attachment = _safe_media_mime(row["mime"] or "")
    local_media_path = None
    if row["storage"] == "local":
        local_media_path = safe_local_media_path(row["local_path"])
        if (local_media_path is not None and is_display_image_mime(mime)
                and not image_signature_matches(local_media_path, mime)):
            # Imported metadata can lie about an existing local file's MIME. Keep
            # mismatched bytes downloadable, but never serve them as an inline image.
            mime, attachment = "application/octet-stream", True

    if thumb and not attachment and mime.startswith("image/"):
        # 缩略图默认只给后台媒体库/选择器用；留言图片是公开列表的一部分，
        # 允许访客取缩略图，避免一页留言把几十张 8MB 原图全部拉下来。
        if row["purpose"] != "comment":
            common.require_admin(request)
        # 新上传的图片在上传时已按媒体 id 生成缩略图（Telegram 存储也能用）；
        # 老数据没有 id 缓存时，本地图片再按路径补生成一次。
        stamp = f"{row['size'] or 0}:{row['created_at'] or ''}:{row['mime'] or ''}"
        thumb_path = await asyncio.to_thread(thumbs.for_media, media_id, stamp)
        if thumb_path is None and row["storage"] == "local":
            local = safe_local_media_path(row["local_path"])
            if local is not None:
                thumb_path = await asyncio.to_thread(thumbs.for_local, local)
        if thumb_path is not None:
            return _thumb_response(
                thumb_path,
                "private, no-store" if comment_media else "private, max-age=604800, immutable",
            )

    if row["storage"] == "local":
        local = local_media_path
        if local is None:
            raise HTTPException(status_code=404, detail="文件已从服务器磁盘移除")
        return _range_response(local, mime, request, attachment, cache_control=media_cache_control)

    from . import parts as parts_mod
    part_rows = parts_mod.load_parts(media_id)
    if part_rows:
        size = _safe_count(row["size"])
        try:
            cache_cap_mb = max(0, int(common.get_setting("proxy_cache_mb", "64") or "64"))
        except (TypeError, ValueError):
            cache_cap_mb = 64
        cache_file = PROXY_CACHE_DIR / f"{row['id']}_parts"
        if cache_file.is_file():
            if is_display_image_mime(mime) and not image_signature_matches(cache_file, mime):
                mime, attachment = "application/octet-stream", True
            return _range_response(cache_file, mime, request, attachment, cache_control=media_cache_control)
        token = common.get_setting("tg_bot_token", "")
        if not token:
            raise HTTPException(status_code=503, detail="Telegram 未配置，且本地缓存缺失")
        client = TelegramClient(token)

        if size and size > cache_cap_mb * 1024 * 1024:
            # Large part files bypass local verification/cache; never trust a backup's
            # image MIME for that streaming path. Force download until bytes can be checked.
            if is_display_image_mime(mime):
                mime, attachment = "application/octet-stream", True
            # 超过代理缓存容量：按 Range 直接从 Telegram 逐片流式中转，全程不写磁盘、内存常量级
            start, end, err = _parse_range(request, size)
            if err:
                return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
            want_start = 0 if start is None else start
            want_end = size - 1 if start is None else end
            windows = parts_mod.part_windows(part_rows, want_start, want_end)
            want = want_end - want_start + 1

            async def body():
                sent = 0
                for part, s, e in windows:
                    try:
                        data = await parts_mod.download_part(client, part["tg_file_id"])
                    except TelegramError:
                        break  # 中途失败：提前结束（客户端会看到连接中断）
                    chunk = data[s:e]
                    remain = want - sent
                    if remain <= 0:
                        break
                    if len(chunk) > remain:
                        chunk = chunk[:remain]
                    sent += len(chunk)
                    yield chunk

            headers = {"Accept-Ranges": "bytes", "Cache-Control": media_cache_control,
                       "Content-Length": str(want), "X-Content-Type-Options": "nosniff"}
            if attachment:
                headers["Content-Disposition"] = f'attachment; filename="media-{row["id"]}"'
            status_code = 200
            if start is not None:
                status_code = 206
                headers["Content-Range"] = f"bytes {want_start}-{want_end}/{size}"
            return StreamingResponse(body(), status_code=status_code, media_type=mime, headers=headers)

        # 小于缓存容量（或大小未知）：逐片拼装进 LRU 缓存后再服务
        lock = await _flight_lock(str(media_id))
        async with lock:
            if not cache_file.is_file():
                tmp = cache_file.with_suffix(".tmp-parts")
                try:
                    with tmp.open("wb") as out:
                        for part in part_rows:
                            data = await parts_mod.download_part(client, part["tg_file_id"])
                            out.write(data)
                except (TelegramError, OSError) as e:
                    tmp.unlink(missing_ok=True)
                    raise HTTPException(status_code=502, detail=f"从 Telegram 拉取分片失败：{e}") from e
                os.replace(tmp, cache_file)
                _enforce_cache_limit(cache_cap_mb)
        if is_display_image_mime(mime) and not image_signature_matches(cache_file, mime):
            mime, attachment = "application/octet-stream", True
        return _range_response(cache_file, mime, request, attachment, cache_control=media_cache_control)

    cache_file = PROXY_CACHE_DIR / _media_cache_name(row)
    if not cache_file.is_file():
        lock = await _flight_lock(str(media_id))
        async with lock:
            if not cache_file.is_file():
                token = common.get_setting("tg_bot_token", "")
                if not token:
                    raise HTTPException(status_code=503, detail="Telegram 未配置，且本地缓存缺失")
                try:
                    client = TelegramClient(token)
                    meta = await client.get_file(row["tg_file_id"] or "")
                    file_path = meta.get("file_path")
                    if not file_path:
                        raise TelegramError("Telegram 未返回 file_path")
                    content = await client.download_file(file_path)
                except TelegramError as e:
                    raise HTTPException(status_code=502, detail=str(e)) from e
                tmp = cache_file.with_suffix(".tmp")
                tmp.write_bytes(content)
                os.replace(tmp, cache_file)
                try:
                    _enforce_cache_limit(int(common.get_setting("proxy_cache_mb", "64") or "64"))
                except ValueError:
                    _enforce_cache_limit(64)
    if is_display_image_mime(mime) and not image_signature_matches(cache_file, mime):
        mime, attachment = "application/octet-stream", True
    return _range_response(cache_file, mime, request, attachment, cache_control=media_cache_control)


DEFAULT_AUTHOR_NAME = "晚风写信"
DEFAULT_AUTHOR_BIO = "把日子写成一封长信，等风来替你翻页。"
DEFAULT_AUTHOR_AVATAR = "/static/shared/avatar-placeholder.jpg"

# 性别只用于博客上的可选展示；secret（保密）时不向前台返回任何标签。
GENDER_LABELS = {
    "secret": "保密",
    "female": "女",
    "male": "男",
    "nonbinary": "非二元",
    "other": "其他",
}


def normalize_gender(raw: str) -> str:
    value = (raw or "").strip().lower()
    return value if value in GENDER_LABELS else "secret"


GENDER_CUSTOM_MAX = 24


def normalize_gender_custom(raw: str) -> str:
    """「希望被称呼」的写法：可选，保留 emoji / 符号，只做空白折叠与长度限制。"""
    return " ".join((raw or "").split())[:GENDER_CUSTOM_MAX]


def _safe_avatar_url(url: str) -> bool:
    return url.startswith("/media/") or url.startswith("/static/") or url.startswith("http://") or url.startswith("https://")


def _media_mime_lookup(media_id: int, conn=None):
    if conn is None:
        with db.connect() as owned:
            row = owned.execute("SELECT mime FROM media WHERE id = ?", (media_id,)).fetchone()
    else:
        row = conn.execute("SELECT mime FROM media WHERE id = ?", (media_id,)).fetchone()
    return row["mime"] if row else None


# 内置装饰款已全部移除，只保留「无」；想要装饰用 custom（后台自己写 CSS）
BUILTIN_FRAMES = {"none"}


def _safe_frame_id(raw: str) -> str:
    fid = (raw or "none").strip().lower()
    if fid in BUILTIN_FRAMES or fid == "custom":
        return fid
    return "none"


def _safe_frame_css(raw: str) -> str:
    """公开输出前再兜底清洗一遍：只放行限定在头像框作用域里的纯 CSS。"""
    css = (raw or "").strip()
    if not css or len(css) > 4000:
        return ""
    if "</" in css.lower() or "@import" in css.lower():
        return ""
    return css if common.css_scope_ok(css) else ""


def normalize_social_links(raw: str) -> str:
    """把「名称|https://…」多行文本清洗成固定格式，非法行直接丢弃。"""
    lines = []
    for raw_line in str(raw or "").splitlines()[:30]:
        line = raw_line.strip()
        if not line:
            continue
        label, sep, url = line.partition("|")
        if not sep:
            parts = line.split(None, 1)
            if len(parts) != 2:
                continue
            label, url = parts
        label = label.strip()[:40]
        url = url.strip()[:500]
        if not label or not re.match(r"^https?://[^\s]+$", url, re.I):
            continue
        lines.append(f"{label}|{url}")
    return "\n".join(lines)


def _parse_social_links(raw: str) -> list:
    out = []
    for line in normalize_social_links(raw).splitlines():
        label, _, url = line.partition("|")
        out.append({"label": label, "url": url})
    return out


AUTHOR_SETTING_KEYS = [
    "author_name", "author_bio", "author_avatar", "author_gender", "author_gender_custom",
    "author_frame", "author_frame_css", "about_bio", "about_email", "about_website", "about_social",
]


def get_author_profile(cfg: Optional[dict] = None, conn=None) -> dict:
    """管理员资料：可复用预读设置/连接，批量首屏渲染时避免反复查库。"""
    cfg = cfg or common.get_settings_dict(AUTHOR_SETTING_KEYS, conn=conn)
    name = (cfg["author_name"] or "").strip()
    bio = (cfg["author_bio"] or "").strip()
    avatar = (cfg["author_avatar"] or "").strip()
    if avatar and not _safe_avatar_url(avatar):
        avatar = ""
    # 历史设置可能指向 SVG / TIFF 等 <img> 显示不出来的媒体，回退占位头像，
    # 避免首页和关于页出现裂图。
    if avatar and not display_image_url_ok(avatar, lambda media_id: _media_mime_lookup(media_id, conn)):
        avatar = ""
    gender = normalize_gender(cfg["author_gender"])
    gender_custom = normalize_gender_custom(cfg["author_gender_custom"])
    gender_label = GENDER_LABELS[gender]
    if gender == "nonbinary" and gender_custom:
        gender_label = gender_custom
    frame = _safe_frame_id(cfg["author_frame"])
    frame_css = _safe_frame_css(cfg["author_frame_css"])
    if frame == "custom" and not frame_css:
        frame = "none"
    website = (cfg["about_website"] or "").strip()
    if website and not website.lower().startswith(("http://", "https://")):
        website = ""
    email = (cfg["about_email"] or "").strip()
    if email and not re.fullmatch(r"[^@\s]{1,64}@[^@\s]{1,120}", email):
        email = ""
    about = {
        "bio": (cfg["about_bio"] or "").strip(),
        "email": email,
        "website": website,
        "social": _parse_social_links(cfg["about_social"] or ""),
    }
    return {
        "name": name or DEFAULT_AUTHOR_NAME,
        "bio": bio or DEFAULT_AUTHOR_BIO,
        "avatar": avatar or DEFAULT_AUTHOR_AVATAR,
        "gender": "" if gender == "secret" else gender,
        "gender_label": "" if gender == "secret" else gender_label,
        "frame": {"id": frame, "css": frame_css},
        "about": about,
    }


def get_announcement(s: Optional[dict] = None, conn=None) -> dict:
    """首页公告：可复用首屏预读设置；只有开关打开且内容非空时才公开。"""
    s = s or common.get_settings_dict(["announcement_enabled", "announcement_text"], conn=conn)
    text = (s["announcement_text"] or "").strip()
    enabled = s["announcement_enabled"] == "1" and bool(text)
    return {"enabled": enabled, "text": text if enabled else ""}


@router.get("/api/stats")
async def public_stats():
    # 单连接复用：统计 3 条查询 + 站点资料批量读设置，不再每个 getter 各开一条连接
    with db.connect() as conn:
        total = conn.execute("SELECT value FROM counters WHERE key = 'total_visits'").fetchone()
        today = conn.execute("SELECT visits FROM stats_daily WHERE day = ?", (security.today_str(),)).fetchone()
        posts = conn.execute("SELECT COUNT(*) AS c FROM posts WHERE status = 'published'").fetchone()
        settings = common.get_settings_dict(HOME_SETTING_KEYS, conn=conn)
        return {
            "total_visits": _safe_count(total["value"]) if total else 0,
            "today_visits": _safe_count(today["visits"]) if today else 0,
            "total_posts": posts["c"] if posts else 0,
            "site_title": get_site_title(settings),
            "author": get_author_profile(settings, conn),
            "announcement": get_announcement(settings, conn),
            "friends": community.get_public_friends(conn=conn),
            "albums": community.get_public_albums(conn=conn),
            "album": community.get_album_summary(preview=0, conn=conn),
        }


def get_site_title(settings: Optional[dict] = None, conn=None) -> str:
    if settings is not None:
        return settings.get("site_title") or "我的博客"
    return common.get_setting("site_title", "我的博客") or "我的博客"


ICP_LINK = "https://beian.miit.gov.cn/"

# 非经营性 ICP 备案号：省份简称 + ICP备 + 8/10 位数字 + 号（可选 -序号）。
# 2020 年及以前为 8 位，2021 年起为 10 位；把 6/7/9/11 位挡掉，避免页脚出现
# 看起来像备案号、实际查不到的字符串。
ICP_REGION_CHARS = "京津冀晋蒙辽吉黑沪苏浙皖闽赣鲁豫鄂湘粤桂琼渝川贵云藏陕甘青宁新"
ICP_NUMBER_RE = re.compile(
    rf"^[{ICP_REGION_CHARS}]ICP备(?:\d{{8}}|\d{{10}})号(?:-[1-9]\d{{0,5}})?$"
)
ICP_FORMAT_HINT = "省份简称 + ICP备 + 8 位或 10 位数字 + 号，可带 -序号（如 京ICP备2021000000号-1）"


def is_valid_icp_number(value) -> bool:
    return bool(ICP_NUMBER_RE.fullmatch(str(value or "").strip()))


def get_icp(s: Optional[dict] = None, conn=None) -> dict:
    """备案信息：可复用首屏预读设置，只在开启且填了号码时显示。"""
    s = s or common.get_settings_dict(["icp_enabled", "icp_number"], conn=conn)
    number = (s["icp_number"] or "").strip()
    # 历史数据里可能有旧格式；格式不合法的值不再展示，避免页脚出现错号
    if number and not is_valid_icp_number(number):
        number = ""
    enabled = s["icp_enabled"] == "1" and bool(number)
    return {"enabled": enabled, "number": number if enabled else "", "link": ICP_LINK}


ADS_SETTING_KEYS = [
    "ads_enabled", "ads_slot_top", "ads_slot_post", "ads_script", "adblock_block",
    "ads_home", "ads_post", "ads_rotate_seconds",
]


def get_ads(s: Optional[dict] = None, conn=None) -> dict:
    """博客广告配置：可复用批量预读设置和数据库连接。"""
    s = s or common.get_settings_dict(ADS_SETTING_KEYS, conn=conn)
    enabled = s["ads_enabled"] == "1"
    if not enabled:
        return {
            "enabled": False, "top": "", "post": "", "script": "", "block_adblock": False,
            "home_ads": [], "post_ads": [], "rotate": ads.DEFAULT_ROTATE,
        }

    def _image_ok(conn):
        def ok(media_id: int) -> bool:
            row = conn.execute("SELECT mime FROM media WHERE id = ?", (media_id,)).fetchone()
            return bool(row and ads.image_mime_ok(row["mime"]))
        return ok

    if conn is None:
        with db.connect() as owned:
            image_ok = _image_ok(owned)
            home_ads = ads.for_public(s["ads_home"], image_ok)
            post_ads = ads.for_public(s["ads_post"], image_ok)
    else:
        image_ok = _image_ok(conn)
        home_ads = ads.for_public(s["ads_home"], image_ok)
        post_ads = ads.for_public(s["ads_post"], image_ok)
    return {
        "enabled": True,
        "top": (s["ads_slot_top"] or "").strip(),
        "post": (s["ads_slot_post"] or "").strip(),
        "script": (s["ads_script"] or "").strip(),
        "block_adblock": s["adblock_block"] == "1",
        "home_ads": home_ads,
        "post_ads": post_ads,
        "rotate": ads.rotate_seconds(s["ads_rotate_seconds"] or ads.DEFAULT_ROTATE),
    }


HOME_SETTING_KEYS = list(dict.fromkeys([
    "site_title", "favicon_url", "announcement_enabled", "announcement_text", "icp_enabled", "icp_number",
    *AUTHOR_SETTING_KEYS, *ADS_SETTING_KEYS,
]))


def get_home_boot_data() -> dict:
    """一次连接、一次设置批量读取，准备首页首屏需要的公开资料。"""
    with db.connect() as conn:
        settings = common.get_settings_dict(HOME_SETTING_KEYS, conn=conn)
        return {
            "site_title": get_site_title(settings),
            "favicon_url": settings.get("favicon_url", ""),
            "author": get_author_profile(settings, conn),
            "announcement": get_announcement(settings, conn),
            "icp": get_icp(settings, conn),
            "ads": get_ads(settings, conn),
            "friends": community.get_public_friends(conn=conn),
            "albums": community.get_public_albums(conn=conn),
            "album": community.get_album_summary(preview=0, conn=conn),
        }


@router.get("/api/site/meta")
async def site_meta():
    """前台启动时抓一次：备案信息、广告配置、管理员资料（用于首屏之后的兜底刷新）。

    和 get_home_boot_data 一样：一次连接、一次批量读设置。原先每个 getter 各开
    一条连接（每条都要重放 7 条 PRAGMA），一次页面加载最多 8 次连接建立。
    """
    with db.connect() as conn:
        settings = common.get_settings_dict(HOME_SETTING_KEYS, conn=conn)
        return {
            "site_title": get_site_title(settings),
            "icp": get_icp(settings, conn),
            "ads": get_ads(settings, conn),
            "author": get_author_profile(settings, conn),
            "announcement": get_announcement(settings, conn),
            "friends": community.get_public_friends(conn=conn),
            "albums": community.get_public_albums(conn=conn),
            "album": community.get_album_summary(preview=0, conn=conn),
        }


@router.get("/api/posts")
async def list_posts(page: int = 1, per_page: int = 10, q: str = "", tag: str = ""):
    page = common.clamp_page(page)
    per_page = min(50, max(1, per_page))
    offset = (page - 1) * per_page
    tag = (tag or "").strip()[:40]
    with db.connect() as conn:
        rows, total = db.fts_search(conn, q, only_published=True, status=None,
                                    limit=per_page, offset=offset, tag=tag or None)
        tag_map = db.tags_for(conn, [r["id"] for r in rows])
    items = []
    for r in rows:
        # content_len 由 SQL 的 length() 直接给出，不再把整篇正文读进内存
        reading = max(1, round((r["content_len"] or 0) / 400))
        items.append({
            "id": r["id"],
            "title": r["title"],
            "slug": r["slug"],
            "excerpt": r["excerpt"],
            "published_at": r["published_at"] or r["created_at"],
            "view_count": _safe_count(r["view_count"]),
            "reading_time": reading,
            "cover_media_id": r["cover_media_id"],
            "pinned": bool(r["pinned_at"]),
            "tags": tag_map.get(r["id"], []),
        })
    return {
        "items": items,
        "total": total,
        "page": page,
        "pages": (total + per_page - 1) // per_page,
        "fts_mode": db.fts_mode(),
        "tag": tag,
    }


@router.get("/api/tags")
async def list_tags(limit: int = 60):
    """首页标签栏：只统计已发布文章，按文章数倒序。"""
    with db.connect() as conn:
        return {"items": db.tag_cloud(conn, only_published=True, limit=min(200, max(1, limit)))}


@router.get("/api/posts/{slug}")
async def read_post(slug: str, request: Request):
    with db.connect() as conn:
        row = conn.execute(
            "SELECT * FROM posts WHERE slug = ? AND status = 'published'", (slug,)
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="文章不存在或尚未发布")
        view_key = f"{row['id']}|{common.client_ip(request)}"
        counted = not _VIEWED.seen(view_key)
        if counted:
            _VIEWED.add(view_key)
            conn.execute("UPDATE posts SET view_count = view_count + 1 WHERE id = ?", (row["id"],))
            conn.commit()
        tags = [t["tag"] for t in conn.execute(
            "SELECT tag FROM post_tags WHERE post_id = ? ORDER BY tag", (row["id"],)
        ).fetchall()]
    reading = max(1, round(len(row["content_md"] or "") / 400))
    # 数据库里的 view_count 可能来自旧备份 / 手工改库；坏值只影响显示，不能让文章页 500。
    # 当前请求没有真正写库（同一 IP 6 小时内已读过）时不再额外 +1。
    views = _safe_count(row["view_count"]) + (1 if counted else 0)
    return {
        "id": row["id"],
        "title": row["title"],
        "slug": row["slug"],
        "content_md": row["content_md"],
        "excerpt": row["excerpt"],
        "published_at": row["published_at"] or row["created_at"],
        "updated_at": row["updated_at"],
        "view_count": views,
        "reading_time": reading,
        "cover_media_id": row["cover_media_id"],
        "pinned": bool(row["pinned_at"]),
        "post_css": row["post_css"] or "",
        "post_js": row["post_js"] or "",
        "tags": tags,
    }
