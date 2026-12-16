"""Shared test fixtures isolating MYBLOG_HOME and resetting DB/caches per test."""
from __future__ import annotations

import atexit
import base64
import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import Optional

import pytest

# Must be set before importing any `app.*` module because `app.config` captures
# paths from `MYBLOG_HOME` at import time.
_TEST_HOME = Path(tempfile.mkdtemp(prefix="myblog-pytest-")).resolve()
os.environ["MYBLOG_HOME"] = str(_TEST_HOME)
os.environ.setdefault("MYBLOG_DEV", "1")
atexit.register(lambda: shutil.rmtree(_TEST_HOME, ignore_errors=True))

from fastapi.testclient import TestClient

from app import (
    admin_core,
    common,
    config,
    cors,
    db,
    main,
    public,
    security,
    site_config,
)

# Valid 1x1 transparent PNG (67 bytes).
TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
)

# Pre-hashed password ("AdminPass123!") so tests stay fast without running
# 210k PBKDF2 rounds repeatedly.
_ADMIN_PW_HASH: Optional[str] = None


def fast_pw_hash() -> str:
    global _ADMIN_PW_HASH
    if _ADMIN_PW_HASH is None:
        _ADMIN_PW_HASH = security.hash_password("AdminPass123!")
    return _ADMIN_PW_HASH


_TABLES_TO_CLEAR = (
    "admin_login_log",
    "sessions",
    "passkey_challenges",
    "passkey_credentials",
    "admin_users",
    "album_photos",
    "albums",
    "comment_quota",
    "comments",
    "counters",
    "friend_links",
    "geo_daily",
    "ip_blocks",
    "media_parts",
    "media",
    "post_tags",
    "posts",
    "rate_limits",
    "settings",
    "stats_daily",
    "visit_activity",
    "visit_geo",
    "visit_log",
)


def write_runtime_config(**overrides) -> None:
    cfg = {
        "blog_host": "",
        "admin_host": "",
        "app_port": 8080,
        "https": False,
        "telegram_bot_token": "",
        "telegram_chat_id": "",
        "setup_token": "",
    }
    cfg.update(overrides)
    config.CONFIG_FILE.write_text(json.dumps(cfg), encoding="utf-8")
    # Force reload regardless of filesystem mtime granularity.
    with config._config_lock:
        config._config_mtime = -1.0
    config.refresh()
    cors.invalidate_cache()


def reset_state() -> None:
    db.init_db()
    with db.connect() as conn:
        for table in _TABLES_TO_CLEAR:
            conn.execute(f"DELETE FROM {table}")
        conn.execute(
            "INSERT OR IGNORE INTO albums(id, name, description, sort_order, created_at) "
            "VALUES (1, '默认相册', '', 0, ?)",
            (security.iso_now(),),
        )
        conn.execute("INSERT INTO posts_fts(posts_fts) VALUES('rebuild')")
        conn.commit()

    # Clear local media / thumbnails / caches / backups / site_config.
    for sub in (config.LOCAL_MEDIA_DIR, config.PROXY_CACHE_DIR, config.DATA_DIR / "thumbs", config.DATA_DIR / "backups"):
        if sub.exists():
            shutil.rmtree(sub, ignore_errors=True)
        sub.mkdir(parents=True, exist_ok=True)
    if site_config.STATE_FILE.exists():
        site_config.STATE_FILE.unlink()
    if site_config.REQUEST_FILE.exists():
        site_config.REQUEST_FILE.unlink()

    # Reset in-memory queues and caches.
    with main._visit_queue_lock:
        main._visit_queue.clear()
        main._visit_flush_inflight = False
        main._visit_flush_backoff_until = 0.0
    main._risk_cache.update({"ts": 0.0, "ver": -1, "cfg": None})
    if hasattr(main, "_home_html_cache"):
        main._home_html_cache["ts"] = 0.0
        main._home_html_cache["html"] = ""
    public._VIEWED._items.clear() if hasattr(public._VIEWED, "_items") else None
    common.invalidate_settings_cache()
    cors.invalidate_cache()
    security.invalidate_blocklist()
    write_runtime_config()


def create_user_session(
    username: str = "admin",
    role: str = "admin",
    *,
    disabled: int = 0,
    ip: str = "198.51.100.1",
    ua: str = "pytest-agent",
    mark_setup_done: bool = True,
) -> tuple[int, str]:
    with db.connect() as conn:
        cur = conn.execute(
            "INSERT INTO admin_users(username, password_hash, role, disabled, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (username, fast_pw_hash(), role, disabled, security.iso_now()),
        )
        uid = int(cur.lastrowid)
        token, _ = common.make_session(conn, uid, ua, ip=ip)
        if mark_setup_done:
            conn.execute(
                "INSERT INTO settings(key, value, updated_at) VALUES ('setup_done', '1', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = '1', updated_at = excluded.updated_at",
                (security.iso_now(),),
            )
        conn.commit()
    common.invalidate_settings_cache()
    return uid, token


def set_setting(key: str, value: str) -> None:
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO settings(key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (key, value, security.iso_now()),
        )
        conn.commit()
    common.invalidate_settings_cache()


@pytest.fixture(scope="session")
def test_app():
    return main.app


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.setattr(admin_core, "DEV_MODE", True)
    monkeypatch.setattr(config, "DEV_MODE", True)
    monkeypatch.setattr(common, "DEV_MODE", True)
    reset_state()
    yield


@pytest.fixture
def make_client(test_app):
    created: list[TestClient] = []

    def _factory(
        *,
        base_url: str = "http://blog.example.com",
        client: tuple[str, int] = ("127.0.0.1", 50000),
        raise_server_exceptions: bool = True,
    ) -> TestClient:
        tc = TestClient(
            test_app,
            base_url=base_url,
            client=client,
            raise_server_exceptions=raise_server_exceptions,
        )
        created.append(tc)
        return tc

    yield _factory
    for tc in created:
        tc.close()


@pytest.fixture
def client(make_client):
    return make_client()


@pytest.fixture
def tiny_png() -> bytes:
    return TINY_PNG
