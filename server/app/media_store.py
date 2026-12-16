"""媒体文件的落盘 / Telegram 存储与索引清理。

媒体库和相册共用同一套存储管线：相册上传的照片会进入媒体库，
媒体库上传的照片不会自动加入相册，只有被显式选中后才出现在相册里。
"""
from typing import Optional

import asyncio
import json
import logging
import mimetypes
import os
import re
import secrets
import tempfile
from pathlib import Path

from fastapi import HTTPException, UploadFile

from . import common, db, security, thumbs
from . import parts as parts_mod
from .config import LOCAL_MEDIA_DIR, PROXY_CACHE_DIR, safe_local_media_path
from .image_types import image_signature_matches, is_display_image_mime
from .telegram import MAX_BOT_DOWNLOAD, TelegramClient, TelegramError, upload_to_storage

MEDIA_KINDS = {"library", "album"}
# purpose 不参与 CHECK 约束：留言图片仍存 media 表，复用 Telegram / 本地文件 / 备份管线，
# 但后台媒体库默认过滤掉，避免几百条留言把媒体库刷爆。
MEDIA_PURPOSES = {"library", "comment"}


def _kind(value: str) -> str:
    kind = str(value or "library").strip().lower()
    if kind not in MEDIA_KINDS:
        raise HTTPException(status_code=400, detail="未知的媒体类型")
    return kind


def _purpose(value: str) -> str:
    purpose = str(value or "library").strip().lower()
    if purpose not in MEDIA_PURPOSES:
        raise HTTPException(status_code=400, detail="未知的媒体用途")
    return purpose


def _is_album_image(mime: str) -> bool:
    return is_display_image_mime(mime)


async def store_upload(file: UploadFile, kind: str = "library", image_only: bool = False,
                       max_bytes: Optional[int] = None, purpose: str = "library") -> dict:
    """保存一个上传文件，返回和旧 /api/admin/media 相同的响应字段。

    kind=album 时只允许普通位图；SVG 会作为附件下载，放进相册只会得到裂图。
    purpose=comment 用于访客留言图片：媒体库列表会隐藏，但继续复用备份 / 迁移管线。
    """
    kind = _kind(kind)
    purpose = _purpose(purpose)
    limit = parts_mod.MAX_PARTS_TOTAL if max_bytes is None else max(1, int(max_bytes))
    # 先落临时文件，最大 2GB；必须放在数据盘，避免 /tmp 是 tmpfs 时吃掉内存。
    tmp_fd, tmp_path = tempfile.mkstemp(prefix=".upload-", dir=str(LOCAL_MEDIA_DIR))
    size = 0
    local_file = None
    indexed = False
    try:
        with os.fdopen(tmp_fd, "wb") as out:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > limit:
                    if max_bytes is None:
                        detail = f"文件超过 {parts_mod.MAX_PARTS_TOTAL // 1024 // 1024 // 1024}GB 上限"
                    else:
                        detail = f"文件超过 {max(1, limit // 1024 // 1024)}MB 上限"
                    raise HTTPException(status_code=413, detail=detail)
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
        filename = (file.filename or "file").replace("\x00", "").replace("/", "_").replace("\\", "_")[:120] or "file"
        mime = (file.content_type or "").strip()
        if not mime or mime == "application/octet-stream":
            mime = mimetypes.guess_type(filename)[0] or mime or "application/octet-stream"
        # 统一成小写、去掉 charset 等参数：SQLite 的 IN 白名单和 <img> 都按
        # 规范 MIME 判断，IMAGE/PNG 这种写法会导致图片被当成普通文件。
        mime = (mime.split(";", 1)[0].strip().lower() or "application/octet-stream")
        if image_only and not _is_album_image(mime):
            raise HTTPException(
                status_code=400,
                detail="只支持浏览器能直接显示的图片：PNG / JPG / WebP / GIF / AVIF / BMP / ICO（SVG、TIFF、HEIC 不支持）",
            )
        if _is_album_image(mime) and not image_signature_matches(Path(tmp_path), mime):
            raise HTTPException(status_code=400, detail="图片文件内容与声明的格式不一致，已拒绝上传")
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
        remote_client = None
        use_tg = pref in ("telegram", "auto") and tg_ready

        if use_tg and size <= MAX_BOT_DOWNLOAD:
            content = await asyncio.to_thread(Path(tmp_path).read_bytes)
            try:
                remote_client = TelegramClient(s["tg_bot_token"])
                tg_file_id, tg_unique, storage, tg_message_id, tg_size = await upload_to_storage(
                    remote_client, s["tg_chat_id"], filename, content, mime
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
                remote_client = TelegramClient(s["tg_bot_token"])
                sent_parts = await parts_mod.send_parts(remote_client, s["tg_chat_id"], filename, tmp_path, size)
                storage = "telegram"
            except TelegramError as e:
                raise HTTPException(
                    status_code=502, detail=f"分片上传 Telegram 失败：{e}。文件未保存，请重试。"
                ) from e

        if storage == "local":
            ext = re.sub(r"[^A-Za-z0-9.]", "", Path(filename).suffix[:10])
            if ext == ".":
                ext = ""
            name = f"{security.today_str()}_{secrets.token_hex(6)}{ext}"
            path = LOCAL_MEDIA_DIR / name
            # tmp_path 已位于 LOCAL_MEDIA_DIR：直接原子 rename，避免 2GB 文件再拷贝一遍占双倍磁盘。
            local_file = path
            os.replace(tmp_path, path)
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
                    "tg_file_unique_id, tg_message_id, local_path, purpose, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (kind, filename, mime, size, storage, tg_file_id, tg_unique,
                     tg_message_id, local_path, purpose, created_at),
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
                indexed = True
        except BaseException:
            if local_file is not None:
                try:
                    local_file.unlink(missing_ok=True)
                except OSError:
                    pass
            # Telegram accepted the upload before the local index transaction. If that
            # transaction fails, remove the remote message(s) best-effort so retries do
            # not leave unreferenced files accumulating in the storage chat.
            if remote_client is not None and storage == "telegram":
                message_ids = [tg_message_id]
                if sent_parts:
                    message_ids.extend(part.get("message_id") for part in sent_parts)
                for message_id in message_ids:
                    try:
                        if message_id is not None:
                            await remote_client.delete_message(s["tg_chat_id"], int(message_id))
                    except Exception:
                        logging.getLogger("myblog").warning(
                            "数据库写入失败后清理 Telegram 媒体消息失败（message_id=%s）",
                            message_id, exc_info=True,
                        )
            raise
        if (mime or "").lower().startswith("image/"):
            try:
                stamp = f"{size or 0}:{created_at}:{mime or ''}"
                thumb_src = local_file if (storage == "local" and local_file is not None) else Path(tmp_path)
                await asyncio.to_thread(thumbs.save_for_media, thumb_src, media_id, stamp)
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
    except BaseException:
        # Also covers failures between the local copy and DB transaction. Once the
        # index commit succeeds the file is live and must not be removed here.
        if local_file is not None and not indexed:
            try:
                local_file.unlink(missing_ok=True)
            except OSError:
                pass
        raise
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


async def _delete_telegram_messages(data: dict, part_message_ids: list[int]) -> None:
    """尽力删除媒体在 Telegram 存储频道里的消息（含分片）。

    删除媒体索引是主操作，Telegram 删除失败不能反向阻止本地删除；
    失败只记日志，避免把管理员卡在删不掉的状态。
    """
    if data.get("storage") != "telegram":
        return
    token = (common.get_setting("tg_bot_token", "") or "").strip()
    chat_id = (common.get_setting("tg_chat_id", "") or "").strip()
    if not token or not chat_id:
        return
    ids: list[int] = []
    for raw in [data.get("tg_message_id"), *part_message_ids]:
        try:
            mid = int(raw)
        except (TypeError, ValueError):
            continue
        if mid > 0 and mid not in ids:
            ids.append(mid)
    if not ids:
        return
    try:
        client = TelegramClient(token)
    except TelegramError:
        return
    for mid in ids:
        try:
            await client.delete_message(chat_id, mid)
        except TelegramError as e:
            logging.getLogger("myblog").warning("删除 Telegram 媒体消息 %s 失败：%s", mid, e)


def _comment_images(raw) -> list[int]:
    try:
        values = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    if not isinstance(values, list):
        return []
    out = []
    for value in values:
        mid = common.safe_row_id(value)
        if mid and mid not in out:
            out.append(mid)
    return out


def _drop_media_refs(conn, media_id: int) -> None:
    """清理业务表里对已删除媒体的引用，避免前台出现「图片不存在」。"""
    rows = conn.execute(
        "SELECT id, images FROM comments WHERE images LIKE ?", (f"%{media_id}%",)
    ).fetchall()
    for row in rows:
        images = _comment_images(row["images"])
        if media_id not in images:
            continue
        images = [mid for mid in images if mid != media_id]
        conn.execute(
            "UPDATE comments SET images = ? WHERE id = ?",
            (json.dumps(images, ensure_ascii=False), row["id"]),
        )
    conn.execute("DELETE FROM album_photos WHERE media_id = ?", (media_id,))


async def cleanup_orphan_comment_media(hours: int = 1) -> int:
    """删除超过 1 小时仍未被任何留言引用的评论图片（上传后失败 / 中途放弃的孤儿）。"""
    cutoff = security.iso_in(hours=-max(1, int(hours)))
    with db.connect() as conn:
        candidates = {
            int(r["id"]) for r in conn.execute(
                "SELECT id FROM media WHERE purpose = 'comment' AND created_at < ?", (cutoff,)
            ).fetchall()
        }
        referenced: set[int] = set()
        for row in conn.execute("SELECT images FROM comments").fetchall():
            referenced.update(_comment_images(row["images"]))
    removed = 0
    for media_id in sorted(candidates - referenced):
        try:
            if await delete_media(media_id):
                removed += 1
        except Exception:
            logging.getLogger("myblog").warning("清理孤儿评论图片 %s 失败", media_id, exc_info=True)
    return removed


async def delete_media(media_id: int) -> Optional[dict]:
    """删除媒体索引、磁盘文件、缓存、缩略图，并尽力删除 Telegram 消息。"""
    media_id = common.safe_row_id(media_id)
    if not media_id:
        return None
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM media WHERE id = ?", (media_id,)).fetchone()
        if row is None:
            return None
        part_message_ids = [
            r["message_id"] for r in conn.execute(
                "SELECT message_id FROM media_parts WHERE media_id = ?", (media_id,)
            ).fetchall() if r["message_id"] is not None
        ]
        # 文章封面 / 评论图片 / 相册里都可能引用它；先清引用，再删索引，
        # 避免前台出现「图片不存在」的悬空 ID。
        conn.execute("UPDATE posts SET cover_media_id = NULL WHERE cover_media_id = ?", (media_id,))
        _drop_media_refs(conn, media_id)
        conn.execute("DELETE FROM media_parts WHERE media_id = ?", (media_id,))
        conn.execute("DELETE FROM media WHERE id = ?", (media_id,))
        conn.commit()
        data = dict(row)
    _cleanup_media_files(data)
    await _delete_telegram_messages(data, part_message_ids)
    return data
