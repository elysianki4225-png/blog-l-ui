"""Telegram Bot API 客户端（异步）。用作博客媒体存储：照片/视频/文档落到私有频道，
VPS 仅做 20MB 下载代理 + 小容量磁盘缓存，绝不把 t.me / telegram 链接暴露给访客。"""
from typing import Optional
import httpx

API = "https://api.telegram.org"
TIMEOUT = httpx.Timeout(30.0, connect=10.0)
SEND_TIMEOUT = httpx.Timeout(180.0, connect=10.0)  # 发送大文件分片放宽
MAX_BOT_DOWNLOAD = 20 * 1024 * 1024  # Telegram Bot API getFile 下载上限 20MB
MAX_UPLOAD = 50 * 1024 * 1024
# sendPhoto 的上限远小于 sendDocument：Bot API 只允许 10MB 的图片走 sendPhoto。
# 之前这里误用了 50MB，10–50MB 的图片会被 Telegram 直接拒绝，而其实完全可以用
# sendDocument 原样存下来（只是不会生成缩略图）。
MAX_PHOTO = 10 * 1024 * 1024


class TelegramError(Exception):
    pass


SUPPORTED_PROXY_SCHEMES = ("http", "https", "socks5", "socks5h")


def proxy_from_settings() -> str:
    """读取「设置 → 网络与代理」里保存的代理地址；空字符串表示直连。"""
    try:
        from . import common
        return (common.get_setting("tg_proxy_url", "") or "").strip()
    except Exception:
        return ""


def normalize_proxy_url(raw: str) -> str:
    """校验并规范化代理地址：http(s):// 或 socks5(h)://[user:pass@]host:port。空串 = 直连。"""
    from urllib.parse import urlsplit
    url = (raw or "").strip()
    if not url:
        return ""
    if len(url) > 400:
        raise ValueError("代理地址太长（上限 400 字符）")
    if any(ch.isspace() for ch in url):
        raise ValueError("代理地址里不能有空格或换行")
    try:
        parts = urlsplit(url)
    except Exception:
        raise ValueError("代理地址格式不对，应形如 socks5://127.0.0.1:10808 或 http://user:pass@host:port")
    scheme = (parts.scheme or "").lower()
    if scheme not in SUPPORTED_PROXY_SCHEMES:
        raise ValueError("只支持 http / https / socks5 / socks5h 代理")
    if not parts.hostname:
        raise ValueError("代理地址缺少主机名")
    try:
        port = parts.port
    except ValueError:
        raise ValueError("代理端口不是数字")
    if not port or not (1 <= port <= 65535):
        raise ValueError("代理端口必须在 1-65535 之间")
    if "/" in (parts.path or "") or parts.query or parts.fragment:
        raise ValueError("代理地址不要带路径、参数或 #号")
    userinfo = ""
    if parts.username is not None:
        from urllib.parse import quote, unquote
        userinfo = quote(unquote(parts.username), safe="")
        if parts.password is not None:
            userinfo += ":" + quote(unquote(parts.password), safe="")
        userinfo += "@"
    host = parts.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"{scheme}://{userinfo}{host}:{port}"


def mask_proxy_url(url: str) -> str:
    """把代理地址里的密码打码，用于回显给后台。"""
    url = (url or "").strip()
    if not url:
        return ""
    import re
    return re.sub(r"://([^:/@]+):([^@]+)@", lambda m: f"://{m.group(1)}:***@", url)


class TelegramClient:
    def __init__(self, token: str, proxy: Optional[str] = None):
        self.token = token.strip()
        if not self.token:
            raise TelegramError("未配置 Bot Token")
        # proxy=None → 用设置里保存的代理；proxy="" → 强制直连
        self.proxy = proxy_from_settings() if proxy is None else (proxy or "").strip()

    def _client(self, timeout) -> httpx.AsyncClient:
        if not self.proxy:
            return httpx.AsyncClient(timeout=timeout)
        try:
            return httpx.AsyncClient(timeout=timeout, proxy=self.proxy)
        except ImportError as e:
            raise TelegramError(
                "SOCKS 代理需要 socksio 依赖（重跑 install.sh 或 pip install socksio 后再试）"
            ) from e

    @property
    def _base(self) -> str:
        return f"{API}/bot{self.token}"

    def _safe_error(self, exc: Exception) -> str:
        """httpx 的错误里常带完整 URL（含 bot token）和代理密码，回显前必须打码。"""
        text = str(exc)
        if self.token:
            text = text.replace(self.token, "***")
        if self.proxy:
            # httpx 可能原样或百分号编码后带出代理地址；两种都盖掉密码
            text = text.replace(self.proxy, mask_proxy_url(self.proxy))
        return text

    async def _request(self, method: str, timeout: Optional[httpx.Timeout] = None, **kwargs):
        try:
            async with self._client(timeout or TIMEOUT) as client:
                resp = await client.post(f"{self._base}/{method}", **kwargs)
            data = resp.json()
        except httpx.HTTPError as e:
            raise TelegramError(f"连接 Telegram 失败：{self._safe_error(e)}") from e
        except ValueError as e:
            raise TelegramError("Telegram 返回了无法解析的响应") from e
        if not isinstance(data, dict):
            raise TelegramError("Telegram 返回了无法解析的响应")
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
        # 图片也可能接近 10MB，慢速移动网络下 30 秒默认超时太短
        return await self._request("sendPhoto", timeout=SEND_TIMEOUT, data=data, files=files)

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
        limit = MAX_BOT_DOWNLOAD + 1024
        try:
            chunks: list[bytes] = []
            received = 0
            async with self._client(httpx.Timeout(60.0, connect=10.0)) as client:
                async with client.stream("GET", url) as resp:
                    if resp.status_code != 200:
                        raise TelegramError(f"下载文件失败（HTTP {resp.status_code}）")
                    try:
                        announced = int(resp.headers.get("content-length") or 0)
                    except (TypeError, ValueError):
                        announced = 0
                    if announced > limit:
                        raise TelegramError("文件超过 Telegram Bot API 20MB 下载上限")
                    async for chunk in resp.aiter_bytes(256 * 1024):
                        received += len(chunk)
                        # Do not use resp.content here: a malformed or chunked response
                        # could otherwise consume arbitrary memory before the size check.
                        if received > limit:
                            raise TelegramError("文件超过 Telegram Bot API 20MB 下载上限")
                        chunks.append(chunk)
            return b"".join(chunks)
        except httpx.HTTPError as e:
            raise TelegramError(f"连接 Telegram 下载失败：{self._safe_error(e)}") from e


async def upload_to_storage(client: TelegramClient, chat_id: str, filename: str,
                            content: bytes, mime: str):
    """按 MIME 选择最合适的发送方式，返回 (file_id, file_unique_id, kind, message_id, 实际大小)。

    最后一个值是 Telegram 实际存下来的字节数，不能直接用上传前的 len(content)：
    sendPhoto / sendVideo 会压缩、缩放图片和视频，媒体库里记原始大小会导致
    「TG → 磁盘」迁移按大小校验时误报失败。
    """
    caption = f"{filename}"

    def _actual(obj: dict, fallback: int) -> int:
        try:
            return int(obj.get("file_size") or fallback)
        except (TypeError, ValueError):
            return fallback

    # Telegram 的 sendPhoto 不接受 SVG（会直接 400）；SVG 走 sendDocument
    # 原样保存，媒体库删除/下载也仍然正常。其它位图继续走 sendPhoto 生成预览。
    photo_mime = (mime or "").split(";", 1)[0].strip().lower()
    if photo_mime.startswith("image/") and photo_mime not in ("image/svg+xml", "image/svg") \
            and len(content) <= MAX_PHOTO:
        result = await client.send_photo_bytes(chat_id, filename, content, mime, caption=caption)
        photos = result.get("photo") or []
        if not photos:
            raise TelegramError("Telegram 未返回图片信息")
        largest = photos[-1]
        return (largest["file_id"], largest.get("file_unique_id", ""), "telegram",
                result.get("message_id"), _actual(largest, len(content)))
    if mime.startswith("video/") and len(content) <= MAX_UPLOAD:
        result = await client.send_video_bytes(chat_id, filename, content, mime, caption=caption)
        video = result.get("video") or {}
        if not video.get("file_id"):
            raise TelegramError("Telegram 未返回视频信息")
        return (video["file_id"], video.get("file_unique_id", ""), "telegram",
                result.get("message_id"), _actual(video, len(content)))
    result = await client.send_document_bytes(chat_id, filename, content, mime, caption=caption)
    doc = result.get("document") or {}
    if not doc.get("file_id"):
        raise TelegramError("Telegram 未返回文件信息")
    return (doc["file_id"], doc.get("file_unique_id", ""), "telegram",
            result.get("message_id"), _actual(doc, len(content)))
