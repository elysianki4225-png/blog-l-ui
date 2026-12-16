"""媒体缩略图：把大图压成小 JPEG，后台媒体库不再一次下载原图。

上传时源文件还在临时目录里，因此本地盘和 Telegram 存储都能顺手生成一份；
历史数据没有 id 缓存时，本地图片再按文件路径补生成（Telegram 老文件回退原图）。
"""
from __future__ import annotations

import hashlib
import os
import tempfile
import threading
from pathlib import Path
from typing import Optional

from .config import DATA_DIR

THUMB_DIR = DATA_DIR / "thumbcache"
THUMB_MAX_SIDE = 480
# 超过这个大小的源文件不再尝试解码，避免一张超大 TIFF/PNG 把内存打满。
MAX_SOURCE_BYTES = 64 * 1024 * 1024
# 压缩文件很小、解压后却可能是几亿像素的 PNG；在解码前按头信息拦一下。
# 20MP 兼容常见手机/相机照片，同时把 RGB/RGBA 解码峰值控制在低百 MiB 范围；
# 配合最多两个并发解码，避免 60MP 图像在小型 VPS 上一次占用数百 MiB。
MAX_SOURCE_PIXELS = 20_000_000
# 媒体库一打开可能并发请求十几张缩略图；限住真正解码的数量，避免小内存 VPS 被
# Pillow 同时解几张 4K 图打爆。未拿到锁的请求会等缓存，而不是重复解码。
_generate_lock = threading.BoundedSemaphore(2)


def ensure_dir() -> None:
    try:
        THUMB_DIR.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass


def _ready(path: Path) -> bool:
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def _cache_path(path: Path) -> Optional[Path]:
    try:
        st = path.stat()
    except OSError:
        return None
    if not st.st_size or st.st_size > MAX_SOURCE_BYTES:
        return None
    key = hashlib.sha1(
        f"{path}\0{st.st_mtime_ns}\0{st.st_size}\0{THUMB_MAX_SIDE}".encode("utf-8"),
        usedforsecurity=False,
    ).hexdigest()[:24]
    return THUMB_DIR / f"{key}.jpg"


def _encode(src: Path, dst: Path) -> bool:
    try:
        if src.stat().st_size > MAX_SOURCE_BYTES:
            return False
    except OSError:
        return False
    try:
        from PIL import Image, ImageOps
    except Exception:
        return False
    try:
        with Image.open(src) as im:
            if im.width * im.height > MAX_SOURCE_PIXELS:
                return False
            work = ImageOps.exif_transpose(im)
            work.thumbnail((THUMB_MAX_SIDE, THUMB_MAX_SIDE), Image.Resampling.LANCZOS)
            # 透明 PNG 转 JPEG 时铺一层接近纸张的底色，避免透明区域变黑。
            if work.mode in ("RGBA", "LA") or (work.mode == "P" and "transparency" in work.info):
                rgba = work.convert("RGBA")
                bg = Image.new("RGB", rgba.size, (250, 249, 246))
                bg.paste(rgba, mask=rgba.getchannel("A"))
                out_im = bg
            else:
                out_im = work.convert("RGB")
            ensure_dir()
            tmp_name = ""
            try:
                fd, tmp_name = tempfile.mkstemp(prefix="thumb-", suffix=".jpg", dir=str(THUMB_DIR))
                os.close(fd)
                out_im.save(tmp_name, "JPEG", quality=82, optimize=True, progressive=True)
                os.replace(tmp_name, dst)
                return True
            finally:
                if tmp_name:
                    try:
                        os.unlink(tmp_name)
                    except OSError:
                        pass
    except Exception:
        return False


def _media_path(media_id: int, stamp: str = "") -> Path:
    # stamp 用文件大小/创建时间/类型做指纹：备份导入后同一个 id 换了文件时，
    # 旧缩略图不会继续冒充新文件。
    key = hashlib.sha1(str(stamp or "").encode("utf-8"), usedforsecurity=False).hexdigest()[:10]
    return THUMB_DIR / f"media-{int(media_id)}-{key}.jpg"


def for_media(media_id: int, stamp: str = "") -> Optional[Path]:
    """上传时按媒体 id 缓存的缩略图（本地和 Telegram 都适用）。"""
    dst = _media_path(media_id, stamp)
    try:
        if dst.is_file() and dst.stat().st_size > 0:
            return dst
    except OSError:
        pass
    return None


def save_for_media(src: Path, media_id: int, stamp: str = "") -> Optional[Path]:
    """上传时生成 id 缓存；失败时返回 None，不影响文件本身保存。"""
    dst = _media_path(media_id, stamp)
    with _generate_lock:
        try:
            if dst.is_file() and dst.stat().st_size > 0:
                return dst
        except OSError:
            pass
        if _encode(Path(src), dst):
            return dst
    return None


def drop_for_media(media_id: int) -> None:
    try:
        for pattern in (f"media-{int(media_id)}-*.jpg", f"media-{int(media_id)}.jpg"):
            for old in THUMB_DIR.glob(pattern):
                old.unlink(missing_ok=True)
    except OSError:
        pass


def for_local(path: Path) -> Optional[Path]:
    """返回本地图片的缩略图路径；无法生成时返回 None，由调用方回退原图。"""
    path = Path(path)
    dst = _cache_path(path)
    if dst is None:
        return None
    if _ready(dst):
        return dst
    with _generate_lock:
        # 等锁期间可能已被另一个请求生成好
        if _ready(dst):
            return dst
        if _encode(path, dst):
            return dst
    return None
