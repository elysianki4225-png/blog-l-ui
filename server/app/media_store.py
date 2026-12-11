"""媒体文件的落盘 / Telegram 存储与索引清理。

媒体库（kind=library）和相册（kind=album）共用同一套存储管线，
但在数据库与界面层完全分开：相册照片不会出现在媒体库列表里，
媒体库也不能把相册照片当作封面 / 广告图。
"""
from typing import Optional

import asyncio
import mimetypes
import os
import secrets
import shutil
import tempfile
from pathlib import Path

from fastapi import HTTPException, UploadFile

from . import common, db, security, thumbs
from . import parts as parts_mod
from .config import LOCAL_MEDIA_DIR, PROXY_CACHE_DIR, safe_local_media_path
from .telegram import MAX_BOT_DOWNLOAD, TelegramClient, TelegramError, upload_to_storage

MEDIA_KINDS = {"library", "album"}


def _kind(value: str) -> str:
    kind = str(value or "library").strip().lower()
    if kind not in MEDIA_KINDS:
        raise HTTPException(status_code=400, detail="未知的媒体类型")
    return kind


def _is_album_image(mime: str) -> bool:
    return bool(mime and mime.lower().startswith("image/") and "svg" not in mime.lower())


async def store_upload(file: UploadFile, kind: str = "library", image_only: bool = False) -> dict:
    """保存一个上传文件，返回和旧 /api/admin/media 相同的响应字段。

    kind=album 时只允许普通位图；SVG 会作为附件下载，放进相册只会得到裂图。
    """
    kind = _kind(kind)
    # 先落临时文件，最大 2GB；必须放在数据盘，避免 /tmp 是 tmpfs 时吃掉内存。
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
                    raise HTTPException(
                        status_code=413,
                        detail=f"文件超过 {parts_mod.MAX_PARTS_TOTAL // 1024 // 1024 // 1024}GB 上限",
                    )
                out.write(chunk)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    local_file = None
    try:
        if size == 0:
            raise HTTPException(status_code=400, detail="这个文件是空的，换一个再试")
        filename = (file.filename or "file").replace("/", "_").replace("\\", "_")[:120] or "file"
        mime = (file.content_type or "").strip()
        if not mime or mime == "application/octet-stream":
            mime = mimetypes.guess_type(filename)[0] or mime or "application/octet-stream"
        if image_only and not _is_album_image(mime):
            raise HTTPException(status_code=400, detail="相册只支持 PNG / JPG / WebP / GIF / AVIF 图片（SVG 不支持）")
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
        use_tg = pref in ("telegram", "auto") and tg_ready

        if use_tg and size <= MAX_BOT_DOWNLOAD:
            content = Path(tmp_path).read_bytes()
            try:
                client = TelegramClient(s["tg_bot_token"])
                tg_file_id, tg_unique, storage, tg_message_id, tg_size = await upload_to_storage(
                    client, s["tg_chat_id"], filename, content, mime
                )
                size = tg_size
            except TelegramError as e:
                if pref == "telegram":
                    raise HTTPException(status_code=502, detail=f"上传到 Telegram 失败：{e}。文件未保存。") from e
                warning = f"Telegram 上传失败（{e}），已改存服务器磁盘"
        elif pref in ("telegram", "auto") and size > MAX_BOT_DOWNLOAD:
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
                raise HTTPException(
                    status_code=502, detail=f"分片上传 Telegram 失败：{e}。文件未保存，请重试。"
                ) from e

        if storage == "local":
            ext = Path(filename).suffix[:10]
            name = f"{security.today_str()}_{secrets.token_hex(6)}{ext}"
            path = LOCAL_MEDIA_DIR / name
            shutil.copyfile(tmp_path, path)
            local_file = path
            local_path = str(path)
        else:
            local_path = None

        if sent_parts:
            size = sum(int(p["size"] or 0) for p in sent_parts)

        created_at = security.iso_now()
        try:
            with db.connect() as conn:
                cur = conn.execute(
                    "INSERT INTO media(kind, filename, mime, size, storage, tg_file_id, "
                    "tg_file_unique_id, tg_message_id, local_path, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (kind, filename, mime, size, storage, tg_file_id, tg_unique,
                     tg_message_id, local_path, created_at),
                )
                media_id = cur.lastrowid
                if sent_parts:
                    conn.executemany(
                        "INSERT INTO media_parts(media_id, seq, tg_file_id, tg_file_unique_id, size, message_id) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        [(media_id, p["seq"], p["file_id"], p["unique_id"], p["size"], p.get("message_id"))
                         for p in sent_parts],
                    )
                conn.commit()
        except BaseException:
            if local_file is not None:
                try:
                    local_file.unlink(missing_ok=True)
                except OSError:
                    pass
            raise
        if (mime or "").lower().startswith("image/"):
            try:
                stamp = f"{size or 0}:{created_at}:{mime or ''}"
                await asyncio.to_thread(thumbs.save_for_media, Path(tmp_path), media_id, stamp)
            except Exception:
                pass
        via = "parts" if sent_parts else ("local" if storage == "local" else "bot_api")
        result = {
            "ok": True, "id": media_id, "url": f"/media/{media_id}", "storage": storage,
            "warning": warning, "via": via, "mime": mime, "filename": filename, "size": size,
        }
        if sent_parts:
            result["parts"] = len(sent_parts)
        return result
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def _cleanup_media_files(data: dict) -> None:
    media_id = int(data["id"])
    if data.get("storage") == "local" and data.get("local_path"):
        local = safe_local_media_path(data["local_path"])
        if local is not None:
            try:
                local.unlink(missing_ok=True)
            except OSError:
                pass
    try:
        for cached in PROXY_CACHE_DIR.glob(f"{media_id}_*"):
            cached.unlink(missing_ok=True)
    except OSError:
        pass
    thumbs.drop_for_media(media_id)


def delete_media(media_id: int, kind: Optional[str] = None) -> Optional[dict]:
    """删除一条媒体索引、磁盘文件、代理缓存和缩略图；返回原记录。

    kind 用于把媒体库删除和相册清理隔离开：后台媒体库只能删 kind=library。
    """
    media_id = int(media_id)
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM media WHERE id = ?", (media_id,)).fetchone()
        if row is None:
            return None
        if kind is not None and str(row["kind"] or "library") != kind:
            return None
        # 文章封面只是普通引用；删媒体时先清空，避免首页一直请求 404 地址。
        conn.execute("UPDATE posts SET cover_media_id = NULL WHERE cover_media_id = ?", (media_id,))
        conn.execute("DELETE FROM media_parts WHERE media_id = ?", (media_id,))
        conn.execute("DELETE FROM media WHERE id = ?", (media_id,))
        conn.commit()
        data = dict(row)
    _cleanup_media_files(data)
    return data


def delete_media_many(media_ids, kind: Optional[str] = None) -> int:
    """批量删除媒体索引与文件，避免删大型相册时每张照片开关两次数据库连接。"""
    ids = []
    seen = set()
    for value in media_ids:
        try:
            mid = int(value)
        except (TypeError, ValueError):
            continue
        if mid > 0 and mid not in seen:
            seen.add(mid)
            ids.append(mid)
    if not ids:
        return 0
    rows = []
    # SQLite 的变量数量有上限；大相册分批处理，避免一次 2 万个占位符直接报错。
    for start in range(0, len(ids), 500):
        chunk = ids[start:start + 500]
        placeholders = ",".join("?" * len(chunk))
        with db.connect() as conn:
            sql = f"SELECT * FROM media WHERE id IN ({placeholders})"
            params = list(chunk)
            if kind is not None:
                sql += " AND kind = ?"
                params.append(kind)
            found_rows = [dict(r) for r in conn.execute(sql, tuple(params)).fetchall()]
            if not found_rows:
                continue
            found = [int(r["id"]) for r in found_rows]
            marks = ",".join("?" * len(found))
            conn.execute(
                f"UPDATE posts SET cover_media_id = NULL WHERE cover_media_id IN ({marks})", tuple(found)
            )
            conn.execute(f"DELETE FROM media_parts WHERE media_id IN ({marks})", tuple(found))
            conn.execute(f"DELETE FROM media WHERE id IN ({marks})", tuple(found))
            conn.commit()
            rows.extend(found_rows)
    for row in rows:
        _cleanup_media_files(row)
    return len(rows)
