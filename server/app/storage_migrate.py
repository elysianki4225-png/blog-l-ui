"""媒体存储位置：TG ↔ 服务器磁盘 双向迁移（后台任务 + 进度轮询）与全量数据打包导出。

用户契约：
  · 支持选择 TG 存储 / 落盘存储（media_storage 设置），也支持互相迁移；
  · 迁移成功后，来源侧数据会被删除（本地文件已删 / TG 消息尽力删除并汇报结果）；
  · TG → 磁盘迁移前先做空间检查：磁盘不够就拒绝启动，前端提示「无法迁移」，
    并可改用「打包下载到你的设备」（导出媒体文件 + 文章 JSON，不落盘到服务器）；
  · 单文件失败：保留来源侧数据，不产生目标侧半成品（临时文件直接清理）；
  · 逐文件原子提交：即使中途中断/重启，最多是当前文件不完整（会被重试覆盖），其余都一致。
"""
from typing import Optional
import asyncio
import json
import os
import secrets
import shutil
import time
from pathlib import Path

from . import common, db, parts as parts_mod, security
from .config import LOCAL_MEDIA_DIR, PROXY_CACHE_DIR, safe_local_media_path
from .telegram import TelegramClient, TelegramError, MAX_BOT_DOWNLOAD, upload_to_storage

MAX_ERRORS = 20
DISK_MARGIN_ABS = 64 * 1024 * 1024  # 迁移需要的绝对安全余量 64MB
DISK_MARGIN_RATIO = 0.05            # 以及 5% 余量


class _Cancelled(Exception):
    """用户取消迁移：在单个大文件的分片循环里也可以立刻中止。"""


class MigrateJob:
    def __init__(self):
        self.reset()

    def reset(self):
        self.direction: Optional[str] = None       # tg_to_local | local_to_tg
        self.state = "idle"                        # idle|running|done|cancelled|failed
        self.total_items = 0
        self.total_bytes = 0
        self.done_items = 0
        self.done_bytes = 0
        self.current = ""
        self.errors: list[str] = []
        self.error_count = 0
        self.summary = ""
        self.started_at: Optional[float] = None
        self.finished_at: Optional[float] = None
        self.cancel_requested = False
        self.tg_deleted = 0
        self.tg_delete_failed = 0
        self.local_deleted = 0

    def snapshot(self) -> dict:
        return {
            "state": self.state,
            "direction": self.direction,
            "total_items": self.total_items,
            "total_bytes": self.total_bytes,
            "done_items": self.done_items,
            "done_bytes": self.done_bytes,
            "current": self.current,
            "errors": list(self.errors[:MAX_ERRORS]),
            "error_count": self.error_count,
            "summary": self.summary,
            "cancel_requested": self.cancel_requested,
            "tg_deleted": self.tg_deleted,
            "tg_delete_failed": self.tg_delete_failed,
            "local_deleted": self.local_deleted,
        }


job = MigrateJob()


def _int_or_zero(value) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _media_rows(storage: str):
    # Keep the query parameterized even though the sole current caller chooses from
    # internal migration directions; this helper must not become an SQL-fragment API.
    if storage not in {"local", "telegram"}:
        raise ValueError("storage 必须是 local 或 telegram")
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT id, filename, mime, size, storage, tg_file_id, tg_file_unique_id, tg_message_id, local_path "
            "FROM media WHERE storage = ? ORDER BY id",
            (storage,),
        ).fetchall()
    return [dict(r) for r in rows]


def _tg_binding() -> tuple[str, str]:
    s = common.get_settings_dict(["tg_bot_token", "tg_chat_id"])
    return s["tg_bot_token"].strip(), s["tg_chat_id"].strip()


def _disk_free() -> int:
    try:
        return shutil.disk_usage(LOCAL_MEDIA_DIR).free
    except OSError:
        return 0


def storage_info() -> dict:
    local_query = "SELECT COUNT(*) AS c, COALESCE(SUM(size),0) AS b FROM media WHERE storage = 'local'"
    with db.connect() as conn:
        lt = conn.execute(local_query).fetchone()
        tg_rows = conn.execute(
            "SELECT m.id, m.size, p.media_id AS part_media_id, p.size AS part_size "
            "FROM media m LEFT JOIN media_parts p ON p.media_id = m.id "
            "WHERE m.storage = 'telegram' ORDER BY m.id, p.seq"
        )
        # Iterate rather than fetchall: a large backup can contain many media parts.
        # Derive each Telegram size from parts when present, clamp to the product's 2
        # GiB cap, and avoid SQLite SUM overflow on malformed metadata.
        tg_count = tg_bytes = 0
        current_id = None
        media_size = 0
        part_size_total = 0
        has_parts = False

        def _flush_tg_media():
            if current_id is None:
                return
            amount = part_size_total if has_parts else _int_or_zero(media_size)
            return min(parts_mod.MAX_PARTS_TOTAL, amount)

        for row in tg_rows:
            media_id = row["id"]
            if media_id != current_id:
                flushed = _flush_tg_media()
                if flushed is not None:
                    tg_bytes += flushed
                current_id = media_id
                media_size = row["size"]
                part_size_total = 0
                has_parts = False
                tg_count += 1
            if row["part_media_id"] is not None:
                has_parts = True
                part_size_total = min(
                    parts_mod.MAX_PARTS_TOTAL,
                    part_size_total + _int_or_zero(row["part_size"]),
                )
        flushed = _flush_tg_media()
        if flushed is not None:
            tg_bytes += flushed
    disk_total = disk_free = 0
    try:
        usage = shutil.disk_usage(LOCAL_MEDIA_DIR)
        disk_total, disk_free = usage.total, usage.free
    except OSError:
        pass
    pref = common.get_setting("media_storage", "auto").strip().lower() or "auto"
    token, chat = _tg_binding()
    return {
        "media_storage": pref,
        "telegram_configured": bool(token and chat),
        "local_count": int(lt["c"]),
        "local_bytes": max(0, int(lt["b"])),
        "tg_count": tg_count,
        "tg_bytes": tg_bytes,
        "disk_total": disk_total,
        "disk_free": disk_free,
        "can_migrate_tg_to_local": disk_free >= tg_bytes + max(DISK_MARGIN_ABS, int(tg_bytes * DISK_MARGIN_RATIO)),
    }


def migration_plan(direction: str) -> dict:
    info = storage_info()
    if direction == "local_to_tg":
        items, bytes_sum, free = info["local_count"], info["local_bytes"], None
        if not info["telegram_configured"]:
            return {**info, "items": items, "bytes": bytes_sum, "direction": direction,
                    "can_migrate": False,
                    "message": "尚未绑定 Telegram Bot / 存储频道——请先在「设置 → Telegram 绑定」配置，然后再迁移。"}
        return {**info, "items": items, "bytes": bytes_sum, "direction": direction,
                "can_migrate": items > 0,
                "message": "" if items > 0 else "没有需要迁移的磁盘媒体。"}
    if direction == "tg_to_local":
        items, bytes_sum, free = info["tg_count"], info["tg_bytes"], info["disk_free"]
        need = bytes_sum + max(DISK_MARGIN_ABS, int(bytes_sum * DISK_MARGIN_RATIO))
        # 从 TG 下载同样需要 Bot：token / chat 没配时，任务只会逐个失败，
        # 不如在计划阶段就明确拒绝，前端能直接提示先去绑定。
        ok = info["telegram_configured"] and free >= need and items > 0
        msg = ""
        if not info["telegram_configured"]:
            msg = "尚未绑定 Telegram Bot / 存储频道——请先在「设置 → Telegram 绑定」配置，然后再迁移。"
        elif items == 0:
            msg = "没有需要迁移的 Telegram 媒体。"
        elif free < need:
            msg = (f"TG 中有 {items} 个文件 · {bytes_sum / 1024 / 1024:.1f} MB，"
                   f"而本机磁盘仅剩 {free / 1024 / 1024 / 1024:.2f} GB（需要约 {need / 1024 / 1024 / 1024:.2f} GB 含安全余量），无法迁移。")
        return {**info, "items": items, "bytes": bytes_sum, "free": free, "need": need,
                "direction": direction, "can_migrate": ok, "message": msg}
    raise ValueError("direction 必须是 tg_to_local 或 local_to_tg")


_task: Optional[asyncio.Task] = None


def _consume_task(task: asyncio.Task) -> None:
    global _task
    if _task is task:
        _task = None
    try:
        task.exception()
    except (asyncio.CancelledError, Exception):
        pass


async def start_migration(direction: str) -> dict:
    if job.state == "running":
        raise RuntimeError("已有迁移任务正在进行中")
    plan = migration_plan(direction)
    if not plan["can_migrate"]:
        raise RuntimeError(plan["message"] or "无法迁移")
    job.reset()
    job.direction = direction
    job.state = "running"
    job.total_items = plan["items"]
    job.total_bytes = plan["bytes"]
    job.started_at = time.time()
    global _task
    task = asyncio.create_task(_run())
    _task = task
    task.add_done_callback(_consume_task)
    return job.snapshot()


async def _run() -> None:
    direction = job.direction
    try:
        # 取绑定 / 读媒体列表也可能失败（DB 损坏、权限、连接池耗尽）。
        # 这些初始化必须放在 try 内，否则后台任务直接异常退出，job.state
        # 会永远停在 running，之后所有迁移请求都被 409 拒绝。
        token, chat_id = _tg_binding()
        rows = _media_rows("local" if direction == "local_to_tg" else "telegram")
        client = TelegramClient(token) if token else None
        for row in rows:
            if job.cancel_requested:
                job.state = "cancelled"
                job.summary = f"已取消：完成 {job.done_items}/{job.total_items} 个，失败 {job.error_count} 个"
                job.finished_at = time.time()
                return
            job.current = row["filename"] or f"#{row['id']}"
            try:
                migrated_bytes = (await _migrate_one_local_to_tg(client, chat_id, row)
                                  if direction == "local_to_tg"
                                  else await _migrate_one_tg_to_local(client, chat_id, row))
                job.done_bytes += migrated_bytes
                job.done_items += 1
            except _Cancelled:
                job.state = "cancelled"
                job.summary = f"已取消：完成 {job.done_items}/{job.total_items} 个，失败 {job.error_count} 个"
                job.finished_at = time.time()
                return
            except Exception as e:  # 单文件失败：记录并继续，来源侧数据保留
                job.error_count += 1
                # 只保留前 MAX_ERRORS 条方便排查；错误总数单独计数，
                # 否则海量坏文件会把迁移任务自己的内存撑爆。
                if len(job.errors) < MAX_ERRORS:
                    job.errors.append(f"{row['filename']}: {e}")
        job.current = ""
        job.finished_at = time.time()
        if job.done_items == 0 and job.error_count:
            job.state = "failed"
            job.summary = f"迁移失败：{job.error_count} 个文件均未成功（来源侧数据已保留）"
        else:
            job.state = "done"
            job.summary = (f"完成 {job.done_items}/{job.total_items} 个"
                           + (f"，{job.error_count} 个失败（来源侧保留）" if job.error_count else "，全部成功"))
    except Exception as e:
        job.state = "failed"
        job.summary = f"迁移中断：{e}"
        job.finished_at = time.time()
        job.current = ""


async def _migrate_one_local_to_tg(client, chat_id: str, row: dict) -> int:
    """本地 → TG。成功后删除本地文件。返回迁移字节数。"""
    src = safe_local_media_path(row["local_path"])
    if src is None:
        raise RuntimeError("本地文件缺失（可能已被手动删除），已跳过")
    # 以磁盘上的真实大小为准：数据库里的 size 可能是旧备份 / 手工改过的值，
    # 用它决定「单文件还是分片」会把小文件误切片，也会让迁移后的 Content-Length 对不上。
    size = src.stat().st_size
    if not 0 <= size <= parts_mod.MAX_PARTS_TOTAL:
        raise RuntimeError("本地媒体超过 2GB 分片上限，来源文件保留")
    filename = row["filename"] or src.name
    mime = row["mime"] or "application/octet-stream"
    if client is None:
        raise RuntimeError("Telegram 未绑定")
    if job.cancel_requested:
        raise _Cancelled()
    sent_parts = []
    message_id = None
    if size <= MAX_BOT_DOWNLOAD:
        content = src.read_bytes()
        fid, unique, _kind, message_id, actual_size = await upload_to_storage(
            client, chat_id, filename, content, mime
        )
    else:
        sent_parts = await parts_mod.send_parts(client, chat_id, filename, str(src), size)
        actual_size = sum(int(p["size"] or 0) for p in sent_parts)
    try:
        with db.connect() as conn:
            if size <= MAX_BOT_DOWNLOAD:
                conn.execute(
                    "UPDATE media SET storage = 'telegram', tg_file_id = ?, tg_file_unique_id = ?, "
                    "tg_message_id = ?, local_path = NULL, size = ? WHERE id = ?",
                    (fid, unique, message_id, actual_size, row["id"]),
                )
            else:
                conn.execute(
                    "UPDATE media SET storage = 'telegram', tg_file_id = NULL, tg_file_unique_id = NULL, "
                    "tg_message_id = NULL, local_path = NULL, size = ? WHERE id = ?",
                    (actual_size, row["id"]),
                )
                conn.executemany(
                    "INSERT OR REPLACE INTO media_parts(media_id, seq, tg_file_id, tg_file_unique_id, size, message_id) VALUES (?, ?, ?, ?, ?, ?)",
                    [(row["id"], p["seq"], p["file_id"], p["unique_id"], p["size"], p.get("message_id")) for p in sent_parts],
                )
            conn.commit()
    except BaseException:
        # Keep the local source as the authoritative copy if the index transaction
        # failed, and remove the already-uploaded target to avoid an orphan in Telegram.
        ids = [message_id] + [part.get("message_id") for part in sent_parts]
        for mid in ids:
            try:
                if mid is not None:
                    await client.delete_message(chat_id, int(mid))
            except Exception:
                pass
        raise
    # 提交成功后才删来源侧文件
    try:
        src.unlink(missing_ok=True)
        job.local_deleted += 1
    except OSError:
        pass
    _drop_proxy_cache(row["id"])
    return int(actual_size if size > MAX_BOT_DOWNLOAD else size)


async def _migrate_one_tg_to_local(client, chat_id: str, row: dict) -> int:
    """TG → 磁盘。成功后尽力删除 TG 消息。返回迁移字节数。"""
    if client is None:
        raise RuntimeError("Telegram 未绑定")
    filename = row["filename"] or f"media-{row['id']}"
    ext = Path(filename).suffix[:10]
    unique_name = f"{security.today_str()}_{secrets.token_hex(6)}{ext}"
    tmp = LOCAL_MEDIA_DIR / f".migrating-{row['id']}.tmp"
    written = 0
    part_rows = parts_mod.load_parts(row["id"])
    expected_parts: list[int] = []
    if part_rows:
        if len(part_rows) > parts_mod.MAX_PARTS:
            raise RuntimeError("Telegram 分片数量超过安全上限（来源侧数据保留）")
        total_parts_size = 0
        for seq, part in enumerate(part_rows):
            try:
                part_seq = int(part["seq"])
                part_size = int(part["size"] or 0)
            except (TypeError, ValueError, OverflowError):
                raise RuntimeError("Telegram 分片元数据无效（来源侧数据保留）") from None
            if part_seq != seq or not 1 <= part_size <= parts_mod.PART_SIZE:
                raise RuntimeError("Telegram 分片顺序或大小无效（来源侧数据保留）")
            total_parts_size += part_size
            if total_parts_size > parts_mod.MAX_PARTS_TOTAL:
                raise RuntimeError("Telegram 媒体超过 2GB 安全上限（来源侧数据保留）")
            expected_parts.append(part_size)
    try:
        with tmp.open("wb") as out:
            if part_rows:
                for idx, part in enumerate(part_rows):
                    expected_size = expected_parts[idx]
                    if job.cancel_requested:
                        raise _Cancelled()
                    data = await parts_mod.download_part(client, part["tg_file_id"])
                    if len(data) != expected_size:
                        raise RuntimeError("Telegram 分片大小与记录不符（来源侧数据保留）")
                    if written + len(data) > parts_mod.MAX_PARTS_TOTAL:
                        raise RuntimeError("Telegram 媒体超过 2GB 安全上限（来源侧数据保留）")
                    out.write(data)
                    written += len(data)
            else:
                meta = await client.get_file(row["tg_file_id"] or "")
                file_path = meta.get("file_path")
                if not file_path:
                    raise TelegramError("Telegram 未返回 file_path")
                data = await client.download_file(file_path)
                out.write(data)
                written = len(data)
        # 分片是原样字节，大小必须严格一致；单文件可能是 Telegram 压缩过的
        # 图片 / 视频（旧记录里存的是上传前大小），不能按旧 size 判失败，
        # 否则这些媒体永远迁不回来。迁移成功后用实际写入大小修正记录。
        # 但空响应不能当成成功：那会把一条好好的 TG 媒体改成 0 字节本地文件，
        # 随后还会删掉 TG 消息，属于不可逆的数据丢失。
        if not part_rows and written <= 0:
            raise RuntimeError("Telegram 返回了空文件，已中止（来源侧数据保留）")
        # 以分片记录的总大小为准（旧备份里的 media.size 可能已经过时）。
        expected = sum(expected_parts)
        if part_rows and written != expected:
            raise RuntimeError(f"大小不符（写入 {written} 字节，预期 {expected}）")
        final = LOCAL_MEDIA_DIR / unique_name
        os.replace(tmp, final)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    # 写库：先记住要删的 TG 消息 id，再清 TG 字段并删分片索引
    def _msg_id(value):
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    try:
        with db.connect() as conn:
            part_rows = conn.execute("SELECT message_id FROM media_parts WHERE media_id = ?", (row["id"],)).fetchall()
            message_ids = [mid for r in part_rows if (mid := _msg_id(r["message_id"]))]
            own_msg_id = _msg_id(row.get("tg_message_id"))
            if own_msg_id:
                message_ids.append(own_msg_id)
            conn.execute("DELETE FROM media_parts WHERE media_id = ?", (row["id"],))
            conn.execute(
                "UPDATE media SET storage = 'local', local_path = ?, size = ?, tg_file_id = NULL, "
                "tg_file_unique_id = NULL, tg_message_id = NULL WHERE id = ?",
                (str(final), written, row["id"]),
            )
            conn.commit()
    except BaseException:
        # The database still points at Telegram, so remove the unreferenced local copy;
        # the source Telegram messages are deliberately untouched on failure.
        try:
            final.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    _drop_proxy_cache(row["id"])
    # 来源侧（TG）删除：尽力而为，失败不影响迁移结果，但如实汇报
    for message_id in message_ids:
        try:
            await client.delete_message(chat_id, message_id)
            job.tg_deleted += 1
        except Exception:
            job.tg_delete_failed += 1
    return int(written)


def _drop_proxy_cache(media_id: int) -> None:
    for name in (f"{media_id}_parts",):
        try:
            (PROXY_CACHE_DIR / name).unlink(missing_ok=True)
        except OSError:
            pass
    try:
        for e in PROXY_CACHE_DIR.iterdir():
            if e.name.startswith(f"{media_id}_"):
                e.unlink(missing_ok=True)
    except OSError:
        pass


# ============ 全量数据打包导出（tar.gz 流式，内存恒定，不落盘） ============

def _tar_header(name: bytes, size: int, mtime: int) -> bytes:
    h = bytearray(512)
    name = name[:100]
    h[0:len(name)] = name
    h[100:108] = b"0000644\0"
    h[108:116] = b"0000000\0"
    h[116:124] = b"0000000\0"
    h[124:136] = format(size, "011o").encode() + b"\0"
    h[136:148] = format(int(mtime), "011o").encode() + b"\0"
    h[148:156] = b"        "
    h[156] = ord("0")
    h[257:263] = b"ustar\0"
    h[263:265] = b"00"
    h[265:297] = b"root".ljust(32, b"\0")
    h[297:329] = b"root".ljust(32, b"\0")
    checksum = sum(h)
    h[148:156] = format(checksum, "06o").encode() + b"\0 "
    return bytes(h)


async def _iter_file_chunks(path: Path, chunk_size: int = 1024 * 1024):
    with path.open("rb") as f:
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            yield chunk


async def _chunk_bytes(data: bytes, chunk_size: int = 1024 * 1024):
    for i in range(0, len(data), chunk_size):
        yield data[i:i + chunk_size]


async def _export_entries():
    """产出 (tar_name, size, mtime, chunk_iterator)。调用方负责写 header/padding。"""
    with db.connect() as conn:
        posts = [dict(r) for r in conn.execute(
            "SELECT id, title, slug, content_md, excerpt, status, cover_media_id, post_css, post_js, "
            "pinned_at, view_count, created_at, updated_at, published_at FROM posts ORDER BY id"
        ).fetchall()]
        tag_map: dict = {}
        for r in conn.execute("SELECT post_id, tag FROM post_tags ORDER BY tag").fetchall():
            tag_map.setdefault(r["post_id"], []).append(r["tag"])
        for post in posts:
            post["tags"] = tag_map.get(post["id"], [])
        media_rows = [dict(r) for r in conn.execute("SELECT * FROM media ORDER BY id").fetchall()]
    exported_at = security.iso_now()
    posts_bytes = json.dumps({
        "format": "myblog-export",
        "version": "1.1.0",
        "exported_at": exported_at,
        "posts": posts,
    }, ensure_ascii=False, indent=2).encode("utf-8")
    yield ("myblog-export/posts.json", len(posts_bytes), time.time(), _chunk_bytes(posts_bytes))

    # 媒体迁移包也要能当「整站备份」用：backup.json 与后台「导出整站备份」
    # 同一格式，可在新机器直接通过导入接口恢复标签、设置、评论等完整数据。
    # 单独保留 posts.json / media-index.json 是为了兼容旧的迁移工具。
    from . import admin_core
    try:
        # 大站整库序列化放线程池：导出流不该把事件循环卡住
        backup_bytes = await asyncio.to_thread(admin_core.build_backup_payload)
    except Exception as e:
        raise RuntimeError(f"生成整站备份失败，已中止导出：{e}") from e
    yield ("myblog-export/backup.json", len(backup_bytes), time.time(), _chunk_bytes(backup_bytes))

    manifest = {
        "format": "myblog-export",
        "version": "1.1.0",
        "exported_at": exported_at,
        "files": ["posts.json", "backup.json", "media-index.json", "media/"],
        "note": "backup.json 可直接用于后台「导入整站备份」；media/ 是媒体二进制，media-index.json 记录映射。",
    }
    manifest_bytes = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
    yield ("myblog-export/manifest.json", len(manifest_bytes), time.time(), _chunk_bytes(manifest_bytes))

    token, _chat_id = _tg_binding()
    client = TelegramClient(token) if token else None
    index_entries = []
    for r in media_rows:
        try:
            media_tag = f"{int(r['id']):05d}"
        except (TypeError, ValueError):
            media_tag = "".join(c if c.isalnum() else "_" for c in str(r["id"]))[:10] or "media"
        base = os.path.basename(r["filename"] or f"media-{media_tag}") or "file"
        # tar 头只有 100 字节的 name 字段：中文名按字符截断会被截成半个 UTF-8
        # 字符，解包时报错。这里统一压成 ASCII，原始文件名仍完整保存在索引里。
        base = "".join(c if (c.isascii() and c.isprintable() and c not in "\\/") else "_"
                       for c in base)[:60] or "file"
        tar_name = f"myblog-export/media/{media_tag}-{base}"
        size = _int_or_zero(r["size"])
        if size > parts_mod.MAX_PARTS_TOTAL:
            raise RuntimeError("媒体记录超过 2GB 安全上限，导出中止")
        archive_path = ""
        if r["storage"] == "local":
            p = safe_local_media_path(r["local_path"])
            if p is None:
                pass  # 本地文件缺失 / 路径越界：跳过，索引里不写 archive_path
            else:
                actual = p.stat().st_size
                archive_path = tar_name
                index_entries.append({"id": r["id"], "filename": r["filename"], "mime": r["mime"],
                                      "size": actual, "storage": r["storage"], "archive_path": archive_path})
                yield (tar_name, actual, time.time(), _iter_file_chunks(p))
        else:
            if client is None:
                pass  # 未绑定 Telegram：不写「有大小但没有内容」的坏 tar 条目
            else:
                part_rows = parts_mod.load_parts(r["id"])
                if part_rows:
                    if len(part_rows) > parts_mod.MAX_PARTS:
                        raise RuntimeError("Telegram 分片数量超过安全上限，导出中止")
                    part_sizes = []
                    for expected_seq, part in enumerate(part_rows):
                        try:
                            seq = int(part["seq"])
                            part_size = int(part["size"] or 0)
                        except (TypeError, ValueError, OverflowError):
                            raise RuntimeError("Telegram 分片元数据无效，导出中止") from None
                        if seq != expected_seq or not 1 <= part_size <= parts_mod.PART_SIZE:
                            raise RuntimeError("Telegram 分片顺序或大小无效，导出中止")
                        part_sizes.append(part_size)
                    total = sum(part_sizes)
                    if total > parts_mod.MAX_PARTS_TOTAL:
                        raise RuntimeError("Telegram 媒体超过 2GB 安全上限，导出中止")
                else:
                    total = size
                if not 0 < total <= parts_mod.MAX_PARTS_TOTAL:
                    raise RuntimeError("Telegram 媒体大小无效或超过 2GB 上限，导出中止")
                archive_path = tar_name

                async def tg_iter(row=r, parts=part_rows, client=client, total=total):
                    if parts:
                        for part in parts:
                            data = await parts_mod.download_part(client, part["tg_file_id"])
                            # 分片实际字节必须和库里记录的一致；否则 tar header 写的
                            # total 与实际写入不符，整包会在客户端解压时报错。
                            if len(data) != _int_or_zero(part["size"]):
                                raise RuntimeError("Telegram 分片大小与记录不符，导出中止")
                            yield data
                    else:
                        meta = await client.get_file(row["tg_file_id"] or "")
                        file_path = meta.get("file_path")
                        if not file_path:
                            # 已经写了 tar header，此时不能静默 return：调用方会少写 total
                            # 字节，整包 tar.gz 直接损坏。抛错让导出明确失败。
                            raise RuntimeError("Telegram 未返回 file_path，导出中止")
                        data = await client.download_file(file_path)
                        if len(data) != total:
                            raise RuntimeError("Telegram 文件大小与记录不符，导出中止")
                        yield data

                index_entries.append({"id": r["id"], "filename": r["filename"], "mime": r["mime"],
                                      "size": total, "storage": r["storage"], "archive_path": archive_path})
                yield (tar_name, total, time.time(), tg_iter())
        if not archive_path:
            # 仍然保留一条索引，方便用户知道这个媒体为什么没出现在 tar 里。
            index_entries.append({"id": r["id"], "filename": r["filename"], "mime": r["mime"],
                                  "size": size, "storage": r["storage"], "archive_path": ""})

    index_bytes = json.dumps({"media": index_entries}, ensure_ascii=False, indent=2).encode("utf-8")
    yield ("myblog-export/media-index.json", len(index_bytes), time.time(), _chunk_bytes(index_bytes))


async def export_tar_gz_stream():
    """流式产出 .tar.gz 字节：内存恒定（单个 TG 分片 ≤16MB），全程不落盘。"""
    import zlib
    comp = zlib.compressobj(6, zlib.DEFLATED, 16 + zlib.MAX_WBITS)

    def emit(data: bytes):
        out = comp.compress(data)
        return (out,) if out else ()

    async for name, size, mtime, chunks in _export_entries():
        header = _tar_header(name.encode("utf-8"), size, int(mtime))
        for piece in emit(header):
            yield piece
        sent = 0
        async for chunk in chunks:
            sent += len(chunk)
            for piece in emit(chunk):
                yield piece
        if sent != size:
            # 兜底：任何来源（磁盘文件被截断 / TG 返回短包）都不允许产出损坏的 tar。
            raise RuntimeError(f"导出条目 {name} 实际写入 {sent} 字节，与标称 {size} 字节不符")
        pad = (512 - (sent % 512)) % 512
        if pad:
            for piece in emit(b"\0" * pad):
                yield piece
    for piece in emit(b"\0" * 1024):
        yield piece
    tail = comp.flush()
    if tail:
        yield tail
