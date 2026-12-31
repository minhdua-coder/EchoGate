"""Chuyển tiếp HTTP: /<route>/<đường dẫn> -> <upstream>/<đường dẫn>, stream cả hai chiều."""

import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from urllib.parse import unquote, unquote_to_bytes

import anyio
import httpx
from starlette.datastructures import Headers
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.types import Message, Receive, Scope, Send

from .azure_blob import blob_path, download_key, is_download, replayed
from .cache import Cache, Entry, cache_control, lifetime, request_key, resource_key
from .compare import key_parts
from .config import LITELLM_URL, Route
from .files import StoredFile
from .headers import ORIGIN_ONLY, request_headers, response_headers
from .llm import Call, StreamEnd, parse_call, plain_encoding, read_output, stored_headers
from .masking import Masker
from .recorder import Captured, Exchange, Recorder
from .replay import SCOPE_KEY, Original, Replay, Upload
from .tls import explain

logger = logging.getLogger("echogate")

_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})
_CACHE_HEADER = b"x-echogate-cache"
_NOT_REPLAYED = ORIGIN_ONLY | {b"age"}  # Bản lưu từ trước có thể còn ORIGIN_ONLY.
_MAX_LLM_INPUT = 32 * 1024 * 1024  # Prompt có thể kèm ảnh, PDF.

_DRAIN_SECONDS = 2

Fail = Callable[[int, str, str], Awaitable[None]]


def _error(status: int, code: str, message: str) -> JSONResponse:
    # Header này giúp phân biệt lỗi do cổng sinh ra với lỗi do upstream trả về.
    return JSONResponse(
        {"error": {"code": code, "message": message}}, status, {"x-echogate-error": code}
    )


def _has_body(headers: Headers) -> bool:
    return "transfer-encoding" in headers or headers.get("content-length", "0") != "0"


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


def _is_complete(call: Call, headers: httpx.Headers, body: bytes) -> bool:
    """LLM có thể trả 200 rồi báo lỗi giữa chừng, bản như vậy không được cache."""
    try:
        text = httpx.Response(200, headers=headers, content=body).text
    except httpx.DecodingError:
        return False
    output = read_output(call, text)
    return output is not None and output.complete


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
        replay: Replay | None = scope.get(SCOPE_KEY)
        if replay:
            exchange.replay_of, exchange.saved = replay.of, replay.saved
        upload = Upload(_has_body(Headers(scope=scope)))
        receive = self._watched(receive, upload, exchange.request)

        async def fail(status: int, code: str, message: str) -> None:
            exchange.status, exchange.error = status, code
            # Lỗi trước khi đọc body: nhận nốt để log có đủ và thực hiện lại được.
            with anyio.move_on_after(_DRAIN_SECONDS):
                while self._recorder and upload.wanted:
                    if (await receive())["type"] == "http.disconnect":
                        break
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
                if (body := upload.body) is not None:
                    exchange.original = Original(
                        scope["method"], raw_path, scope["query_string"], scope["headers"], body
                    )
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
        body = request.stream() if _has_body(request.headers) else None

        exchange.parts = key_parts(route, path, query, headers)

        key = call = download = None
        control = cache_control(request.headers.get("cache-control", ""))
        cacheable = self._cache.active(route, request.method) and "no-store" not in control
        exchange.why = self._why_not(route, request.method, control)
        if route.azure_blob:
            if cacheable and is_download(request.method, path, query):
                key = download_key(route, path, query, headers)
                exchange.cache = "miss"
            elif cacheable:
                exchange.why = "other_call"
        elif cacheable or (route.llm and request.method == "POST"):
            limit = self._cache.max_entry_bytes
            if route.llm:
                limit = max(limit, _MAX_LLM_INPUT)
            head, complete = b"", True
            if body is not None:
                try:
                    head, complete = await _read_up_to(body, limit)
                except ClientDisconnect:
                    exchange.error = "client_disconnected"
                    return
                body = _chain(head, body)
            if complete and route.llm:
                call = parse_call(
                    request.method, unquote(path.decode("latin-1")), query.decode("latin-1"), head
                )
                if cacheable and call is None:
                    cacheable, exchange.why = False, "other_call"
            if not complete and cacheable:
                exchange.why = "body_too_large"
            if complete and cacheable:
                key = request_key(route, request.method, target, headers, head)
                exchange.cache = "miss"
                if call:
                    exchange.llm_key = key
                    await self._cache.remember_input(key, call)
        if key:
            if exchange.replay_of is not None:
                exchange.why = "replay"  # Bấm thực hiện lại là để có kết quả mới.
            elif (
                "no-cache" in control
                or control.get("max-age") == "0"
                or "no-cache" in request.headers.get("pragma", "").lower()
            ):
                exchange.why = "no_cache"
            exchange.kept = "incomplete"  # Tới khi lưu xong.
        if key and not exchange.why:
            if route.azure_blob:
                if stored := await self._cache.files.get(key):
                    await self._reply_from_file(stored, exchange, scope, receive, send)
                    return
            elif entry := await self._cache.get(key):
                await self._reply_from_cache(entry, exchange, scope, receive, send)
                return

        blob = blob_path(path) if route.azure_blob else None
        writes = request.method not in _SAFE_METHODS and request.method not in route.cache_methods
        if blob and key:
            download = self._cache.files.download(key, route.name, blob)
        started = time.perf_counter()
        # Tạo Request trực tiếp thay vì qua client.build_request để httpx không thêm
        # User-Agent, Accept-Encoding hay cookie của người dùng khác.
        upstream_request = httpx.Request(
            request.method,
            base.copy_with(raw_path=target),
            headers=plain_encoding(headers) if route.llm else headers,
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
        if route.upstream != LITELLM_URL:
            # Lấy từ chính request sắp gửi, nên có cả Host và Transfer-Encoding do httpx thêm.
            origin = f"{base.scheme}://{base.netloc.decode('ascii')}"
            exchange.sent = origin + target.decode("latin-1"), upstream_request.headers.raw
        upstream = None
        try:
            upstream = await self._client.send(upstream_request, stream=True)
        except ClientDisconnect:
            exchange.error = "client_disconnected"
            return
        except httpx.TransportError as exc:
            status, code, message = explain(exc)
            logger.warning("route %s: %s (%r)", route.name, message, exc)
            exchange.kept = exchange.kept and "status"
            await fail(status, code, message)
            return
        finally:
            if upstream is None and blob:
                with anyio.CancelScope(shield=True):
                    if download:
                        await download.close()
                    if writes:  # Đứt giữa chừng thì không biết Azure đã ghi hay chưa.
                        await self._cache.files.forget(route.name, blob)

        exchange.ttfb_ms = (time.perf_counter() - started) * 1000
        exchange.status = upstream.status_code
        # Chỉ xoá khi đọc hết. StreamingResponse không báo gì khi client bỏ đi giữa chừng.
        exchange.error = "client_disconnected"

        resource = resource_key(route, path)
        ttl = self._cache.ttl_for(route)
        length = upstream.headers.get("content-length")
        refused = None
        if blob:
            pass  # File được lưu riêng, bên dưới.
        elif not route.llm:
            ttl, refused = lifetime(upstream.status_code, upstream.headers, ttl)
        elif upstream.status_code != 200:
            ttl, refused = 0, "status"
        if key:
            exchange.ttl, exchange.kept = ttl, refused or exchange.kept
        # Với LLM, header như Cache-Control và Set-Cookie của nhà cung cấp là dành cho trình duyệt
        # và tường lửa của họ, không nói gì về câu trả lời, nên không dùng để quyết định.
        # Bản sao để lưu cache, None khi không lưu hoặc đã lưu xong.
        copy = bytearray() if key and ttl > 0 and not blob else None

        async def store() -> None:
            nonlocal copy
            if copy is not None:
                data, copy = bytes(copy), None
                kept = reply_headers
                if call:
                    if not _is_complete(call, upstream.headers, data):
                        return
                    kept = stored_headers(reply_headers)
                saved = await self._cache.put(key, resource, kept, data, ttl)
                exchange.kept = "saved" if saved else "full" if saved is False else "error"

        ending = StreamEnd(call if upstream.status_code == 200 else None)

        async def reply() -> AsyncIterator[bytes]:
            nonlocal copy
            async for chunk in upstream.aiter_raw():
                exchange.response.add(chunk)
                if download:
                    await download.add(chunk)
                if copy is not None:
                    copy += chunk
                    if len(copy) > self._cache.max_entry_bytes:
                        copy, exchange.kept = None, "too_large"
                    elif str(len(copy)) == length:
                        # Lưu trước khi gửi đoạn cuối, để client hỏi lại ngay là có cache.
                        await store()
                if ending.seen(chunk):
                    await store()
                    exchange.error = None  # Ứng dụng ngắt từ đây trở đi cũng đã nhận đủ.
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
        if route.llm:
            # Cookie của tường lửa trước LLM. Ứng dụng gửi lại nó sẽ thành một người gọi khác.
            reply_headers = [(n, v) for n, v in reply_headers if n != b"set-cookie"]
        response.raw_headers = exchange.response.headers = [
            *reply_headers,
            *([(_CACHE_HEADER, b"miss")] if key else []),
        ]
        try:
            if blob:
                # 412 là khi các đoạn đã lưu thuộc bản cũ, còn Azure đã có bản mới.
                if writes or (request.method == "GET" and upstream.status_code in (404, 412)):
                    await self._cache.files.forget(route.name, blob)
                if download:
                    if upstream.status_code not in (200, 206):
                        exchange.kept = "status"
                    elif not length:
                        exchange.kept = "no_length"
                    elif int(length) > self._cache.files.max_total_bytes:
                        exchange.kept = "too_large"
                    else:
                        await download.begin(upstream.status_code, reply_headers, int(length), ttl)
            elif not route.llm and writes and upstream.status_code < 400:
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
                if download:
                    if download.saved:
                        exchange.kept = "saved"
                    elif exchange.kept == "incomplete" and exchange.error is None:
                        exchange.kept = "error"
                    await download.close()
                await upstream.aclose()

    def _why_not(self, route: Route, method: str, control: Mapping[str, str]) -> str | None:
        if not self._cache.enabled:
            return "off"
        if not self._cache.routes[route.name]:
            return "route_off"
        if method not in route.cache_methods:
            return "other_call" if route.llm or route.azure_blob else "method"
        return "no_store" if "no-store" in control else None

    async def _reply_from_file(
        self, stored: StoredFile, exchange: Exchange, scope: Scope, receive: Receive, send: Send
    ) -> None:
        exchange.cache, exchange.status, exchange.kept = "hit", stored.status, None
        exchange.error = "client_disconnected"

        async def reply() -> AsyncIterator[bytes]:
            async for chunk in stored.chunks():
                exchange.response.add(chunk)
                yield chunk
            exchange.error = None

        kept = replayed(stored.headers, scope["headers"])
        response = StreamingResponse(reply(), stored.status)
        response.raw_headers = exchange.response.headers = [
            *((name, value) for name, value in kept if name not in _NOT_REPLAYED),
            (b"age", b"%d" % stored.age),
            (_CACHE_HEADER, b"hit"),
        ]
        try:
            await response(scope, receive, send)
        finally:
            stored.file.close()

    async def _reply_from_cache(
        self, entry: Entry, exchange: Exchange, scope: Scope, receive: Receive, send: Send
    ) -> None:
        exchange.cache, exchange.status, exchange.kept = "hit", 200, None
        response = Response(entry.body, 200)
        response.raw_headers = exchange.response.headers = [
            *((name, value) for name, value in entry.headers if name not in _NOT_REPLAYED),
            (b"age", b"%d" % entry.age),
            (_CACHE_HEADER, b"hit"),
        ]
        exchange.response.add(entry.body)
        await response(scope, receive, send)

    @staticmethod
    def _watched(receive: Receive, upload: Upload, captured: Captured) -> Receive:
        async def watched() -> Message:
            message = await receive()
            upload.add(message)
            if message["type"] == "http.request":
                captured.add(message.get("body", b""))
            return message

        return watched
