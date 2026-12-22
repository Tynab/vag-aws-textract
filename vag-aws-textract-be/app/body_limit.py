"""Refuse oversized or unauthenticated request bodies before they are read.

Starlette spools multipart uploads to disk without a limit of its own, and FastAPI parses
the body before it runs the endpoint's dependencies (including authentication). Without
this, anyone could make the API read and store hundreds of MB without an account.
"""

import json
from collections.abc import Callable

import jwt
from fastapi import HTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send


class _TooLarge(HTTPException):
    """Raised while the body is read. FastAPI passes HTTPExceptions raised during body
    parsing through unchanged, so a chunked body that grows too large also gets a 413."""


def _json(status: int, detail: str) -> tuple[int, bytes]:
    return status, json.dumps({"detail": detail}, ensure_ascii=False).encode()


class BodySizeLimitMiddleware:
    """Small bodies everywhere; large ones only on listed routes, and only with a token.

    `large_paths` maps "METHOD /path" to its own limit. `token_check` returns True for a
    bearer token that is signed and not expired (no database lookup: the endpoint still
    checks revocation).
    """

    def __init__(
        self,
        app: ASGIApp,
        max_bytes: int,
        message: str,
        large_paths: dict[str, int] | None = None,
        large_message: str = "",
        token_check: Callable[[str], bool] | None = None,
    ) -> None:
        self.app = app
        self.max_bytes = max_bytes
        self.message = message
        self.large_paths = large_paths or {}
        self.large_message = large_message or message
        self.token_check = token_check

    async def _send(self, send: Send, status: int, body: bytes) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                    (b"connection", b"close"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        route = f"{scope.get('method', '')} {scope.get('path', '')}"
        limit, message = self.max_bytes, self.message
        headers = dict(scope.get("headers") or [])
        if route in self.large_paths:
            limit, message = self.large_paths[route], self.large_message
            if self.token_check is not None:
                auth = headers.get(b"authorization", b"").decode("latin-1")
                scheme, _, token = auth.partition(" ")
                if scheme.lower() != "bearer" or not self.token_check(token):
                    detail = "Phiên đăng nhập không hợp lệ hoặc đã hết hạn"
                    await self._send(send, *_json(401, detail))
                    return
        declared = headers.get(b"content-length")
        if declared is not None and declared.isdigit() and int(declared) > limit:
            await self._send(send, *_json(413, message))
            return

        received = 0
        started = False

        async def limited_receive() -> Message:
            nonlocal received
            event = await receive()
            if event["type"] == "http.request":
                received += len(event.get("body", b""))
                if received > limit:
                    raise _TooLarge(413, message)
            return event

        async def tracking_send(event: Message) -> None:
            nonlocal started
            if event["type"] == "http.response.start":
                started = True
            await send(event)

        try:
            await self.app(scope, limited_receive, tracking_send)
        except _TooLarge:
            if not started:
                await self._send(send, *_json(413, message))


def valid_token(decode: Callable[[str], object]) -> Callable[[str], bool]:
    def check(token: str) -> bool:
        try:
            decode(token)
        except (jwt.PyJWTError, KeyError, TypeError, ValueError):
            return False
        return True

    return check
