"""Telegram Bot API 客户端（异步）。用作博客媒体存储：照片/视频/文档落到私有频道，
VPS 仅做 20MB 下载代理 + 小容量磁盘缓存，绝不把 t.me / telegram 链接暴露给访客。"""
from typing import Optional
import httpx

API = "https://api.telegram.org"
TIMEOUT = httpx.Timeout(30.0, connect=10.0)
SEND_TIMEOUT = httpx.Timeout(180.0, connect=10.0)  # 发送大文件分片放宽
MAX_BOT_DOWNLOAD = 20 * 1024 * 1024  # Telegram Bot API getFile 下载上限 20MB
MAX_UPLOAD = 50 * 1024 * 1024


class TelegramError(Exception):
    pass


class TelegramClient:
    def __init__(self, token: str):
        self.token = token.strip()
        if not self.token:
            raise TelegramError("未配置 Bot Token")

    @property
    def _base(self) -> str:
        return f"{API}/bot{self.token}"

    async def _request(self, method: str, timeout: Optional[httpx.Timeout] = None, **kwargs):
        try:
            async with httpx.AsyncClient(timeout=timeout or TIMEOUT) as client:
                resp = await client.post(f"{self._base}/{method}", **kwargs)
            data = resp.json()
        except httpx.HTTPError as e:
            raise TelegramError(f"连接 Telegram 失败：{e}") from e
        except ValueError as e:
            raise TelegramError("Telegram 返回了无法解析的响应") from e
        if not data.get("ok"):
            desc = data.get("description", "未知错误")
            raise TelegramError(f"Telegram 拒绝了请求：{desc}")
        return data["result"]

    async def get_me(self) -> dict:
        return await self._request("getMe")

    async def get_chat(self, chat_id: str) -> dict:
        return await self._request("getChat", data={"chat_id": chat_id})

    async def send_document_bytes(self, chat_id: str, filename: str, content: bytes,
                                  mime: str = "application/octet-stream", caption: str = "") -> dict:
        files = {"document": (filename, content, mime)}
        data = {"chat_id": chat_id}
        if caption:
            data["caption"] = caption[:1000]
        return await self._request("sendDocument", timeout=SEND_TIMEOUT, data=data, files=files)

    async def send_photo_bytes(self, chat_id: str, filename: str, content: bytes,
                               mime: str = "image/jpeg", caption: str = "") -> dict:
        files = {"photo": (filename, content, mime)}
        data = {"chat_id": chat_id}
        if caption:
            data["caption"] = caption[:1000]
        return await self._request("sendPhoto", data=data, files=files)

    async def send_video_bytes(self, chat_id: str, filename: str, content: bytes,
                               mime: str = "video/mp4", caption: str = "") -> dict:
        files = {"video": (filename, content, mime)}
        data = {"chat_id": chat_id}
        if caption:
            data["caption"] = caption[:1000]
        return await self._request("sendVideo", timeout=SEND_TIMEOUT, data=data, files=files)

    async def delete_message(self, chat_id: str, message_id: int) -> None:
        await self._request("deleteMessage", data={"chat_id": chat_id, "message_id": int(message_id)})

    async def send_message(self, chat_id: str, text: str) -> dict:
        return await self._request("sendMessage", data={"chat_id": chat_id, "text": text[:4000]})

    async def get_file(self, file_id: str) -> dict:
        return await self._request("getFile", data={"file_id": file_id})

    async def download_file(self, file_path: str) -> bytes:
        url = f"{API}/file/bot{self.token}/{file_path}"
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(60.0, connect=10.0)) as client:
                resp = await client.get(url)
            if resp.status_code != 200:
                raise TelegramError(f"下载文件失败（HTTP {resp.status_code}）")
            if len(resp.content) > MAX_BOT_DOWNLOAD + 1024:
                raise TelegramError("文件超过 Telegram Bot API 20MB 下载上限")
            return resp.content
        except httpx.HTTPError as e:
            raise TelegramError(f"连接 Telegram 下载失败：{e}") from e


async def upload_to_storage(client: TelegramClient, chat_id: str, filename: str,
                            content: bytes, mime: str):
    """按 MIME 选择最合适的发送方式，返回 (file_id, file_unique_id, kind, message_id)。"""
    caption = f"{filename}"
    if mime.startswith("image/") and len(content) <= MAX_UPLOAD:
        result = await client.send_photo_bytes(chat_id, filename, content, mime, caption=caption)
        photos = result.get("photo") or []
        if not photos:
            raise TelegramError("Telegram 未返回图片信息")
        largest = photos[-1]
        return largest["file_id"], largest.get("file_unique_id", ""), "telegram", result.get("message_id")
    if mime.startswith("video/") and len(content) <= MAX_UPLOAD:
        result = await client.send_video_bytes(chat_id, filename, content, mime, caption=caption)
        video = result.get("video") or {}
        if not video.get("file_id"):
            raise TelegramError("Telegram 未返回视频信息")
        return video["file_id"], video.get("file_unique_id", ""), "telegram", result.get("message_id")
    result = await client.send_document_bytes(chat_id, filename, content, mime, caption=caption)
    doc = result.get("document") or {}
    if not doc.get("file_id"):
        raise TelegramError("Telegram 未返回文件信息")
    return doc["file_id"], doc.get("file_unique_id", ""), "telegram", result.get("message_id")
