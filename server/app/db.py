"""SQLite 数据层：schema、FTS 全文搜索、通用查询助手（全部参数化，杜绝注入）"""
from typing import Optional
import sqlite3
import threading
from pathlib import Path

from .config import DATA_DIR

DB_PATH = DATA_DIR / "blog.db"
_lock = threading.RLock()


class _ClosingConnection(sqlite3.Connection):
    """with db.connect() as conn: 结束时顺手把连接关掉。

    sqlite3 自带的上下文管理器只提交/回滚、不关连接，短连接场景下页面缓存、
    WAL 映射会一直占着内存——小内存 VPS 上跑一会儿 RSS 就能涨到几百 MB。
    """

    def __exit__(self, exc_type, exc, tb):
        try:
            if exc_type is None:
                self.commit()
            else:
                self.rollback()
        finally:
            self.close()
        return False


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=15, factory=_ClosingConnection)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=10000")
    # 小内存 / 小磁盘 VPS 的稳妥配置：页缓存 8MB、临时表放内存、只读映射按需增长
    conn.execute("PRAGMA cache_size=-8000")
    conn.execute("PRAGMA temp_store=MEMORY")
    conn.execute("PRAGMA mmap_size=33554432")
    conn.execute("PRAGMA wal_autocheckpoint=512")
    return conn


SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL DEFAULT '',
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS admin_users (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  username TEXT NOT NULL UNIQUE COLLATE NOCASE,
  password_hash TEXT NOT NULL,
  role TEXT NOT NULL DEFAULT 'admin' CHECK(role IN ('admin','manager','editor','viewer')),
  disabled INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
  token_hash TEXT PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES admin_users(id) ON DELETE CASCADE,
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  ua TEXT NOT NULL DEFAULT '',
  ip TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_sessions_exp ON sessions(expires_at);
CREATE TABLE IF NOT EXISTS admin_login_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  username TEXT NOT NULL DEFAULT '',
  ip TEXT NOT NULL DEFAULT '',
  ok INTEGER NOT NULL DEFAULT 0,
  reason TEXT NOT NULL DEFAULT '',
  ua TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_admin_login_ts ON admin_login_log(ts);
CREATE INDEX IF NOT EXISTS idx_admin_login_user ON admin_login_log(username, ts);
CREATE TABLE IF NOT EXISTS posts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  title TEXT NOT NULL,
  slug TEXT NOT NULL UNIQUE,
  content_md TEXT NOT NULL DEFAULT '',
  excerpt TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'draft' CHECK(status IN ('draft','published')),
  cover_media_id INTEGER,
  post_css TEXT NOT NULL DEFAULT '',
  post_js TEXT NOT NULL DEFAULT '',
  view_count INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  published_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_posts_status_pub ON posts(status, published_at DESC);
CREATE INDEX IF NOT EXISTS idx_posts_updated ON posts(updated_at DESC);
-- 列表 / 搜索都按「发布时间（没有就创建时间）」倒序；表达式索引让排序不再全表扫
CREATE INDEX IF NOT EXISTS idx_posts_order ON posts(COALESCE(published_at, created_at) DESC);
CREATE INDEX IF NOT EXISTS idx_posts_status_order ON posts(status, COALESCE(published_at, created_at) DESC);
CREATE TABLE IF NOT EXISTS media (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  filename TEXT NOT NULL DEFAULT 'file',
  mime TEXT NOT NULL DEFAULT 'application/octet-stream',
  size INTEGER NOT NULL DEFAULT 0,
  storage TEXT NOT NULL DEFAULT 'local' CHECK(storage IN ('telegram','local')),
  tg_file_id TEXT,
  tg_file_unique_id TEXT,
  tg_message_id INTEGER,
  local_path TEXT,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_media_created ON media(created_at DESC);
CREATE TABLE IF NOT EXISTS visit_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  day TEXT NOT NULL,
  ip_raw TEXT NOT NULL,
  ip_mask TEXT NOT NULL,
  ip_tag TEXT NOT NULL DEFAULT '',
  ua TEXT NOT NULL DEFAULT '',
  path TEXT NOT NULL DEFAULT '',
  score INTEGER NOT NULL DEFAULT 0,
  malicious INTEGER NOT NULL DEFAULT 0,
  reasons TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_visit_ts ON visit_log(ts);
CREATE INDEX IF NOT EXISTS idx_visit_mal ON visit_log(malicious, ts);
CREATE INDEX IF NOT EXISTS idx_visit_day ON visit_log(day);
CREATE TABLE IF NOT EXISTS visit_geo (
  ip_raw TEXT PRIMARY KEY,
  country_code TEXT NOT NULL DEFAULT '??',
  resolved_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS geo_daily (
  day TEXT NOT NULL,
  country_code TEXT NOT NULL,
  requests INTEGER NOT NULL DEFAULT 0,
  malicious INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (day, country_code)
);
CREATE TABLE IF NOT EXISTS ip_blocks (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  cidr TEXT NOT NULL UNIQUE,
  reason TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  created_by TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS counters (
  key TEXT PRIMARY KEY,
  value INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS stats_daily (
  day TEXT PRIMARY KEY,
  visits INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS passkey_credentials (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES admin_users(id) ON DELETE CASCADE,
  credential_id TEXT NOT NULL UNIQUE,
  public_key BLOB NOT NULL,
  sign_count INTEGER NOT NULL DEFAULT 0,
  transports TEXT NOT NULL DEFAULT '[]',
  label TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  last_used_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_passkey_user ON passkey_credentials(user_id);
CREATE TABLE IF NOT EXISTS passkey_challenges (
  challenge TEXT PRIMARY KEY,
  purpose TEXT NOT NULL,
  user_id INTEGER,
  expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS media_parts (
  media_id INTEGER NOT NULL REFERENCES media(id) ON DELETE CASCADE,
  seq INTEGER NOT NULL,
  tg_file_id TEXT NOT NULL,
  tg_file_unique_id TEXT,
  size INTEGER NOT NULL DEFAULT 0,
  message_id INTEGER,
  PRIMARY KEY (media_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_media_parts_media ON media_parts(media_id);
"""

FTS_TRIGRAM = "CREATE VIRTUAL TABLE IF NOT EXISTS posts_fts USING fts5(title, excerpt, content_md, tokenize='trigram')"
FTS_UNICODE = "CREATE VIRTUAL TABLE IF NOT EXISTS posts_fts USING fts5(title, excerpt, content_md, tokenize='unicode61')"
FTS_PLAIN = "CREATE VIRTUAL TABLE IF NOT EXISTS posts_fts USING fts5(title, excerpt, content_md)"

_fts_mode = "none"  # trigram | unicode61 | plain | none


def fts_mode() -> str:
    return _fts_mode


def _migrate_media_message_ids(conn) -> None:
    """老库升级：media/tg_message_id、media_parts/message_id（用于迁移成功后删除 TG 消息）。"""
    def cols(table: str) -> set:
        return {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if "media" in {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}:
        if "tg_message_id" not in cols("media"):
            conn.execute("ALTER TABLE media ADD COLUMN tg_message_id INTEGER")
        if "message_id" not in cols("media_parts"):
            conn.execute("ALTER TABLE media_parts ADD COLUMN message_id INTEGER")


def _migrate_post_custom(conn) -> None:
    """老库升级：每篇文章的自定义 CSS / JS（仅管理员可写 JS）。"""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(posts)").fetchall()}
    if "post_css" not in cols:
        conn.execute("ALTER TABLE posts ADD COLUMN post_css TEXT NOT NULL DEFAULT ''")
    if "post_js" not in cols:
        conn.execute("ALTER TABLE posts ADD COLUMN post_js TEXT NOT NULL DEFAULT ''")


def _migrate_admin_roles(conn) -> None:
    """老库升级：admin_users.role 的 CHECK 只允许 admin/editor，需要放宽到四级角色。

    SQLite 改不了 CHECK，只能重建表；sessions / passkey_credentials 有外键引用，
    重建期间先把外键关掉，拷完数据再打开（id 原样保留，外键关系不丢）。
    """
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='admin_users'").fetchone()
    if row and "'manager'" not in (row["sql"] or ""):
        conn.execute("PRAGMA foreign_keys=OFF")
        try:
            conn.executescript("""
                ALTER TABLE admin_users RENAME TO admin_users_old;
                CREATE TABLE admin_users (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  username TEXT NOT NULL UNIQUE COLLATE NOCASE,
                  password_hash TEXT NOT NULL,
                  role TEXT NOT NULL DEFAULT 'admin' CHECK(role IN ('admin','manager','editor','viewer')),
                  disabled INTEGER NOT NULL DEFAULT 0,
                  created_at TEXT NOT NULL
                );
                INSERT INTO admin_users(id, username, password_hash, role, disabled, created_at)
                  SELECT id, username, password_hash, role, disabled, created_at FROM admin_users_old;
                DROP TABLE admin_users_old;
            """)
        finally:
            conn.execute("PRAGMA foreign_keys=ON")
    # sessions.ip（记录登录来源，安全页展示 + 下线设备）
    cols = {r[1] for r in conn.execute("PRAGMA table_info(sessions)").fetchall()}
    if cols and "ip" not in cols:
        conn.execute("ALTER TABLE sessions ADD COLUMN ip TEXT NOT NULL DEFAULT ''")


def init_db() -> None:
    global _fts_mode
    with _lock, connect() as conn:
        conn.executescript(SCHEMA)
        _migrate_admin_roles(conn)
        _migrate_media_message_ids(conn)
        _migrate_post_custom(conn)
        for mode, ddl in (("trigram", FTS_TRIGRAM), ("unicode61", FTS_UNICODE), ("plain", FTS_PLAIN)):
            try:
                conn.execute(ddl)
                _fts_mode = mode
                break
            except sqlite3.OperationalError:
                continue
        else:
            _fts_mode = "none"
        # 确保计数器存在
        for k in ("total_visits",):
            conn.execute("INSERT OR IGNORE INTO counters(key, value) VALUES (?, 0)", (k,))


def fts_sync(conn, post_id: int, title: str, excerpt: str, content_md: str) -> None:
    if _fts_mode == "none":
        return
    conn.execute("DELETE FROM posts_fts WHERE rowid = ?", (post_id,))
    conn.execute(
        "INSERT INTO posts_fts(rowid, title, excerpt, content_md) VALUES (?, ?, ?, ?)",
        (post_id, title, excerpt, content_md),
    )


def fts_remove(conn, post_id: int) -> None:
    if _fts_mode == "none":
        return
    conn.execute("DELETE FROM posts_fts WHERE rowid = ?", (post_id,))


def fts_search(conn, query: str, only_published: bool, status: Optional[str],
               limit: int, offset: int):
    """返回 (rows, total)。中文用 trigram 子串匹配；短词回退 LIKE。"""
    q = (query or "").strip()[:100]
    base_from = "FROM posts p"
    where = []
    params: list = []
    if status:
        where.append("p.status = ?")
        params.append(status)
    if only_published:
        where.append("p.status = 'published'")

    if q:
        use_fts = _fts_mode != "none" and len(q) >= 3
        if use_fts:
            safe = q.replace('"', '""')
            where.append("p.id IN (SELECT rowid FROM posts_fts WHERE posts_fts MATCH ?)")
            params.append(f'"{safe}"')
        else:
            # 短词（1–2 个字）走 LIKE：把 % 和 _ 转义掉，避免用户输入当成通配符全表扫
            like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            where.append("(p.title LIKE ? ESCAPE '\\' OR p.content_md LIKE ? ESCAPE '\\' OR p.excerpt LIKE ? ESCAPE '\\')")
            params.extend([like, like, like])

    where_sql = (" WHERE " + " AND ".join(where)) if where else ""
    total = conn.execute(f"SELECT COUNT(*) {base_from}{where_sql}", params).fetchone()[0]
    # 列表只需要摘要字段：正文可能几十 KB，一页拉 20 篇就是上 MB 的无谓内存与 IO
    try:
        rows = conn.execute(
            "SELECT p.id, p.title, p.slug, p.excerpt, p.status, p.cover_media_id, p.view_count, "
            "p.created_at, p.updated_at, p.published_at, length(p.content_md) AS content_len "
            f"{base_from}{where_sql} ORDER BY COALESCE(p.published_at, p.created_at) DESC LIMIT ? OFFSET ?",
            params + [limit, offset],
        ).fetchall()
    except sqlite3.OperationalError:
        # FTS 查询串里带了奇怪符号时，退回安全的 LIKE 查询，不让搜索直接 500
        like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        fallback_where = where_sql
        fallback_params = params
        if q and use_fts:
            fallback_where = (" WHERE " + " AND ".join([w for w in where if "posts_fts" not in w]))
            fallback_params = params[:-1]
            glue = " AND " if fallback_where else " WHERE "
            fallback_where += f"{glue}(p.title LIKE ? ESCAPE '\\' OR p.content_md LIKE ? ESCAPE '\\' OR p.excerpt LIKE ? ESCAPE '\\')"
            fallback_params = fallback_params + [like, like, like]
        total = conn.execute(f"SELECT COUNT(*) {base_from}{fallback_where}", fallback_params).fetchone()[0]
        rows = conn.execute(
            "SELECT p.id, p.title, p.slug, p.excerpt, p.status, p.cover_media_id, p.view_count, "
            "p.created_at, p.updated_at, p.published_at, length(p.content_md) AS content_len "
            f"{base_from}{fallback_where} ORDER BY COALESCE(p.published_at, p.created_at) DESC LIMIT ? OFFSET ?",
            fallback_params + [limit, offset],
        ).fetchall()
    return rows, total


def prune_visit_log(days: int = 2) -> int:
    """删除超过 N 天的访问明细（48h 隐私策略），聚合数据已落到 counters/stats_daily。"""
    with _lock, connect() as conn:
        cur = conn.execute("DELETE FROM visit_log WHERE ts < datetime('now', ?)", (f"-{days} days",))
        conn.commit()
        return cur.rowcount


def bump_daily_counter(conn, day: str, visits: int = 1) -> None:
    conn.execute(
        "INSERT INTO stats_daily(day, visits) VALUES (?, ?) "
        "ON CONFLICT(day) DO UPDATE SET visits = visits + ?",
        (day, visits, visits),
    )
    conn.execute(
        "INSERT INTO counters(key, value) VALUES ('total_visits', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = value + ?",
        (visits, visits),
    )
