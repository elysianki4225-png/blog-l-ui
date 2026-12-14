"""在 FastAPI / Starlette 解析 multipart 之前限制上传请求体。

UploadFile 的路由参数会先由框架完整解析；路由函数里的文件大小、文件数和权限
检查发生得太晚，无法保护 multipart 临时文件。此 ASGI 中间件在接收请求流时计数，
并对未登录 / 无权限的管理端上传使用很小的预认证上限。
"""
from __future__ import annotations

import json

from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send


# 未登录或无对应权限时，最多允许这么多字节进入 multipart 解析器；足以让应用
# 返回正常的 401 / 403，同时避免未授权请求把大文件写进 UploadFile 的临时 spool。
_PREAUTH_BODY_LIMIT = 64 * 1024
# multipart boundary / part headers / 常规文本字段需要的额外空间。
_MULTIPART_OVERHEAD = 1024 * 1024


class _BodyTooLarge(Exception):
    pass


class RequestBodyLimitMiddleware:
    """对会接收 multipart 上传的 POST 路由施加流式请求体上限。"""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    @staticmethod
    def _upload_policy(path: str) -> tuple[int, tuple[str, ...]] | None:
        """返回 (最大正文大小, 所需权限)；None 表示不是受限上传路由。"""
        if path == "/api/comments":
            from .comments import COMMENT_TOTAL_BYTES
            return COMMENT_TOTAL_BYTES + _MULTIPART_OVERHEAD, ()

        if path in ("/api/admin/media", "/api/admin/album/upload"):
            from .parts import MAX_PARTS_TOTAL
            return MAX_PARTS_TOTAL + _MULTIPART_OVERHEAD, ("content",)

        if path == "/api/admin/settings/import":
            return 1024 * 1024 + _MULTIPART_OVERHEAD, ("backup",)

        if path == "/api/admin/backup/import":
            from .admin_core import MAX_BACKUP_IMPORT_BYTES
            return MAX_BACKUP_IMPORT_BYTES + _MULTIPART_OVERHEAD, ("backup",)

        return None

    @staticmethod
    async def _reject(send: Send) -> None:
        body = json.dumps({"detail": "上传请求体超过服务器允许的大小"}, ensure_ascii=False).encode("utf-8")
        await send({
            "type": "http.response.start",
            "status": 413,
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
        if scope.get("type") != "http" or scope.get("method", "").upper() != "POST":
            await self.app(scope, receive, send)
            return

        policy = self._upload_policy(scope.get("path", ""))
        if policy is None:
            await self.app(scope, receive, send)
            return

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
            {"detail": "上传请求体超过服务器允许的大小"}, ensure_ascii=False
        ).encode("utf-8")
        response_started = False
        response_replaced = False
        replacement_body_sent = False

        async def limited_receive() -> Message:
            nonlocal received
            message = await receive()
            if message.get("type") == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    # FastAPI 把 multipart 解析异常转换成通用 400；记录标记后，
                    # tracked_send 会将该响应改成明确的 413。
                    scope.setdefault("state", {})["request_body_too_large"] = True
                    raise _BodyTooLarge
            return message

        async def tracked_send(message: Message) -> None:
            nonlocal response_started, response_replaced, replacement_body_sent
            if message.get("type") == "http.response.start":
                response_started = True
                if scope.get("state", {}).get("request_body_too_large"):
                    headers = [
                        (k, v) for k, v in message.get("headers", [])
                        if k.lower() not in (b"content-type", b"content-length", b"cache-control")
                    ]
                    headers.extend([
                        (b"content-type", b"application/json; charset=utf-8"),
                        (b"content-length", str(len(too_large_body)).encode("ascii")),
                        (b"cache-control", b"no-store"),
                    ])
                    response_replaced = True
                    await send({**message, "status": 413, "headers": headers})
                    return
            if message.get("type") == "http.response.body" and response_replaced:
                if not replacement_body_sent:
                    replacement_body_sent = True
                    await send({
                        "type": "http.response.body",
                        "body": too_large_body,
                        "more_body": False,
                    })
                return
            await send(message)

        try:
            await self.app(scope, limited_receive, tracked_send)
        except _BodyTooLarge:
            # Multipart 表单在响应开始前解析完请求体；若某个未来路由违反此前提，
            # 不能在已经发出响应头后再尝试发送第二个响应。
            if not response_started:
                await self._reject(send)
