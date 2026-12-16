"""大文件分片中转：>20MB 的媒体切成 16MB 分片逐个 sendDocument 落 TG 存储会话，
访客读取时按需逐片 getFile 重组（支持 HTTP Range / 视频拖动进度条）。

为什么这样做：
  · Bot API getFile 下载上限 20MB，sendDocument 上传上限 50MB —— 单文件 20MB+ 无法整体下载；
  · 分片后每片 ≤16MB，getFile / sendDocument 都能正常工作，文件依然只存 TG，VPS 不落盘；
  · 代价是频道里每个文件会多条消息（分片数 = ceil(size / 16MB)），由媒体记录关联还原。
"""
import asyncio
import math

from . import db
from .telegram import TelegramClient, TelegramError

PART_SIZE = 16 * 1024 * 1024          # 每片 16MB，留足 getFile 20MB 上限的余量
MAX_PARTS_TOTAL = 2 * 1024 * 1024 * 1024  # 单文件总上限 2GB（约 128 片）
MAX_PARTS = MAX_PARTS_TOTAL // PART_SIZE


def part_count(total_size: int) -> int:
    return math.ceil(total_size / PART_SIZE) if total_size else 0


def _read_part_chunk(file_path: str, offset: int, size: int) -> bytes:
    with open(file_path, "rb") as f:
        f.seek(offset)
        return f.read(size)


async def send_parts(client: TelegramClient, chat_id: str, filename: str,
                     file_path: str, total_size: int) -> list[dict]:
    """把 file_path 按 16MB 分片 sendDocument 到 TG，返回 [{seq, file_id, unique_id, size, message_id}]。
    任何一片失败：best-effort 回滚已发送的分片（避免频道里留垃圾），然后抛 TelegramError。"""
    if not isinstance(total_size, int) or not 0 <= total_size <= MAX_PARTS_TOTAL:
        raise TelegramError("文件大小超过 2GB 分片上限")
    sent: list[dict] = []
    stem = filename.rsplit(".", 1)[0][:60] or "media"
    ext = ("." + filename.rsplit(".", 1)[-1]) if "." in filename else ""
    try:
        for seq in range(part_count(total_size)):
            chunk = await asyncio.to_thread(_read_part_chunk, file_path, seq * PART_SIZE, PART_SIZE)
            if not chunk:
                break
            part_name = f"{stem}.part{seq:04d}{ext}"
            result = await client.send_document_bytes(
                chat_id, part_name, chunk, "application/octet-stream",
                caption=f"{filename} · 分片 {seq + 1}",
            )
            doc = result.get("document") or {}
            fid = doc.get("file_id")
            if not fid:
                raise TelegramError("Telegram 未返回分片文件信息")
            sent.append({
                "seq": seq,
                "file_id": fid,
                "unique_id": doc.get("file_unique_id", ""),
                "size": len(chunk),
                "message_id": result.get("message_id"),
            })
        return sent
    except BaseException:
        for p in sent:  # 回滚：删除已发送的分片消息（best-effort，删除不了也不影响用户重试）
            try:
                if p.get("message_id"):
                    await client.delete_message(chat_id, int(p["message_id"]))
            except Exception:
                pass
        raise


def load_parts(media_id: int) -> list:
    with db.connect() as conn:
        return conn.execute(
            "SELECT seq, tg_file_id, tg_file_unique_id, size FROM media_parts WHERE media_id = ? ORDER BY seq ASC",
            (media_id,),
        ).fetchall()


async def download_part(client: TelegramClient, file_id: str) -> bytes:
    meta = await client.get_file(file_id)
    file_path = meta.get("file_path")
    if not file_path:
        raise TelegramError("Telegram 未返回 file_path")
    return await client.download_file(file_path)


def part_windows(parts: list, start: int, end: int):
    """把 [start, end] 字节区间映射到覆盖的分片：返回 [(part, slice_start, slice_end)]。
    slice_* 是 part 内的字节偏移（含端点 end → 字节 end 不包含？见返回约定：左闭右开 [s, e)）。"""
    windows = []
    offset = 0
    for p in parts:
        try:
            p_size = max(0, int(p["size"] or 0))
        except (TypeError, ValueError):
            # 备份导入 / 手工改库留下的坏值：按 0 字节片跳过，别让整次播放 500
            p_size = 0
        p_start, p_end = offset, offset + p_size  # [p_start, p_end)
        offset = p_end
        if p_end <= start:
            continue
        if p_start > end:
            break
        s = max(start, p_start) - p_start
        e = min(end, p_end - 1) - p_start + 1
        if e > s:
            windows.append((p, s, e))
    return windows
