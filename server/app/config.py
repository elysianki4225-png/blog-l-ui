"""全局配置：路径、config.json、密钥"""
import json
import os
import secrets
import threading
from pathlib import Path

# MYBLOG_HOME = 安装根目录（默认 = 仓库根目录 / /opt/myblog）
HOME = Path(os.environ.get("MYBLOG_HOME", Path(__file__).resolve().parent.parent)).resolve()
DATA_DIR = HOME / "data"
PROXY_CACHE_DIR = DATA_DIR / "proxycache"
LOCAL_MEDIA_DIR = DATA_DIR / "localmedia"
CONFIG_FILE = HOME / "config.json"
SECRET_FILE = DATA_DIR / "secret_key"

for d in (DATA_DIR, PROXY_CACHE_DIR, LOCAL_MEDIA_DIR):
    d.mkdir(parents=True, exist_ok=True)


def load_config() -> dict:
    cfg = {
        "blog_host": "",
        "admin_host": "",
        "app_port": 8080,
        "https": True,
        "telegram_bot_token": "",
        "telegram_chat_id": "",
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
        cfg["app_port"] = int(cfg.get("app_port") or 8080)
    except (TypeError, ValueError):
        cfg["app_port"] = 8080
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
    if mtime != _config_mtime:
        fresh = load_config()
        with _config_lock:
            for key in list(CONFIG):
                if key not in fresh:
                    CONFIG.pop(key, None)
            CONFIG.update(fresh)
        _config_mtime = mtime
        # 域名 / HTTPS 可能变了；CORS 的同源缓存里存着旧 host，必须一起失效
        try:
            from . import cors
            cors.invalidate_cache()
        except Exception:
            pass
    return CONFIG


def get_secret_key() -> str:
    """读取/生成实例密钥（用于 ip_tag 等 HMAC），自动持久化，0600 权限。"""
    if SECRET_FILE.exists():
        return SECRET_FILE.read_text(encoding="utf-8").strip()
    key = secrets.token_urlsafe(48)
    SECRET_FILE.write_text(key, encoding="utf-8")
    try:
        os.chmod(SECRET_FILE, 0o600)
    except OSError:
        pass
    return key
