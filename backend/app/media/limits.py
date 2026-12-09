"""Pure-ASGI request body cap (before the framework buffers or spools the body).

Every HTTP request with a body is capped at ``default_limit`` (so unauthenticated callers cannot
make the server buffer a huge JSON body); the upload routes get ``max_file_bytes + OVERHEAD``.
Oversize is rejected early on ``Content-Length`` and, for chunked bodies, while streaming.
WebSocket and body-less safe methods are not touched.
"""

from __future__ import annotations

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.api.errors import problem


class _BodyTooLarge(Exception):
    pass


UPLOAD_PATHS = ("/v1/uploads", "/v1/voice")
# Allowance for multipart framing and the small text fields around the file part.
OVERHEAD = 256 * 1024
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


class BodyLimitMiddleware:
    def __init__(self, app: ASGIApp, default_limit: int, max_file_bytes: int) -> None:
        self.app = app
        self.default_limit = default_limit
        self.upload_limit = max(default_limit, max_file_bytes + OVERHEAD)

    def limit_for(self, scope: Scope) -> int:
        if scope["method"] == "POST" and scope["path"] in UPLOAD_PATHS:
            return self.upload_limit
        return self.default_limit

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] in _SAFE_METHODS:
            await self.app(scope, receive, send)
            return
        limit = self.limit_for(scope)
        declared = dict(scope["headers"]).get(b"content-length")
        if declared is not None and declared.isdigit() and int(declared) > limit:
            await self._reject(scope, receive, send)
            return
        received = 0
        exceeded = False

        async def counting_receive() -> Message:
            nonlocal received, exceeded
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    exceeded = True
                    # Stops the body reader; whatever the framework turns this into is
                    # discarded below in favour of a 413.
                    raise _BodyTooLarge
            return message

        async def guarded_send(message: Message) -> None:
            if not exceeded:
                await send(message)

        try:
            await self.app(scope, counting_receive, guarded_send)
        except _BodyTooLarge:
            pass
        if exceeded:
            await self._reject(scope, receive, send)

    @staticmethod
    async def _reject(scope: Scope, receive: Receive, send: Send) -> None:
        response = problem(413, "payload_too_large", "request body exceeds the size limit")
        await response(scope, receive, send)
