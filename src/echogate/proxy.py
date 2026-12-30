"""Chuyển tiếp HTTP: /<route>/<đường dẫn> -> <upstream>/<đường dẫn>, stream cả hai chiều."""

import logging
import time
from collections.abc import Mapping
from urllib.parse import unquote_to_bytes

import anyio
import httpx
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, StreamingResponse
from starlette.types import Receive, Scope, Send

from .config import Route
from .headers import request_headers, response_headers

logger = logging.getLogger("echogate")


def _error(status: int, code: str, message: str) -> JSONResponse:
    # Header này giúp phân biệt lỗi do cổng sinh ra với lỗi do upstream trả về.
    return JSONResponse(
        {"error": {"code": code, "message": message}}, status, {"x-echogate-error": code}
    )


def _has_dot_segment(raw_path: bytes) -> bool:
    segments = unquote_to_bytes(raw_path).replace(b"\\", b"/").split(b"/")
    return b".." in segments or b"." in segments


class HttpProxy:
    """Ứng dụng ASGI nhận mọi method. `client` do nơi gọi tạo và đóng."""

    def __init__(self, routes: Mapping[str, Route], client: httpx.AsyncClient) -> None:
        self._routes = routes
        self._client = client

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1000})
            return

        started = time.perf_counter()
        raw_path: bytes = scope["raw_path"]
        name, slash, rest = raw_path.removeprefix(b"/").partition(b"/")
        route = self._routes.get(name.decode("latin-1"))
        status: int | str
        if route is None:
            response = _error(404, "unknown_route", "Không có route này trong cấu hình EchoGate.")
            await response(scope, receive, send)
            status = 404
        elif _has_dot_segment(rest):
            response = _error(400, "invalid_path", "Đường dẫn không được chứa '.' hoặc '..'.")
            await response(scope, receive, send)
            status = 400
        else:
            status = await self._forward(route, slash + rest, scope, receive, send)

        # Không ghi query string vì có thể chứa token.
        logger.info(
            "%s %s -> %s (%.0f ms)",
            scope["method"],
            raw_path.decode("latin-1"),
            status,
            (time.perf_counter() - started) * 1000,
        )

    async def _forward(
        self, route: Route, path: bytes, scope: Scope, receive: Receive, send: Send
    ) -> int | str:
        request = Request(scope, receive)
        upstream_request = self._build_request(route, path, request)
        try:
            upstream = await self._client.send(upstream_request, stream=True)
        except ClientDisconnect:
            return "client ngắt kết nối"
        except httpx.TimeoutException as exc:
            logger.warning("route %s: upstream quá hạn (%s)", route.name, type(exc).__name__)
            await _error(504, "upstream_timeout", "Upstream không phản hồi kịp.")(
                scope, receive, send
            )
            return 504
        except httpx.TransportError as exc:
            logger.warning("route %s: không gọi được upstream (%r)", route.name, exc)
            await _error(502, "upstream_unreachable", "Không kết nối được tới upstream.")(
                scope, receive, send
            )
            return 502

        response = StreamingResponse(upstream.aiter_raw(), upstream.status_code)
        response.raw_headers = response_headers(
            upstream.headers.raw,
            status=upstream.status_code,
            request_url=str(upstream_request.url),
            upstream=route.upstream,
            route=route.name,
        )
        status: int | str = upstream.status_code
        try:
            await response(scope, receive, send)
        except* httpx.TransportError as group:
            # Header đã gửi nên không đổi được status. Dừng giữa chừng để uvicorn cắt kết nối,
            # nhờ đó client biết phản hồi bị thiếu thay vì tưởng là đã đủ.
            logger.warning("route %s: đứt khi đang stream (%r)", route.name, group.exceptions[0])
            status = f"{upstream.status_code}, đứt giữa chừng"
        finally:
            with anyio.CancelScope(shield=True):
                await upstream.aclose()
        return status

    def _build_request(self, route: Route, path: bytes, request: Request) -> httpx.Request:
        base = httpx.URL(route.upstream)
        target = (base.raw_path.rstrip(b"/") + path) or b"/"
        if query := request.scope["query_string"]:
            target += b"?" + query
        has_body = (
            "transfer-encoding" in request.headers
            or request.headers.get("content-length", "0") != "0"
        )
        # Tạo Request trực tiếp thay vì qua client.build_request để httpx không thêm
        # User-Agent, Accept-Encoding hay cookie của người dùng khác.
        return httpx.Request(
            request.method,
            base.copy_with(raw_path=target),
            headers=request_headers(request.scope["headers"]),
            content=request.stream() if has_body else None,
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
