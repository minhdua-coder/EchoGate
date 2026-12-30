"""Chuyển tiếp HTTP: /<route>/<đường dẫn> -> <upstream>/<đường dẫn>, stream cả hai chiều."""

import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from urllib.parse import unquote_to_bytes

import anyio
import httpx
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.types import Receive, Scope, Send

from .cache import Cache, Entry, cache_control, lifetime, request_key, resource_key
from .config import Route
from .headers import request_headers, response_headers
from .masking import Masker
from .recorder import Captured, Exchange, Recorder

logger = logging.getLogger("echogate")

_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})
_CACHE_HEADER = b"x-echogate-cache"

Fail = Callable[[int, str, str], Awaitable[None]]


def _error(status: int, code: str, message: str) -> JSONResponse:
    # Header này giúp phân biệt lỗi do cổng sinh ra với lỗi do upstream trả về.
    return JSONResponse(
        {"error": {"code": code, "message": message}}, status, {"x-echogate-error": code}
    )


def _has_dot_segment(raw_path: bytes) -> bool:
    segments = unquote_to_bytes(raw_path).replace(b"\\", b"/").split(b"/")
    return b".." in segments or b"." in segments


async def _read_up_to(body: AsyncIterator[bytes], limit: int) -> tuple[bytes, bool]:
    """Trả về (phần đã đọc, đã hết body)."""
    data = bytearray()
    async for chunk in body:
        data += chunk
        if len(data) > limit:
            return bytes(data), False
    return bytes(data), True


async def _chain(head: bytes, rest: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
    if head:
        yield head
    async for chunk in rest:
        yield chunk


class HttpProxy:
    """Ứng dụng ASGI nhận mọi method. `client` do nơi gọi tạo và đóng."""

    def __init__(
        self,
        routes: Mapping[str, Route],
        client: httpx.AsyncClient,
        cache: Cache,
        recorder: Recorder | None = None,
    ) -> None:
        self._routes = routes
        self._client = client
        self._cache = cache
        self._recorder = recorder
        self._masker = Masker()  # Cho dòng log trên terminal.

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1000})
            return

        started = time.perf_counter()
        raw_path: bytes = scope["raw_path"]
        name, slash, rest = raw_path.removeprefix(b"/").partition(b"/")
        route = self._routes.get(name.decode("latin-1"))
        limit = self._recorder.max_body_bytes if self._recorder else 0
        exchange = Exchange(
            started_at=time.time(),
            route=route.name if route else None,
            method=scope["method"],
            path=raw_path.decode("latin-1"),
            query=scope["query_string"].decode("latin-1"),
            request=Captured(limit, scope["headers"]),
            response=Captured(limit),
        )

        async def fail(status: int, code: str, message: str) -> None:
            exchange.status, exchange.error = status, code
            await _error(status, code, message)(scope, receive, send)

        try:
            if route is None:
                await fail(404, "unknown_route", "Không có route này trong cấu hình EchoGate.")
            elif _has_dot_segment(rest):
                await fail(400, "invalid_path", "Đường dẫn không được chứa '.' hoặc '..'.")
            else:
                await self._forward(route, slash + rest, exchange, fail, scope, receive, send)
        except BaseException:
            exchange.error = exchange.error or "internal_error"
            raise
        finally:
            exchange.duration_ms = (time.perf_counter() - started) * 1000
            if self._recorder:
                self._recorder.record(exchange)
            # Không ghi query string vì có thể chứa token.
            logger.info(
                "%s %s -> %s%s%s (%.0f ms)",
                exchange.method,
                self._masker.text(exchange.path),
                exchange.status or "-",
                f" {exchange.error}" if exchange.error else "",
                " (cache)" if exchange.cache == "hit" else "",
                exchange.duration_ms,
            )

    async def _forward(
        self,
        route: Route,
        path: bytes,
        exchange: Exchange,
        fail: Fail,
        scope: Scope,
        receive: Receive,
        send: Send,
    ) -> None:
        request = Request(scope, receive)
        base = httpx.URL(route.upstream)
        target = (base.raw_path.rstrip(b"/") + path) or b"/"
        if query := scope["query_string"]:
            target += b"?" + query
        headers = request_headers(scope["headers"])
        body = self._request_body(request, exchange.request)

        key = None
        control = cache_control(request.headers.get("cache-control", ""))
        if self._cache.active(route, request.method) and "no-store" not in control:
            head, complete = b"", True
            if body is not None:
                try:
                    head, complete = await _read_up_to(body, self._cache.max_entry_bytes)
                except ClientDisconnect:
                    exchange.error = "client_disconnected"
                    return
                body = _chain(head, body)
            if complete:
                key = request_key(route, request.method, target, headers, head)
                exchange.cache = "miss"
        if key and not (
            "no-cache" in control
            or control.get("max-age") == "0"
            or "no-cache" in request.headers.get("pragma", "").lower()
        ):
            if entry := await self._cache.get(key):
                await self._reply_from_cache(entry, exchange, scope, receive, send)
                return

        started = time.perf_counter()
        # Tạo Request trực tiếp thay vì qua client.build_request để httpx không thêm
        # User-Agent, Accept-Encoding hay cookie của người dùng khác.
        upstream_request = httpx.Request(
            request.method,
            base.copy_with(raw_path=target),
            headers=headers,
            content=body,
            extensions={
                "target": target,  # Gửi đúng từng byte client gửi, httpx không mã hoá lại.
                "timeout": {
                    "connect": route.connect_timeout,
                    "read": route.read_timeout,
                    "write": route.read_timeout,
                    "pool": route.connect_timeout,
                },
            },
        )
        try:
            upstream = await self._client.send(upstream_request, stream=True)
        except ClientDisconnect:
            exchange.error = "client_disconnected"
            return
        except httpx.TimeoutException as exc:
            logger.warning("route %s: upstream quá hạn (%s)", route.name, type(exc).__name__)
            await fail(504, "upstream_timeout", "Upstream không phản hồi kịp.")
            return
        except httpx.TransportError as exc:
            logger.warning("route %s: không gọi được upstream (%r)", route.name, exc)
            await fail(502, "upstream_unreachable", "Không kết nối được tới upstream.")
            return

        exchange.ttfb_ms = (time.perf_counter() - started) * 1000
        exchange.status = upstream.status_code
        # Chỉ xoá khi đọc hết. StreamingResponse không báo gì khi client bỏ đi giữa chừng.
        exchange.error = "client_disconnected"

        resource = resource_key(route, path)
        ttl = lifetime(upstream.status_code, upstream.headers, self._cache.ttl_for(route))
        # Bản sao để lưu cache, None khi không lưu hoặc đã lưu xong.
        copy = bytearray() if key and ttl > 0 else None
        length = upstream.headers.get("content-length")

        async def store() -> None:
            nonlocal copy
            if copy is not None:
                data, copy = bytes(copy), None
                await self._cache.put(key, resource, reply_headers, data, ttl)

        async def reply() -> AsyncIterator[bytes]:
            nonlocal copy
            async for chunk in upstream.aiter_raw():
                exchange.response.add(chunk)
                if copy is not None:
                    copy += chunk
                    if len(copy) > self._cache.max_entry_bytes:
                        copy = None
                    elif str(len(copy)) == length:
                        # Lưu trước khi gửi đoạn cuối, để client hỏi lại ngay là có cache.
                        await store()
                yield chunk
            await store()
            exchange.error = None

        response = StreamingResponse(reply(), upstream.status_code)
        reply_headers = response_headers(
            upstream.headers.raw,
            status=upstream.status_code,
            request_url=str(upstream_request.url),
            upstream=route.upstream,
            route=route.name,
        )
        response.raw_headers = exchange.response.headers = [
            *reply_headers,
            *([(_CACHE_HEADER, b"miss")] if key else []),
        ]
        try:
            if (
                request.method not in _SAFE_METHODS
                and request.method not in route.cache_methods
                and upstream.status_code < 400
            ):
                # Vừa ghi vào tài nguyên này thì bản đọc đã lưu không còn đúng.
                await self._cache.forget(resource)
            await response(scope, receive, send)
        except* httpx.TransportError as group:
            # Header đã gửi nên không đổi được status. Dừng giữa chừng để uvicorn cắt kết nối,
            # nhờ đó client biết phản hồi bị thiếu thay vì tưởng là đã đủ.
            logger.warning("route %s: đứt khi đang stream (%r)", route.name, group.exceptions[0])
            exchange.error = "upstream_disconnected"
        finally:
            with anyio.CancelScope(shield=True):
                await upstream.aclose()

    async def _reply_from_cache(
        self, entry: Entry, exchange: Exchange, scope: Scope, receive: Receive, send: Send
    ) -> None:
        exchange.cache, exchange.status = "hit", 200
        response = Response(entry.body, 200)
        response.raw_headers = exchange.response.headers = [
            *((name, value) for name, value in entry.headers if name != b"age"),
            (b"age", b"%d" % entry.age),
            (_CACHE_HEADER, b"hit"),
        ]
        exchange.response.add(entry.body)
        await response(scope, receive, send)

    @staticmethod
    def _request_body(request: Request, captured: Captured) -> AsyncIterator[bytes] | None:
        if (
            "transfer-encoding" not in request.headers
            and request.headers.get("content-length", "0") == "0"
        ):
            return None

        async def body() -> AsyncIterator[bytes]:
            async for chunk in request.stream():
                captured.add(chunk)
                yield chunk

        return body()
