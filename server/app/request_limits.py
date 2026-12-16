"""限制 API 请求体，并在 FastAPI / Starlette 解析 multipart 前限制上传。

UploadFile 的路由参数会先由框架完整解析；路由函数里的文件大小、文件数和权限
检查发生得太晚，无法保护 multipart 临时文件。普通 JSON 请求同样必须有上限，
否则解析器会先把超大请求体完整读入内存，再进行字段校验。
"""
from __future__ import annotations

import asyncio
import json
import logging

from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .shared_limits import SharedSemaphore


# 未登录或无对应权限时，最多允许这么多字节进入 multipart 解析器；足以让应用
# 返回正常的 401 / 403，同时避免未授权请求把大文件写进 UploadFile 的临时 spool。
_PREAUTH_BODY_LIMIT = 64 * 1024
# 非文件 API 请求（含文章正文 JSON）的硬上限；文章字段最多 2M 字符，JSON 转义
# 在极端输入下可放大约 6 倍，16MiB 为合法上限留足空间并限制解析前的内存占用。
_DEFAULT_BODY_LIMIT = 16 * 1024 * 1024
# multipart boundary / part headers / 常规文本字段需要的额外空间。
_MULTIPART_OVERHEAD = 1024 * 1024
# Multipart parsing precedes route-level rate/quota checks. Bound active anonymous
# comment parses globally across workers so simultaneous near-limit bodies cannot fill temp disk.
_MAX_CONCURRENT_COMMENT_POSTS = 8
_COMMENT_UPLOAD_LEASE_SECONDS = 120
_COMMENT_BODY_TIMEOUT_SECONDS = 300


class _BodyTooLarge(Exception):
    pass


class _BodyReadTimeout(Exception):
    pass


class RequestBodyLimitMiddleware:
    """对变更请求施加流式请求体上限，文件上传采用逐路由策略。"""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self._active_comment_posts = 0
        self._comment_slots = SharedSemaphore()

    @staticmethod
    def _upload_policy(path: str) -> tuple[int, tuple[str, ...]] | None:
        """返回 (最大正文大小, 所需权限)；None 表示不是受限上传路由。"""
        if path == "/api/comments":
            from .comments import COMMENT_TOTAL_BYTES
            return COMMENT_TOTAL_BYTES + _MULTIPART_OVERHEAD, ()

        if path in ("/api/admin/media", "/api/admin/album/upload"):
            from .parts import MAX_PARTS_TOTAL
            return MAX_PARTS_TOTAL + _MULTIPART_OVERHEAD, ("content",)

        if path == "/api/admin/friends/avatar":
            return 8 * 1024 * 1024 + _MULTIPART_OVERHEAD, ("settings",)

        if path == "/api/admin/settings/import":
            return 1024 * 1024 + _MULTIPART_OVERHEAD, ("backup",)

        # admin_core router is mounted at /api/admin and the endpoint is /import;
        # keeping this path in sync is important because multipart parsing happens
        # before the route-level file-size check (including before authentication).
        if path == "/api/admin/import":
            from .admin_core import MAX_BACKUP_IMPORT_BYTES
            return MAX_BACKUP_IMPORT_BYTES + _MULTIPART_OVERHEAD, ("backup",)

        return None

    @staticmethod
    async def _reject(send: Send, status: int = 413, detail: str = "请求体超过服务器允许的大小") -> None:
        body = json.dumps({"detail": detail}, ensure_ascii=False).encode("utf-8")
        await send({
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json; charset=utf-8"),
                (b"content-length", str(len(body)).encode("ascii")),
                (b"cache-control", b"no-store"),
            ],
        })
        await send({"type": "http.response.body", "body": body, "more_body": False})

    @staticmethod
    def _has_required_cap(scope: Scope, required_caps: tuple[str, ...], receive: Receive) -> bool:
        if not required_caps:
            return True
        # 只对这些低频上传路由预先查一次会话；正常路由仍由原有权限检查作最终判定。
        # 这样无效会话和权限不足账号不能借大请求体消耗 multipart 临时空间。
        from . import common

        request = Request(scope, receive=receive)
        try:
            user = common.current_admin(request)
        except Exception:
            # 会话无效或数据库暂时不可用时均采用小上限；路由仍会执行原有认证，
            # 返回原本的 401 / 403 / 500，不让预检失败绕过请求体保护。
            return False
        return any(common.has_cap(user, cap) for cap in required_caps)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        method = scope.get("method", "").upper()
        if scope.get("type") != "http" or method not in ("POST", "PUT", "PATCH", "DELETE"):
            await self.app(scope, receive, send)
            return

        # 所有会改变状态的请求默认限 16MiB，避免大 JSON 在校验前占满内存；
        # 上传端点再按实际文件上限覆盖。DELETE 通常无请求体，但同样不应成为绕过点。
        limit = _DEFAULT_BODY_LIMIT
        required_caps: tuple[str, ...] = ()
        policy = self._upload_policy(scope.get("path", ""))
        if policy is not None:
            limit, required_caps = policy
        if required_caps and not self._has_required_cap(scope, required_caps, receive):
            limit = _PREAUTH_BODY_LIMIT

        # Content-Length 可提前拒绝；后面的 receive 包装仍会限制无长度 / chunked 请求。
        content_length = None
        for name, value in scope.get("headers", []):
            if name.lower() == b"content-length":
                try:
                    content_length = int(value)
                except (TypeError, ValueError):
                    content_length = None
                break
        if content_length is not None and content_length > limit:
            await self._reject(send)
            return

        received = 0
        too_large_body = json.dumps(
            {"detail": "请求体超过服务器允许的大小"}, ensure_ascii=False
        ).encode("utf-8")
        timeout_body = json.dumps(
            {"detail": "上传请求超时，请检查网络后重试"}, ensure_ascii=False
        ).encode("utf-8")
        response_started = False
        response_replaced = False
        replacement_body_sent = False
        response_body = too_large_body
        is_comment_post = method == "POST" and scope.get("path") == "/api/comments"
        comment_deadline: float | None = None
        lease_failed = asyncio.Event()
        request_task = asyncio.current_task()

        async def limited_receive() -> Message:
            nonlocal received
            if comment_deadline is None:
                message = await receive()
            else:
                remaining_time = comment_deadline - asyncio.get_running_loop().time()
                if remaining_time <= 0:
                    scope.setdefault("state", {})["request_body_timed_out"] = True
                    raise _BodyReadTimeout
                try:
                    message = await asyncio.wait_for(receive(), timeout=remaining_time)
                except asyncio.TimeoutError as exc:
                    scope.setdefault("state", {})["request_body_timed_out"] = True
                    raise _BodyReadTimeout from exc
            if message.get("type") == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    # FastAPI 把 multipart 解析异常转换成通用 400；记录标记后，
                    # tracked_send 会将该响应改成明确的 413。
                    scope.setdefault("state", {})["request_body_too_large"] = True
                    raise _BodyTooLarge
            return message

        async def tracked_send(message: Message) -> None:
            nonlocal response_started, response_replaced, replacement_body_sent, response_body
            if message.get("type") == "http.response.start":
                response_started = True
                body_state = scope.get("state", {})
                if body_state.get("request_body_too_large") or body_state.get("request_body_timed_out"):
                    replacement = timeout_body if body_state.get("request_body_timed_out") else too_large_body
                    status = 408 if body_state.get("request_body_timed_out") else 413
                    headers = [
                        (k, v) for k, v in message.get("headers", [])
                        if k.lower() not in (b"content-type", b"content-length", b"cache-control")
                    ]
                    headers.extend([
                        (b"content-type", b"application/json; charset=utf-8"),
                        (b"content-length", str(len(replacement)).encode("ascii")),
                        (b"cache-control", b"no-store"),
                    ])
                    response_replaced = True
                    response_body = replacement
                    await send({**message, "status": status, "headers": headers})
                    return
            if message.get("type") == "http.response.body" and response_replaced:
                if not replacement_body_sent:
                    replacement_body_sent = True
                    await send({
                        "type": "http.response.body",
                        "body": response_body,
                        "more_body": False,
                    })
                return
            await send(message)

        comment_lease = None
        lease_heartbeat = None
        if is_comment_post:
            # Keep the local guard as a fast path, then reserve one of eight global
            # SQLite-backed leases so concurrency remains bounded across workers.
            if self._active_comment_posts >= _MAX_CONCURRENT_COMMENT_POSTS:
                await self._reject(send, status=429, detail="留言提交人数较多，请稍后重试")
                return
            try:
                comment_lease = await asyncio.to_thread(
                    self._comment_slots.acquire, "comment-upload", _MAX_CONCURRENT_COMMENT_POSTS,
                    _COMMENT_UPLOAD_LEASE_SECONDS,
                )
            except Exception:
                # Resource control fails closed: if shared storage is unavailable,
                # do not allow unbounded multipart parsing in each worker.
                await self._reject(send, status=503, detail="留言服务暂时繁忙，请稍后重试")
                return
            if comment_lease is None:
                await self._reject(send, status=429, detail="留言提交人数较多，请稍后重试")
                return
            self._active_comment_posts += 1
            comment_deadline = asyncio.get_running_loop().time() + _COMMENT_BODY_TIMEOUT_SECONDS

            async def renew_comment_lease():
                while True:
                    await asyncio.sleep(_COMMENT_UPLOAD_LEASE_SECONDS / 4)
                    try:
                        renewed = await asyncio.to_thread(
                            self._comment_slots.renew, comment_lease, _COMMENT_UPLOAD_LEASE_SECONDS,
                        )
                    except Exception:
                        # Losing shared coordination means we cannot safely keep parsing;
                        # cancel this request and fail closed rather than letting its lease
                        # expire while it continues to occupy temp storage.
                        lease_failed.set()
                        if request_task is not None and not response_started:
                            request_task.cancel()
                        return
                    if not renewed:
                        lease_failed.set()
                        if request_task is not None and not response_started:
                            request_task.cancel()
                        return

            lease_heartbeat = asyncio.create_task(renew_comment_lease())
        try:
            await self.app(scope, limited_receive, tracked_send)
        except _BodyTooLarge:
            # Multipart 表单在响应开始前解析完请求体；若某个未来路由违反此前提，
            # 不能在已经发出响应头后再尝试发送第二个响应。
            if not response_started:
                await self._reject(send)
        except _BodyReadTimeout:
            if not response_started:
                await self._reject(send, status=408, detail="上传请求超时，请检查网络后重试")
        except asyncio.CancelledError:
            if not lease_failed.is_set():
                raise
            if not response_started:
                await self._reject(send, status=503, detail="留言服务暂时繁忙，请重试")
        finally:
            if is_comment_post:
                self._active_comment_posts -= 1
                if lease_heartbeat is not None:
                    lease_heartbeat.cancel()
                    try:
                        await lease_heartbeat
                    except asyncio.CancelledError:
                        pass
                if comment_lease is not None:
                    try:
                        await asyncio.to_thread(self._comment_slots.release, comment_lease)
                    except Exception:
                        # The lease expires automatically; log failed cleanup so an
                        # operator can distinguish delayed slot recovery from live load.
                        logging.getLogger("myblog").warning("释放留言上传并发租约失败", exc_info=True)
