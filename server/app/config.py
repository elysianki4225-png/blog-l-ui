"""全局配置：路径、config.json、密钥"""
import json
import os
import secrets
import tempfile
import threading
from pathlib import Path
from typing import Optional

# MYBLOG_HOME = 安装根目录（默认 = 仓库根目录 / /opt/myblog）
HOME = Path(os.environ.get("MYBLOG_HOME", Path(__file__).resolve().parent.parent)).resolve()
DATA_DIR = HOME / "data"
PROXY_CACHE_DIR = DATA_DIR / "proxycache"
LOCAL_MEDIA_DIR = DATA_DIR / "localmedia"
CONFIG_FILE = HOME / "config.json"
SECRET_FILE = DATA_DIR / "secret_key"

for d in (DATA_DIR, PROXY_CACHE_DIR, LOCAL_MEDIA_DIR):
    d.mkdir(parents=True, exist_ok=True)


def safe_local_media_path(raw: str) -> Optional[Path]:
    """把数据库里的 local_path 解析为本地媒体目录内的真实文件。

    数据库内容可能来自备份导入，不能直接拿 ``local_path`` 去 open/删除：
    否则一个被篡改的备份（或历史脏数据）能把 ``/etc/passwd`` 之类任意文件
    通过 ``/media/<id>`` 暴露出去。解析后必须仍在 LOCAL_MEDIA_DIR 内，
    且确实是普通文件；否则返回 None，由调用方按「文件缺失」处理。
    """
    try:
        root = LOCAL_MEDIA_DIR.resolve()
        path = Path(str(raw or "")).resolve()
    except (OSError, ValueError):
        return None
    if path == root or root not in path.parents:
        return None
    try:
        if not path.is_file():
            return None
    except OSError:
        return None
    return path


def load_config() -> dict:
    cfg = {
        "blog_host": "",
        "admin_host": "",
        "app_port": 8080,
        "https": True,
        "telegram_bot_token": "",
        "telegram_chat_id": "",
        # First-install capability: shown once by install.sh, never exposed by status.
        "setup_token": "",
    }
    try:
        if CONFIG_FILE.exists():
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                cfg.update({k: data[k] for k in cfg if k in data})
    except Exception:
        pass
    # 环境变量可覆盖
    for key, env in (("blog_host", "MYBLOG_BLOG_HOST"), ("admin_host", "MYBLOG_ADMIN_HOST"),
                     ("app_port", "MYBLOG_APP_PORT"),
                     ("telegram_bot_token", "MYBLOG_TG_TOKEN"), ("telegram_chat_id", "MYBLOG_TG_CHAT_ID")):
        if os.environ.get(env):
            cfg[key] = os.environ[env]
    try:
        port = int(cfg.get("app_port") or 8080)
    except (TypeError, ValueError):
        port = 8080
    # 端口 0 / 负数 / 超过 65535 都不能 bind；坏配置回退默认，避免服务直接起不来
    cfg["app_port"] = port if 1 <= port <= 65535 else 8080
    if os.environ.get("MYBLOG_HTTPS") == "0":
        cfg["https"] = False
    return cfg


CONFIG = load_config()
DEV_MODE = os.environ.get("MYBLOG_DEV") == "1"
_config_mtime = 0
_config_lock = threading.Lock()


def refresh() -> dict:
    """后台改完域名后 root 助手只改 config.json，不重启进程；这里按 mtime 热加载。

    直接原地更新 CONFIG，这样所有 ``from .config import CONFIG`` 的模块都能看到新值。
    """
    global _config_mtime
    try:
        mtime = CONFIG_FILE.stat().st_mtime_ns
    except FileNotFoundError:
        # 配置文件被删掉（例如开发环境手动清理）时回到 load_config 的默认值，
        # 否则进程会一直保留旧域名，直到重启
        mtime = 0
    except OSError:
        return CONFIG
    changed = False
    with _config_lock:
        if mtime != _config_mtime:
            fresh = load_config()
            for key in list(CONFIG):
                if key not in fresh:
                    CONFIG.pop(key, None)
            CONFIG.update(fresh)
            _config_mtime = mtime
            changed = True
    if changed:
        # 域名 / HTTPS 可能变了；CORS 的同源缓存里存着旧 host，必须一起失效
        try:
            from . import cors
            cors.invalidate_cache()
        except Exception:
            pass
    return CONFIG


_secret_key_cache: Optional[str] = None
_secret_key_lock = threading.Lock()


def get_secret_key() -> str:
    """读取/生成实例密钥（用于 ip_tag、Turnstile Cookie 签名），0600 权限。

    文件不存在、为空、或上次写了一半（长度太短）时必须重新生成；否则空字符串
    会变成 HMAC 的密钥，ip_tag 可预测、Turnstile 通过凭据也能被伪造。
    写入用临时文件 + os.replace，避免断电/强杀留下空文件。
    """
    global _secret_key_cache
    if _secret_key_cache:
        return _secret_key_cache
    with _secret_key_lock:
        if _secret_key_cache:
            return _secret_key_cache
        try:
            current = SECRET_FILE.read_text(encoding="utf-8").strip()
        except (OSError, ValueError):
            current = ""
        # 旧版本理论上可能生成长度较短的密钥；只有明显是空/损坏时才更换，
        # 避免每次重启都把已有的通过 Cookie 和当日 ip_tag 全部作废。
        if len(current) >= 16:
            _secret_key_cache = current
            return current

        key = secrets.token_urlsafe(48)
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(prefix=".secret_key.", dir=str(DATA_DIR))
            tmp = Path(tmp_name)
            try:
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(key)
                    fh.flush()
                    os.fsync(fh.fileno())
                try:
                    # 优先原子硬链接创建：多 worker 冷启动同时生成密钥时，只有一个会落盘，
                    # 其余 worker 读取先落盘的那一份，避免各进程持有不同签名密钥。
                    os.link(tmp, SECRET_FILE)
                except FileExistsError:
                    try:
                        existing = SECRET_FILE.read_text(encoding="utf-8").strip()
                    except (OSError, ValueError):
                        existing = ""
                    if len(existing) >= 16:
                        key = existing
                    else:
                        os.replace(tmp, SECRET_FILE)
                except OSError:
                    # 少数文件系统不支持硬链接，退回原子替换。
                    os.replace(tmp, SECRET_FILE)
                try:
                    os.chmod(SECRET_FILE, 0o600)
                except OSError:
                    pass
            finally:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
        except OSError:
            # 磁盘只读 / 权限异常：本次进程内仍使用同一个随机密钥，至少不要退化成空密钥。
            pass
        _secret_key_cache = key
        return key
