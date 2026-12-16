"""跨进程固定窗口限流。

为什么不继续只用 ``limits.SlidingWindow``：
- 它把计数放在 Python 进程内存里；uvicorn ``--workers > 1`` 或容器多副本时，
  每个进程各算一份，登录 / 留言 / Passkey begin 的实际阈值会被成倍放大。
- 这里用 SQLite 的 ``INSERT ... ON CONFLICT DO UPDATE`` 做原子计数，固定窗口
  （bucket = floor(now / window)）换取跨进程一致性；对登录、留言这类低频操作
  开销可以忽略。

语义与 ``SlidingWindow`` 的差别：这是固定窗口，窗口边界处最多允许两倍瞬时
流量。限流是防滥用的第一道闸，不是精确计费，因此接受这个取舍。
"""
from __future__ import annotations

import secrets
import time

from . import db


class SharedWindow:
    """SQLite 中的固定窗口计数器。

    每个限流场景应传入独立的 ``namespace``，避免不同计数器在相同 IP 与窗口
    长度下互相污染或被 ``clear`` 误清。``hit`` 记录一次并返回当前窗口计数；
    ``count`` 只读；``clear`` 只清掉当前命名空间下某个 key 的窗口计数。
    """

    def __init__(self, namespace: str = "") -> None:
        ns = "".join(ch for ch in str(namespace or "").strip() if ch.isalnum() or ch in "-_.")[:40]
        self._prefix = f"rl:{ns}:" if ns else ""

    def _base_key(self, key: str) -> str:
        raw = str(key)
        return (self._prefix + raw)[:200] if self._prefix else raw[:200]

    def _bucket(self, window: float) -> tuple[int, int, float]:
        span = max(1, int(window))
        now = time.time()
        bucket = int(now // span)
        # 多留 5 秒，避免刚好卡在边界时读到上一窗口的残留。
        expires = float((bucket + 1) * span + 5)
        return span, bucket, expires

    def hit(self, key: str, window: float = 60.0) -> int:
        span, bucket, expires = self._bucket(window)
        base_key = self._base_key(key)
        with db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT INTO rate_limits(base_key, window_seconds, bucket, count, expires_at) "
                "VALUES (?, ?, ?, 1, ?) "
                "ON CONFLICT(base_key, window_seconds, bucket) "
                "DO UPDATE SET count = count + 1, expires_at = excluded.expires_at",
                (base_key, span, bucket, expires),
            )
            row = conn.execute(
                "SELECT count FROM rate_limits WHERE base_key = ? AND window_seconds = ? AND bucket = ?",
                (base_key, span, bucket),
            ).fetchone()
            # 顺手清掉过期行；有 expires_at 索引，不会全表扫。
            conn.execute("DELETE FROM rate_limits WHERE expires_at < ?", (time.time(),))
            conn.commit()
        return int(row["count"]) if row else 0

    def count(self, key: str, window: float = 60.0) -> int:
        span, bucket, _ = self._bucket(window)
        base_key = self._base_key(key)
        with db.connect() as conn:
            row = conn.execute(
                "SELECT count FROM rate_limits WHERE base_key = ? AND window_seconds = ? AND bucket = ?",
                (base_key, span, bucket),
            ).fetchone()
        return int(row["count"]) if row else 0

    def clear(self, key: str) -> None:
        base_key = self._base_key(key)
        with db.connect() as conn:
            conn.execute(
                "DELETE FROM rate_limits WHERE base_key = ? AND window_seconds > 0",
                (base_key,),
            )
            conn.commit()


class SharedSemaphore:
    """A small SQLite-backed lease semaphore shared by all application workers.

    Leases expire if a worker is killed; active callers renew them periodically.
    The same existing rate_limits table is used, with a reserved window/bucket pair.
    """
    _WINDOW = 0
    _BUCKET = 0

    @staticmethod
    def _prefix(name: str) -> str:
        safe_name = "".join(ch for ch in str(name) if ch.isalnum() or ch in "-_:")[:80]
        return f"lease:{safe_name}:"

    def acquire(self, name: str, limit: int, lease_seconds: int = 120) -> str | None:
        prefix = self._prefix(name)
        now = time.time()
        token = prefix + secrets.token_hex(16)
        with db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "DELETE FROM rate_limits WHERE window_seconds = ? AND bucket = ? AND expires_at <= ?",
                (self._WINDOW, self._BUCKET, now),
            )
            active = conn.execute(
                "SELECT COUNT(*) FROM rate_limits WHERE window_seconds = ? AND bucket = ? "
                "AND substr(base_key, 1, ?) = ? AND expires_at > ?",
                (self._WINDOW, self._BUCKET, len(prefix), prefix, now),
            ).fetchone()[0]
            if int(active) >= max(1, int(limit)):
                conn.rollback()
                return None
            conn.execute(
                "INSERT INTO rate_limits(base_key, window_seconds, bucket, count, expires_at) "
                "VALUES (?, ?, ?, 1, ?)",
                (token, self._WINDOW, self._BUCKET, now + max(30, int(lease_seconds))),
            )
            conn.commit()
        return token

    def renew(self, token: str, lease_seconds: int = 120) -> bool:
        now = time.time()
        with db.connect() as conn:
            cur = conn.execute(
                "UPDATE rate_limits SET expires_at = ? WHERE base_key = ? AND window_seconds = ? "
                "AND bucket = ? AND expires_at > ?",
                (now + max(30, int(lease_seconds)), str(token)[:200], self._WINDOW, self._BUCKET, now),
            )
            conn.commit()
            return cur.rowcount == 1

    def release(self, token: str) -> None:
        with db.connect() as conn:
            conn.execute(
                "DELETE FROM rate_limits WHERE base_key = ? AND window_seconds = ? AND bucket = ?",
                (str(token)[:200], self._WINDOW, self._BUCKET),
            )
            conn.commit()


def hit(key: str, window: float = 60.0) -> int:
    """模块级便捷函数。"""
    return SharedWindow().hit(key, window=window)


def count(key: str, window: float = 60.0) -> int:
    return SharedWindow().count(key, window=window)
