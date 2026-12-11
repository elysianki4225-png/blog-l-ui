"""进程内有界计数器。

后台登录限流、Turnstile 接口限流、被拦日志去重都只需要「最近一小段时间」
的数据。用普通 dict/list 累加会在被扫描时无界增长，而且过期清理通常要全量
遍历。这里提供两个固定上限、带时间窗口的小结构：

* :class:`SlidingWindow` —— 每个 key 只保留窗口内的若干次命中时间；
* :class:`ExpiringSet` —— 每个 key 只保留一小段存在时间。

两者都按「最近最少使用」淘汰 key，并在访问时顺手清理过期 bucket；所有操作
都在同一把锁内完成，ASGI 线程池 / 多线程调用也不会破坏内部状态。时间使用
``time.monotonic()``，系统时钟回拨不会让记录永远不过期。
"""
from __future__ import annotations

import threading
import time
from collections import OrderedDict, deque
from typing import Deque, Optional


class SlidingWindow:
    """固定容量 + 滑动时间窗口的计数器。

    ``hit`` 返回 key 在当前窗口内的命中次数。每个 key 最多保存
    ``max_events`` 个时间点：超过上限后丢弃最旧的记录。这样做不会影响
    「是否超过 limit」的判断（本项目的 limit 都远小于 max_events），却
    能保证单个 IP 再高频也占不到更多内存。
    """

    def __init__(self, window: float = 60.0, max_keys: int = 2048,
                 max_events: int = 256) -> None:
        self.window = max(0.1, float(window))
        self.max_keys = max(1, int(max_keys))
        self.max_events = max(1, int(max_events))
        self._buckets: "OrderedDict[str, Deque[float]]" = OrderedDict()
        self._lock = threading.Lock()
        self._last_sweep = 0.0

    def _prune_locked(self, bucket: Deque[float], now: float, window: float) -> None:
        cutoff = now - window
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()

    def _sweep_locked(self, now: float) -> None:
        cutoff = now - self.window
        for key in list(self._buckets.keys()):
            bucket = self._buckets.get(key)
            if bucket is None:
                continue
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if not bucket:
                self._buckets.pop(key, None)
        self._last_sweep = now

    def _maybe_sweep_locked(self, now: float) -> None:
        # 平时靠访问时清理；再按固定间隔做一次全量兜底，防止大量一次性 key
        # 长时间留在表里。间隔最多 60 秒，窗口更短时也够用。
        if now - self._last_sweep >= max(30.0, self.window):
            self._sweep_locked(now)

    def hit(self, key: str, now: Optional[float] = None,
            window: Optional[float] = None) -> int:
        """记录一次命中并返回窗口内的次数。"""
        current = time.monotonic() if now is None else float(now)
        span = self.window if window is None else max(0.1, float(window))
        key = str(key)
        with self._lock:
            self._maybe_sweep_locked(current)
            if key not in self._buckets:
                while len(self._buckets) >= self.max_keys:
                    # OrderedDict 头部是最久没有被访问的 key；磁盘/内存都有限，
                    # 宁可让最久没出现的来源重新计数，也不让表无限增长。
                    self._buckets.popitem(last=False)
                bucket: Deque[float] = deque()
                self._buckets[key] = bucket
            else:
                bucket = self._buckets[key]
                self._buckets.move_to_end(key)
            self._prune_locked(bucket, current, span)
            bucket.append(current)
            if len(bucket) > self.max_events:
                bucket.popleft()
            return len(bucket)

    def count(self, key: str, now: Optional[float] = None,
              window: Optional[float] = None) -> int:
        """返回窗口内的次数（不记录新命中）。"""
        current = time.monotonic() if now is None else float(now)
        span = self.window if window is None else max(0.1, float(window))
        key = str(key)
        with self._lock:
            bucket = self._buckets.get(key)
            if bucket is None:
                return 0
            self._prune_locked(bucket, current, span)
            if not bucket:
                self._buckets.pop(key, None)
                return 0
            self._buckets.move_to_end(key)
            return len(bucket)

    def clear(self, key: str) -> None:
        with self._lock:
            self._buckets.pop(str(key), None)

    def sweep(self, now: Optional[float] = None) -> int:
        """清掉过期 bucket，返回剩余 key 数（测试 / 运维可用）。"""
        current = time.monotonic() if now is None else float(now)
        with self._lock:
            self._sweep_locked(current)
            return len(self._buckets)

    def __len__(self) -> int:
        with self._lock:
            return len(self._buckets)


class ExpiringSet:
    """固定容量的 TTL 集合。

    ``add`` 会刷新已有 key 的过期时间；``seen`` 只读取并顺手删除已经过期的
    key。key 上限同样按最近最少使用淘汰。
    """

    def __init__(self, ttl: float = 5.0, max_keys: int = 8192) -> None:
        self.ttl = max(0.1, float(ttl))
        self.max_keys = max(1, int(max_keys))
        self._items: "OrderedDict[str, float]" = OrderedDict()
        self._lock = threading.Lock()
        self._last_sweep = 0.0

    def _sweep_locked(self, now: float) -> None:
        for key in list(self._items.keys()):
            if self._items.get(key, now + 1.0) <= now:
                self._items.pop(key, None)
        self._last_sweep = now

    def _maybe_sweep_locked(self, now: float) -> None:
        if now - self._last_sweep >= max(30.0, self.ttl):
            self._sweep_locked(now)

    def seen(self, key: str, now: Optional[float] = None) -> bool:
        """key 是否存在且未过期（不改动过期时间）。"""
        current = time.monotonic() if now is None else float(now)
        key = str(key)
        with self._lock:
            expires = self._items.get(key)
            if expires is None:
                return False
            if expires <= current:
                self._items.pop(key, None)
                return False
            self._items.move_to_end(key)
            return True

    def add(self, key: str, ttl: Optional[float] = None,
            now: Optional[float] = None) -> None:
        current = time.monotonic() if now is None else float(now)
        span = self.ttl if ttl is None else max(0.1, float(ttl))
        key = str(key)
        with self._lock:
            self._maybe_sweep_locked(current)
            if key not in self._items:
                while len(self._items) >= self.max_keys:
                    self._items.popitem(last=False)
            self._items[key] = current + span
            self._items.move_to_end(key)

    def discard(self, key: str) -> None:
        with self._lock:
            self._items.pop(str(key), None)

    def sweep(self, now: Optional[float] = None) -> int:
        current = time.monotonic() if now is None else float(now)
        with self._lock:
            self._sweep_locked(current)
            return len(self._items)

    def __len__(self) -> int:
        with self._lock:
            return len(self._items)
