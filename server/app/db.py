"""SQLite 数据层：schema、FTS 全文搜索、通用查询助手（全部参数化，杜绝注入）"""
from typing import Optional
import sqlite3
import threading

from .config import DATA_DIR

DB_PATH = DATA_DIR / "blog.db"
_lock = threading.RLock()


# 连接池：每条线程复用同一个连接，避免每条请求都开/关连接并重复执行 11 条 PRAGMA。
# 单进程部署下，事件循环线程只会有 1 条常驻连接（所有同步 DB 调用都在这条线程上
# 串行执行，不会并发使用同一条连接）；to_thread 落到的工作线程各自有自己的连接。
# 这样首页请求的连接数从 ~6 降到 0（热身后），同时 SQLite 页缓存 / mmap 只占一份，
# 不会随并发请求数线性膨胀。
_local = threading.local()


class _PooledConnection(sqlite3.Connection):
    """with db.connect() as conn: 结束时提交/回滚，但**不关闭**——连接回到线程本地池复用。"""

    def __enter__(self):
        if getattr(self, "_pooled", True):
            _local.active_contexts = getattr(_local, "active_contexts", 0) + 1
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            if exc_type is None:
                try:
                    self.commit()
                except BaseException:
                    try:
                        self.rollback()
                    except BaseException:
                        self.close()
                    raise
            else:
                try:
                    self.rollback()
                except BaseException:
                    self.close()
        finally:
            if getattr(self, "_pooled", True):
                _local.active_contexts = max(0, getattr(_local, "active_contexts", 1) - 1)
            else:
                self.close()
        return False

    def close(self):
        # 兼容少数显式 close 的导出路径：真正关闭时同步清掉线程池引用，
        # 下次 connect() 会自动创建新连接，而不是返回已关闭连接。
        try:
            super().close()
        finally:
            if getattr(_local, "conn", None) is self:
                del _local.conn


def _new_connection(pooled: bool = True) -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=15, factory=_PooledConnection)
    conn._pooled = pooled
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


def connect() -> sqlite3.Connection:
    """返回当前线程复用的 SQLite 连接；嵌套调用分配临时连接保持旧隔离语义。"""
    # 旧版 connect() 每次都提供独立连接。外层连接处于 with 块时，内层
    # conn = db.connect() 不能复用同一事务，否则内层 commit/rollback 会改写外层行为。
    if getattr(_local, "active_contexts", 0):
        return _new_connection(pooled=False)
    conn = getattr(_local, "conn", None)
    if conn is None:
        conn = _new_connection()
        _local.conn = conn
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
-- 跨进程固定窗口限流（登录 / 留言 / Passkey begin）。
-- 单进程内存限流在 uvicorn --workers > 1 时会被按进程放大，这里用 SQLite
-- 做原子 UPSERT，保证多进程部署下仍然共享同一份计数。
CREATE TABLE IF NOT EXISTS rate_limits (
  base_key TEXT NOT NULL,
  window_seconds INTEGER NOT NULL,
  bucket INTEGER NOT NULL,
  count INTEGER NOT NULL DEFAULT 0,
  expires_at REAL NOT NULL,
  PRIMARY KEY (base_key, window_seconds, bucket)
);
CREATE INDEX IF NOT EXISTS idx_rate_limits_exp ON rate_limits(expires_at);
-- 匿名留言图片的每日字节配额（global + 每 IP），避免只按次数限流时
-- 7 × 8MB 的请求把数据盘写满。
CREATE TABLE IF NOT EXISTS comment_quota (
  scope TEXT NOT NULL,
  day TEXT NOT NULL,
  bytes INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (scope, day)
);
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
  published_at TEXT,
  pinned_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_posts_status_pub ON posts(status, published_at DESC);
CREATE INDEX IF NOT EXISTS idx_posts_updated ON posts(updated_at DESC);
-- 列表 / 搜索都按「发布时间（没有就创建时间）」倒序；表达式索引让排序不再全表扫
CREATE INDEX IF NOT EXISTS idx_posts_order ON posts(COALESCE(published_at, created_at) DESC);
CREATE INDEX IF NOT EXISTS idx_posts_status_order ON posts(status, COALESCE(published_at, created_at) DESC);
CREATE TABLE IF NOT EXISTS post_tags (
  post_id INTEGER NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
  tag TEXT NOT NULL COLLATE NOCASE,
  PRIMARY KEY (post_id, tag)
);
-- 同一个标签在不同文章里大小写不同也只算一个标签
CREATE UNIQUE INDEX IF NOT EXISTS idx_post_tags_unique ON post_tags(post_id, tag COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_post_tags_tag ON post_tags(tag COLLATE NOCASE, post_id);
CREATE TABLE IF NOT EXISTS media (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL DEFAULT 'library' CHECK(kind IN ('library','album')),
  filename TEXT NOT NULL DEFAULT 'file',
  mime TEXT NOT NULL DEFAULT 'application/octet-stream',
  size INTEGER NOT NULL DEFAULT 0,
  storage TEXT NOT NULL DEFAULT 'local' CHECK(storage IN ('telegram','local')),
  tg_file_id TEXT,
  tg_file_unique_id TEXT,
  tg_message_id INTEGER,
  local_path TEXT,
  -- 留言图片也走统一媒体管线，但用 purpose 标记出来，媒体库列表默认不展示。
  purpose TEXT NOT NULL DEFAULT 'library',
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
  fingerprint TEXT NOT NULL DEFAULT '{}',
  path TEXT NOT NULL DEFAULT '',
  score INTEGER NOT NULL DEFAULT 0,
  malicious INTEGER NOT NULL DEFAULT 0,
  reasons TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_visit_ts ON visit_log(ts);
CREATE INDEX IF NOT EXISTS idx_visit_mal ON visit_log(malicious, ts);
CREATE INDEX IF NOT EXISTS idx_visit_day ON visit_log(day);
-- 智能封禁按 IP + 时间窗口查询访客日志；没有这个索引时每个动态请求都可能全表扫。
CREATE INDEX IF NOT EXISTS idx_visit_ip_ts ON visit_log(ip_raw, ts);
CREATE TABLE IF NOT EXISTS visit_activity (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  event_id TEXT NOT NULL UNIQUE,
  ts TEXT NOT NULL,
  ip_raw TEXT NOT NULL,
  ip_mask TEXT NOT NULL,
  ip_tag TEXT NOT NULL DEFAULT '',
  path TEXT NOT NULL DEFAULT '',
  duration_seconds INTEGER NOT NULL DEFAULT 0,
  ua TEXT NOT NULL DEFAULT '',
  fingerprint TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_visit_activity_ip_id ON visit_activity(ip_raw, id DESC);
CREATE TABLE IF NOT EXISTS visit_geo (
  ip_raw TEXT PRIMARY KEY,
  country_code TEXT NOT NULL DEFAULT '??',
  is_hosting INTEGER,
  is_proxy INTEGER,
  is_mobile INTEGER,
  asn TEXT NOT NULL DEFAULT '',
  org TEXT NOT NULL DEFAULT '',
  resolved_at TEXT NOT NULL,
  details_at TEXT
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
CREATE TABLE IF NOT EXISTS friend_links (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL,
  url TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  avatar TEXT NOT NULL DEFAULT '',
  sort_order INTEGER NOT NULL DEFAULT 0,
  enabled INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_friend_links_order ON friend_links(enabled, sort_order, id);
CREATE TABLE IF NOT EXISTS albums (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  sort_order INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_albums_order ON albums(sort_order, id);
CREATE TABLE IF NOT EXISTS album_photos (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  album_id INTEGER NOT NULL REFERENCES albums(id) ON DELETE CASCADE,
  media_id INTEGER NOT NULL REFERENCES media(id) ON DELETE CASCADE,
  caption TEXT NOT NULL DEFAULT '',
  sort_order INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  UNIQUE(album_id, media_id)
);
CREATE TABLE IF NOT EXISTS comments (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL,
  email TEXT NOT NULL DEFAULT '',
  content TEXT NOT NULL,
  images TEXT NOT NULL DEFAULT '[]',
  reply TEXT NOT NULL DEFAULT '',
  visible INTEGER NOT NULL DEFAULT 1,
  ip_mask TEXT NOT NULL DEFAULT '',
  ip_raw TEXT NOT NULL DEFAULT '',
  ua TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  replied_at TEXT
);
-- 公开列表只读 visible=1，后台还能按时间 / 状态倒序翻页；索引避免万条留言时全表排序。
CREATE INDEX IF NOT EXISTS idx_comments_visible_created ON comments(visible, created_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_comments_created ON comments(created_at DESC, id DESC);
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


def _migrate_media_kind(conn) -> None:
    """老库补 kind / purpose 列。kind 只记录来源，不再限制媒体库可见性。"""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(media)").fetchall()}
    if "kind" not in cols:
        conn.execute("ALTER TABLE media ADD COLUMN kind TEXT NOT NULL DEFAULT 'library'")
    if "purpose" not in cols:
        conn.execute("ALTER TABLE media ADD COLUMN purpose TEXT NOT NULL DEFAULT 'library'")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_media_kind_id ON media(kind, id DESC)")
    # 媒体库按 purpose='library' 过滤；留言图片再多也不用扫整张 media 表。
    conn.execute("CREATE INDEX IF NOT EXISTS idx_media_purpose_id ON media(purpose, id DESC)")


def _migrate_comment_ip_raw(conn) -> None:
    """老库升级：留言额外保存“关闭脱敏时”的完整 IP，开关重新打开后仍能隐藏。"""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(comments)").fetchall()}
    if cols and "ip_raw" not in cols:
        conn.execute("ALTER TABLE comments ADD COLUMN ip_raw TEXT NOT NULL DEFAULT ''")


def _migrate_visit_fingerprint(conn) -> None:
    """老库升级：为每条访客日志保存有界的浏览器请求头画像 JSON。"""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(visit_log)").fetchall()}
    if cols and "fingerprint" not in cols:
        conn.execute("ALTER TABLE visit_log ADD COLUMN fingerprint TEXT NOT NULL DEFAULT '{}'")


def _migrate_visit_geo_profile(conn) -> None:
    """老库升级：visit_geo 增加机房 / 代理 / 移动网络画像列。

    这些列只用于「智能自动封禁」判断，可为 NULL（未知）；老库里的 IP 第一次
    被判定为可疑时再补查，不要求全量重查。
    """
    cols = {r[1] for r in conn.execute("PRAGMA table_info(visit_geo)").fetchall()}
    if not cols:
        return
    for name, ddl in (
        ("is_hosting", "ALTER TABLE visit_geo ADD COLUMN is_hosting INTEGER"),
        ("is_proxy", "ALTER TABLE visit_geo ADD COLUMN is_proxy INTEGER"),
        ("is_mobile", "ALTER TABLE visit_geo ADD COLUMN is_mobile INTEGER"),
        ("asn", "ALTER TABLE visit_geo ADD COLUMN asn TEXT NOT NULL DEFAULT ''"),
        ("org", "ALTER TABLE visit_geo ADD COLUMN org TEXT NOT NULL DEFAULT ''"),
        ("details_at", "ALTER TABLE visit_geo ADD COLUMN details_at TEXT"),
    ):
        if name not in cols:
            conn.execute(ddl)


def _migrate_post_custom(conn) -> None:
    """老库升级：每篇文章的自定义 CSS / JS（仅管理员可写 JS）。"""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(posts)").fetchall()}
    if "post_css" not in cols:
        conn.execute("ALTER TABLE posts ADD COLUMN post_css TEXT NOT NULL DEFAULT ''")
    if "post_js" not in cols:
        conn.execute("ALTER TABLE posts ADD COLUMN post_js TEXT NOT NULL DEFAULT ''")
    if "pinned_at" not in cols:
        # 置顶时间；NULL 表示未置顶。用时间而不是布尔值，多个置顶可以按置顶顺序排。
        conn.execute("ALTER TABLE posts ADD COLUMN pinned_at TEXT")


ADMIN_USERS_TABLE_SQL = """
CREATE TABLE admin_users (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  username TEXT NOT NULL UNIQUE COLLATE NOCASE,
  password_hash TEXT NOT NULL,
  role TEXT NOT NULL DEFAULT 'admin' CHECK(role IN ('admin','manager','editor','viewer')),
  disabled INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
)"""

SESSIONS_TABLE_SQL = """
CREATE TABLE sessions (
  token_hash TEXT PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES admin_users(id) ON DELETE CASCADE,
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  ua TEXT NOT NULL DEFAULT '',
  ip TEXT NOT NULL DEFAULT ''
)"""

PASSKEY_CREDENTIALS_TABLE_SQL = """
CREATE TABLE passkey_credentials (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES admin_users(id) ON DELETE CASCADE,
  credential_id TEXT NOT NULL UNIQUE,
  public_key BLOB NOT NULL,
  sign_count INTEGER NOT NULL DEFAULT 0,
  transports TEXT NOT NULL DEFAULT '[]',
  label TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  last_used_at TEXT
)"""


def _table_columns(conn, table: str) -> list[str]:
    return [str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]


def _rebuild_without_fk_rename(conn, table: str, create_sql: str, indexes: tuple[str, ...] = ()) -> None:
    """原地重建一张表，供「放宽 CHECK」和「修复被 RENAME 改写的外键」使用。

    不能先 ``ALTER TABLE old RENAME TO old_old``：SQLite 3.26+ 即使
    ``PRAGMA foreign_keys=OFF`` 也会改写其它表里的外键引用，最后指向
    ``admin_users_old``。所以这里先建新表、拷贝、删旧表、再把新表改名；
    子表引用的一直是 ``admin_users``，不会被改名。
    """
    tmp = f"{table}__rebuild"
    conn.execute(f"DROP TABLE IF EXISTS {tmp}")
    # create_sql 的 CREATE TABLE 名字固定为目标表；给临时表换个名字
    create_tmp = create_sql.replace(f"CREATE TABLE {table}", f"CREATE TABLE {tmp}", 1)
    conn.execute(create_tmp)
    old_cols = _table_columns(conn, table)
    new_cols = _table_columns(conn, tmp)
    common_cols = [c for c in old_cols if c in new_cols]
    if common_cols:
        cols = ", ".join(common_cols)
        conn.execute(f"INSERT INTO {tmp}({cols}) SELECT {cols} FROM {table}")
    conn.execute(f"DROP TABLE {table}")
    conn.execute(f"ALTER TABLE {tmp} RENAME TO {table}")
    for ddl in indexes:
        conn.execute(ddl)


def _repair_renamed_admin_fk(conn, table: str, create_sql: str, indexes: tuple[str, ...]) -> bool:
    """修复旧版迁移留下的 ``REFERENCES admin_users_old``（老库升级后登不进去）。"""
    try:
        fks = conn.execute(f"PRAGMA foreign_key_list({table})").fetchall()
    except sqlite3.OperationalError:
        return False
    if not any((r["table"] or "") == "admin_users_old" for r in fks):
        return False
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        conn.commit()
        _rebuild_without_fk_rename(conn, table, create_sql, indexes)
        conn.commit()
    finally:
        conn.execute("PRAGMA foreign_keys=ON")
    return True


def _migrate_admin_roles(conn) -> None:
    """老库升级：admin_users.role 的 CHECK 只允许 admin/editor，需要放宽到四级角色。

    SQLite 改不了 CHECK，只能重建表。这里用「建新表 → 拷贝 → 删旧表 → 改名」，
    不能先把 admin_users 改名成 admin_users_old：那会把 sessions /
    passkey_credentials 的 FK 一起改写成 admin_users_old，随后新会话插入直接报
    ``no such table: main.admin_users_old``。
    """
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='admin_users'").fetchone()
    if row and "'manager'" not in (row["sql"] or ""):
        conn.execute("PRAGMA foreign_keys=OFF")
        try:
            conn.commit()
            # 旧版可能已经留下 admin_users_old；先清掉，避免重名
            conn.execute("DROP TABLE IF EXISTS admin_users_old")
            _rebuild_without_fk_rename(conn, "admin_users", ADMIN_USERS_TABLE_SQL)
            conn.commit()
        finally:
            conn.execute("PRAGMA foreign_keys=ON")
    # sessions.ip（记录登录来源，安全页展示 + 下线设备）
    cols = {r[1] for r in conn.execute("PRAGMA table_info(sessions)").fetchall()}
    if cols and "ip" not in cols:
        conn.execute("ALTER TABLE sessions ADD COLUMN ip TEXT NOT NULL DEFAULT ''")
    # 修复以前用 RENAME 方式升级过、已经坏掉的外键；只重建确实被改写的子表
    _repair_renamed_admin_fk(
        conn, "sessions", SESSIONS_TABLE_SQL,
        ("CREATE INDEX IF NOT EXISTS idx_sessions_exp ON sessions(expires_at)",),
    )
    _repair_renamed_admin_fk(
        conn, "passkey_credentials", PASSKEY_CREDENTIALS_TABLE_SQL,
        ("CREATE INDEX IF NOT EXISTS idx_passkey_user ON passkey_credentials(user_id)",),
    )


def rebuild_fts(conn) -> None:
    """整表重建全文索引（普通 FTS5 表，不是 external content 表）。

    注意不能写 ``INSERT INTO posts_fts(posts_fts) VALUES('rebuild')``：那是
    external-content FTS 的专用命令，对现在这种普通 FTS5 表不会报错，但也不会
    索引任何文章（导入备份后搜索全空）。这里直接按 posts 全量写入。
    """
    if _fts_mode == "none":
        return
    conn.execute("DELETE FROM posts_fts")
    conn.execute(
        "INSERT INTO posts_fts(rowid, title, excerpt, content_md) "
        "SELECT id, title, excerpt, content_md FROM posts"
    )


def _migrate_album_groups(conn) -> None:
    """相册从「一个大相册」升级成「多个相册分组」：老照片自动放进默认相册。"""
    if conn.execute("SELECT COUNT(*) FROM albums").fetchone()[0] == 0:
        conn.execute(
            "INSERT INTO albums(id, name, description, sort_order, created_at) "
            "VALUES (1, '默认相册', '', 0, datetime('now'))"
        )
    target = conn.execute("SELECT id FROM albums ORDER BY sort_order ASC, id ASC LIMIT 1").fetchone()
    target_id = int(target[0]) if target else 1
    cols = {r[1] for r in conn.execute("PRAGMA table_info(album_photos)").fetchall()}
    if not cols or "album_id" in cols:
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_album_photos_order "
            "ON album_photos(album_id, sort_order, id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_album_photos_media "
            "ON album_photos(media_id)"
        )
        return
    # PRAGMA foreign_keys 在事务里会被忽略；先把默认相册的插入提交掉。
    conn.commit()
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        conn.execute("DROP TABLE IF EXISTS album_photos_new")
        conn.execute(
            "CREATE TABLE album_photos_new ("
            " id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " album_id INTEGER NOT NULL REFERENCES albums(id) ON DELETE CASCADE,"
            " media_id INTEGER NOT NULL REFERENCES media(id) ON DELETE CASCADE,"
            " caption TEXT NOT NULL DEFAULT '',"
            " sort_order INTEGER NOT NULL DEFAULT 0,"
            " created_at TEXT NOT NULL,"
            " UNIQUE(album_id, media_id))"
        )
        conn.execute(
            "INSERT INTO album_photos_new(album_id, media_id, caption, sort_order, created_at) "
            "SELECT ?, media_id, caption, sort_order, created_at FROM album_photos",
            (target_id,),
        )
        conn.execute("DROP TABLE album_photos")
        conn.execute("ALTER TABLE album_photos_new RENAME TO album_photos")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_album_photos_order "
            "ON album_photos(album_id, sort_order, id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_album_photos_media "
            "ON album_photos(media_id)"
        )
        conn.commit()
    finally:
        conn.execute("PRAGMA foreign_keys=ON")


def init_db() -> None:
    global _fts_mode
    with _lock, connect() as conn:
        conn.executescript(SCHEMA)
        _migrate_album_groups(conn)
        _migrate_media_kind(conn)
        _migrate_admin_roles(conn)
        _migrate_media_message_ids(conn)
        _migrate_comment_ip_raw(conn)
        _migrate_visit_geo_profile(conn)
        _migrate_visit_fingerprint(conn)
        _migrate_post_custom(conn)
        fts_existed = bool(conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='posts_fts'"
        ).fetchone())
        for mode, ddl in (("trigram", FTS_TRIGRAM), ("unicode61", FTS_UNICODE), ("plain", FTS_PLAIN)):
            try:
                conn.execute(ddl)
                _fts_mode = mode
                break
            except sqlite3.OperationalError:
                continue
        else:
            _fts_mode = "none"
        if _fts_mode != "none":
            # 老库第一次升级到 FTS、或上次导入中断留下不一致时，启动时补一次索引；
            # 正常库只做两个 COUNT，开销很小。
            post_count = conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0]
            try:
                fts_count = conn.execute("SELECT COUNT(*) FROM posts_fts").fetchone()[0]
            except sqlite3.OperationalError:
                fts_count = -1
            if not fts_existed or fts_count != post_count:
                rebuild_fts(conn)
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


def set_post_tags(conn, post_id: int, tags) -> None:
    """整篇覆盖写入标签（先删后插，同一事务内完成）。"""
    conn.execute("DELETE FROM post_tags WHERE post_id = ?", (post_id,))
    if tags:
        conn.executemany(
            "INSERT OR IGNORE INTO post_tags(post_id, tag) VALUES (?, ?)",
            [(post_id, t) for t in tags],
        )


def tags_for(conn, post_ids) -> dict:
    """一次查出多篇文章的标签，避免列表逐篇查询。"""
    ids = [int(i) for i in post_ids]
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    rows = conn.execute(
        f"SELECT post_id, tag FROM post_tags WHERE post_id IN ({marks}) ORDER BY tag",
        ids,
    ).fetchall()
    out: dict[int, list[str]] = {}
    for r in rows:
        out.setdefault(r["post_id"], []).append(r["tag"])
    return out


def tag_cloud(conn, only_published: bool = True, limit: int = 60):
    """标签 + 文章数，按文章数倒序；只统计前台可见的文章。"""
    where = " WHERE p.status = 'published'" if only_published else ""
    rows = conn.execute(
        "SELECT t.tag AS name, COUNT(*) AS count FROM post_tags t JOIN posts p ON p.id = t.post_id"
        f"{where} GROUP BY t.tag COLLATE NOCASE ORDER BY COUNT(*) DESC, MIN(t.tag) COLLATE NOCASE LIMIT ?",
        (max(1, int(limit)),),
    ).fetchall()
    return [{"name": r["name"], "count": r["count"]} for r in rows]


def fts_search(conn, query: str, only_published: bool, status: Optional[str],
               limit: int, offset: int, tag: Optional[str] = None, _force_like: bool = False):
    """返回 (rows, total)。

    q 命中标题、正文、摘要，或者整词命中标签；中文用 trigram 子串匹配，
    1–2 个字或 FTS 不可用时走转义 LIKE。FTS 查询串带怪符号报错时自动重试 LIKE。
    """
    q = (query or "").strip()[:100]
    base_from = "FROM posts p"
    where = []
    params: list = []
    if status:
        where.append("p.status = ?")
        params.append(status)
    if only_published:
        where.append("p.status = 'published'")
    if tag:
        where.append("p.id IN (SELECT post_id FROM post_tags WHERE tag = ? COLLATE NOCASE)")
        params.append(tag)

    use_fts = False
    if q:
        # 空格分隔的多个关键词按 AND 处理：搜索「中文 内容」应该同时命中
        # 两个词，而不是把整串当成一个必须连续出现的短语。
        terms = q.split()[:10]
        use_fts = _fts_mode != "none" and all(len(term) >= 3 for term in terms) and not _force_like
        for term in terms:
            term_like = "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            tag_hit = "p.id IN (SELECT post_id FROM post_tags WHERE tag = ? COLLATE NOCASE)"
            if use_fts:
                safe = term.replace('"', '""')
                where.append(f"({tag_hit} OR p.id IN (SELECT rowid FROM posts_fts WHERE posts_fts MATCH ?))")
                params.extend([term, f'"{safe}"'])
            else:
                where.append(
                    f"({tag_hit} OR p.title LIKE ? ESCAPE '\\' OR p.content_md LIKE ? ESCAPE '\\' "
                    "OR p.excerpt LIKE ? ESCAPE '\\')"
                )
                params.extend([term, term_like, term_like, term_like])

    where_sql = (" WHERE " + " AND ".join(where)) if where else ""
    # 列表只需要摘要字段：正文可能几十 KB，一页拉 20 篇就是上 MB 的无谓内存与 IO
    select = ("SELECT p.id, p.title, p.slug, p.excerpt, p.status, p.cover_media_id, p.view_count, "
              "p.created_at, p.updated_at, p.published_at, p.pinned_at, length(p.content_md) AS content_len ")
    # 置顶文章始终排在前面；多个置顶按置顶时间倒序（最近置顶的在前），其余按发布时间倒序。
    # p.id 作为最后的稳定排序，避免同一秒内多次操作时顺序闪烁。
    order = (" ORDER BY (p.pinned_at IS NOT NULL) DESC, p.pinned_at DESC, "
             "COALESCE(p.published_at, p.created_at) DESC, p.id DESC LIMIT ? OFFSET ?")
    try:
        total = conn.execute(f"SELECT COUNT(*) {base_from}{where_sql}", params).fetchone()[0]
        rows = conn.execute(f"{select}{base_from}{where_sql}{order}", [*params, limit, offset]).fetchall()
    except sqlite3.OperationalError:
        if use_fts:
            return fts_search(conn, query, only_published, status, limit, offset, tag=tag, _force_like=True)
        raise
    return rows, total


def prune_visit_log(hours: int = 48) -> int:
    """删除超过 N 小时的访问明细（保留时长可在后台设置），聚合数据已落到 counters/stats_daily。"""
    hours = max(1, int(hours))
    with _lock, connect() as conn:
        # visit_log.ts 存的是 ISO 格式（日期和时分秒之间是 T），而
        # datetime('now') 返回的是空格分隔格式；直接比字符串会让同一天的
        # 过期记录永远删不掉（多留最多 24 小时），这里按同一种格式生成截止时间。
        cutoff = (f"-{hours} hours",)
        cur = conn.execute(
            "DELETE FROM visit_log WHERE ts < strftime('%Y-%m-%dT%H:%M:%S', 'now', ?)", cutoff,
        )
        conn.execute(
            "DELETE FROM visit_activity WHERE ts < strftime('%Y-%m-%dT%H:%M:%S', 'now', ?)", cutoff,
        )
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
