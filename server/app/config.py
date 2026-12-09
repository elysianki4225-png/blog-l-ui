"""全局配置：路径、config.json、密钥"""
import json
import os
import secrets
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
                     ("telegram_bot_token", "MYBLOG_TG_TOKEN"), ("telegram_chat_id", "MYBLOG_TG_CHAT_ID")):
        if os.environ.get(env):
            cfg[key] = os.environ[env]
    return cfg


CONFIG = load_config()
DEV_MODE = os.environ.get("MYBLOG_DEV") == "1"
if os.environ.get("MYBLOG_HTTPS") == "0":
    CONFIG["https"] = False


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
