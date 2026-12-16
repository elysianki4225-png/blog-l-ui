"""浏览器能直接显示的图片 MIME 白名单。

媒体库允许保存任意文件，但封面、头像、相册、广告、留言图片和站点图标最终
都要交给 <img> / CSS 呈现。SVG 会被 /media 强制按附件下载；TIFF、HEIC 等
虽以 image/* 命名，主流浏览器却不显示，选中后只会得到裂图。统一在这里
判断，避免每个入口各写一套（曾出现相册/广告接受 HEIC、封面只排除 SVG 的漂移）。
"""
from pathlib import Path
from typing import Optional

# 只列出浏览器 <img> 能稳定显示的位图格式；不含 SVG / TIFF / HEIC。
DISPLAY_IMAGE_MIMES = frozenset({
    "image/png",
    "image/apng",
    "image/jpeg",
    "image/jpg",
    "image/pjpeg",
    "image/x-png",
    "image/gif",
    "image/webp",
    "image/avif",
    "image/bmp",
    "image/x-ms-bmp",
    "image/x-icon",
    "image/vnd.microsoft.icon",
    "image/ico",
})

# 给 SQL 用的固定白名单（值全部来自上面的常量，不含用户输入）。
DISPLAY_IMAGE_MIMES_SQL = "(" + ",".join(f"'{m}'" for m in sorted(DISPLAY_IMAGE_MIMES)) + ")"


def normalize_mime(raw) -> str:
    return str(raw or "").split(";", 1)[0].strip().lower()


def is_display_image_mime(raw) -> bool:
    return normalize_mime(raw) in DISPLAY_IMAGE_MIMES


def image_signature_matches(path: Path, raw_mime) -> bool:
    """Check the claimed display-image MIME against its container signature.

    Upload Content-Type is controlled by the client. A forged ``image/png`` label on
    HTML must not turn an active document into a publicly inline ``/media`` resource.
    This lightweight check does not fully decode the image; thumbnail decoding keeps
    its separate byte/pixel limits.
    """
    mime = normalize_mime(raw_mime)
    try:
        with Path(path).open("rb") as stream:
            head = stream.read(64)
    except OSError:
        return False
    if mime in {"image/png", "image/apng", "image/x-png"}:
        return head.startswith(bytes.fromhex("89504e470d0a1a0a"))
    if mime in {"image/jpeg", "image/jpg", "image/pjpeg"}:
        return head.startswith(bytes.fromhex("ffd8ff"))
    if mime == "image/gif":
        return head.startswith((b"GIF87a", b"GIF89a"))
    if mime == "image/webp":
        return len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP"
    if mime == "image/avif":
        return len(head) >= 12 and head[4:8] == b"ftyp" and (b"avif" in head[8:] or b"avis" in head[8:])
    if mime in {"image/bmp", "image/x-ms-bmp"}:
        return head.startswith(b"BM")
    if mime in {"image/x-icon", "image/vnd.microsoft.icon", "image/ico"}:
        return head.startswith(bytes.fromhex("00000100"))
    return False


def display_image_url_ok(url: str, lookup) -> bool:
    """``/media/<id>`` 引用必须是可显示图片；其它 URL 交给调用方原有校验。

    ``lookup`` 接收媒体 id 并返回数据库 mime（找不到时返回 None），由调用方
    复用已有的数据库连接，避免这里再开一次连接。
    """
    value = str(url or "").strip()
    if not value.startswith("/media/"):
        return True
    tail = value[len("/media/"):].split("?", 1)[0].split("#", 1)[0]
    try:
        media_id = int(tail)
    except (TypeError, ValueError):
        return False
    # 超大整数直接绑给 SQLite 会 OverflowError（变成 500）；按不存在处理。
    if not 1 <= media_id <= 2**63 - 1:
        return False
    mime: Optional[str] = lookup(media_id)
    return bool(mime and is_display_image_mime(mime))
