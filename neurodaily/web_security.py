"""HTTP boundary shared by local and password-protected workspaces."""
from __future__ import annotations

import base64
from collections import deque
from hashlib import sha256
from hmac import compare_digest
from time import monotonic
from urllib.parse import urlsplit

from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse

BODY_LIMIT = 256 * 1024
LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_WRITES = {"POST", "PUT", "PATCH", "DELETE"}
_RATE_LIMITS = {"/api/ai/test": 6, "/api/push/test": 6, "/api/optimization/messages": 12, "/api/run": 12}


class RequestPolicy:
    def __init__(self, app, *, password=None, allowed_hosts=None, public_origin=None):
        self.app = app
        self.credential = sha256(f"neurodaily:{password}".encode()).digest() if password else None
        self.allowed_hosts = allowed_hosts
        self.public_origin = public_origin
        self.attempts: dict[str, deque] = {}

    def _limited(self, path: str, limit: int) -> bool:
        """Allow at most one window of calls per operation and process."""
        now = monotonic()
        recent = self.attempts.setdefault(path, deque())
        while recent and recent[0] <= now - 60:
            recent.popleft()
        if len(recent) >= limit:
            return True
        recent.append(now)
        return False

    def _authorized(self, header: str) -> bool:
        scheme, _, encoded = header.partition(" ")
        if scheme.lower() != "basic" or not 0 < len(encoded) <= 2048:
            return False
        try:
            supplied = base64.b64decode(encoded, validate=True)
        except ValueError:
            return False
        return compare_digest(sha256(supplied).digest(), self.credential)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = Headers(scope=scope)
        host = headers.get("host", "").lower()
        try:
            hostname = urlsplit("//" + host).hostname
        except ValueError:
            hostname = None
        if self.allowed_hosts is not None and hostname not in self.allowed_hosts:
            return await JSONResponse({"error": "unrecognized workspace host"}, 400)(scope, receive, send)
        if self.credential and not self._authorized(headers.get("authorization", "")):
            if self._limited("authentication", 20):
                return await self._retry(scope, receive, send)
            response = JSONResponse({"error": "workspace authentication required"}, 401, headers={
                "WWW-Authenticate": 'Basic realm="NeuroDaily", charset="UTF-8"', "Cache-Control": "no-store",
            })
            return await response(scope, receive, send)

        async def prevent_caching(message):
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["Cache-Control"] = "no-store"
            await send(message)

        send_response = prevent_caching if self.credential else send
        if scope["method"] not in _WRITES:
            return await self.app(scope, receive, send_response)

        origin = headers.get("origin")
        site = headers.get("sec-fetch-site")
        expected = self.public_origin or f"{scope['scheme']}://{host}"
        if (site and site not in {"same-origin", "none"}) or (origin is not None and origin != expected):
            return await JSONResponse({"error": "cross-site request blocked"}, 403)(scope, receive, send)
        path = scope["path"].rstrip("/")
        if path in _RATE_LIMITS and self._limited(path, _RATE_LIMITS[path]):
            return await self._retry(scope, receive, send)
        length = headers.get("content-length")
        if length is not None and (not length.isascii() or not length.isdecimal()):
            return await JSONResponse({"error": "invalid content length"}, 400)(scope, receive, send)
        if length and (len(length) > 10 or int(length) > BODY_LIMIT):
            return await self._too_large(scope, receive, send)
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            if len(body) + len(chunk) > BODY_LIMIT:
                return await self._too_large(scope, receive, send)
            body.extend(chunk)
            if not message.get("more_body"):
                break

        async def replay():
            nonlocal body
            if body is None:
                return await receive()
            message = {"type": "http.request", "body": bytes(body), "more_body": False}
            body = None
            return message

        return await self.app(scope, replay, send_response)

    @staticmethod
    async def _too_large(scope, receive, send):
        await JSONResponse({"error": "request body exceeds 256 KB"}, 413)(scope, receive, send)

    @staticmethod
    async def _retry(scope, receive, send):
        await JSONResponse({"error": "too many requests"}, 429, headers={"Retry-After": "60"})(scope, receive, send)
