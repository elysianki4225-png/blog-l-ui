"""博客广告：数据结构、校验、前台输出。

一条广告只有两种形态：
- image：媒体库里的图片 + 可选链接
- text：一句文字 + 可选链接

列表存成紧凑 JSON，前台固定尺寸展示；图片再大也只会缩放进广告框。
"""
import json
from typing import Callable, Optional
from urllib.parse import urlparse

MAX_ITEMS = 8
MAX_TEXT = 120
MAX_ALT = 100
MAX_LINK = 500
DEFAULT_ROTATE = 6

# 这些图片类型虽然 mime 是 image/*，但 /media/ 为了防 XSS 会以附件下载，
# <img> 加载不出来；广告/封面等靠 <img> 展示的地方要排除。
UNSAFE_IMAGE_MIMES = {"image/svg+xml"}


def image_mime_ok(raw) -> bool:
    mime = str(raw or "").split(";", 1)[0].strip().lower()
    return mime.startswith("image/") and mime not in UNSAFE_IMAGE_MIMES


class AdError(ValueError):
    """给用户看的广告配置错误。"""


def _clean_link(raw) -> str:
    link = str(raw or "").strip()
    if not link:
        return ""
    if len(link) > MAX_LINK:
        raise AdError(f"广告链接最多 {MAX_LINK} 个字")
    # 反斜杠会被浏览器当成斜杠，可能把站内链接悄悄变成站外跳转；
    # 控制字符也一并拒掉。
    if "\\" in link or any(ord(ch) < 32 or ord(ch) == 127 for ch in link):
        raise AdError("广告链接里不能有反斜杠或控制字符")
    if link.startswith("//"):
        # 协议相对地址看起来像站内路径，实际会跳到别的域名，直接拒掉
        raise AdError("站内链接请以单个 / 开头")
    if link.startswith("/"):
        return link
    parsed = urlparse(link)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise AdError("广告链接需要以 http(s):// 或 / 开头")
    return link


def _clean_one(item: dict, image_ok: Optional[Callable[[int], bool]] = None,
               require_media: bool = True) -> Optional[dict]:
    kind = "image" if str(item.get("kind") or "").strip().lower() == "image" else "text"
    link = _clean_link(item.get("link"))
    alt = str(item.get("alt") or "").strip()[:MAX_ALT]

    if kind == "image":
        raw_id = item.get("media_id")
        try:
            media_id = int(raw_id) if raw_id not in (None, "") else 0
        except (TypeError, ValueError):
            media_id = 0
        if not media_id:
            # 刚添加、还没选图的空卡片直接跳过，不让保存失败
            if not link:
                return None
            raise AdError("图片广告需要先选一张图片")
        if require_media and image_ok is not None and not image_ok(media_id):
            raise AdError("选中的图片已失效或格式不支持（SVG 不能作为广告图），重新选一张")
        return {"kind": "image", "media_id": media_id, "link": link, "alt": alt}

    text = str(item.get("text") or "").strip()
    if len(text) > MAX_TEXT:
        raise AdError(f"广告文字最多 {MAX_TEXT} 个字")
    if not text:
        return None
    return {"kind": "text", "text": text, "link": link}


def clean_items(raw, image_ok: Optional[Callable[[int], bool]] = None,
                require_media: bool = True) -> list:
    """校验并收敛成可存库的结构；空卡片自动跳过。"""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise AdError("广告数据格式不对")
    out = []
    for item in raw:
        if not isinstance(item, dict):
            raise AdError("广告数据格式不对")
        cleaned = _clean_one(item, image_ok=image_ok, require_media=require_media)
        if cleaned is not None:
            out.append(cleaned)
        if len(out) > MAX_ITEMS:
            raise AdError(f"每个广告位最多 {MAX_ITEMS} 条")
    return out


def load_stored(raw) -> list:
    """后台编辑用：尽量把已存的数据还原，不因为图片被删就把整条丢掉。"""
    try:
        data = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    out = []
    for item in data[:MAX_ITEMS]:
        if not isinstance(item, dict):
            continue
        kind = "image" if str(item.get("kind") or "").lower() == "image" else "text"
        entry = {
            "kind": kind,
            "link": str(item.get("link") or "")[:MAX_LINK],
            "alt": str(item.get("alt") or "")[:MAX_ALT],
        }
        if kind == "image":
            try:
                entry["media_id"] = int(item.get("media_id") or 0) or None
            except (TypeError, ValueError):
                entry["media_id"] = None
        else:
            entry["text"] = str(item.get("text") or "")[:MAX_TEXT]
            if not entry["text"]:
                continue
        if kind == "image" and not entry["media_id"]:
            continue
        out.append(entry)
    return out


def for_public(raw, image_ok: Callable[[int], bool]) -> list:
    """前台输出：图片必须还在媒体库里且是图片，链接再兜底清洗一次。"""
    try:
        data = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    out = []
    for item in data[:MAX_ITEMS]:
        if not isinstance(item, dict):
            continue
        kind = "image" if str(item.get("kind") or "").lower() == "image" else "text"
        try:
            link = _clean_link(item.get("link"))
        except AdError:
            link = ""
        if kind == "image":
            try:
                media_id = int(item.get("media_id") or 0)
            except (TypeError, ValueError):
                media_id = 0
            if not media_id or not image_ok(media_id):
                continue
            out.append({
                "kind": "image",
                "media_id": media_id,
                "link": link,
                "alt": str(item.get("alt") or "")[:MAX_ALT] or "广告",
            })
        else:
            text = str(item.get("text") or "").strip()[:MAX_TEXT]
            if not text:
                continue
            out.append({"kind": "text", "text": text, "link": link})
    return out


def serialize(items: list) -> str:
    return json.dumps(items, ensure_ascii=False, separators=(",", ":"))


def rotate_seconds(value) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        n = DEFAULT_ROTATE
    return min(60, max(3, n))
