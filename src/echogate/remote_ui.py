"""Cho giao diện đặt ở trang web khác (GitHub Pages) gọi API /_echogate của cổng.

Mọi trang GitHub Pages của một tài khoản có chung origin, nên chỉ xét origin thì trang nào trong số
đó cũng đọc được log. Vì vậy còn cần một khoá. Khoá chỉ được trao khi người dùng tự mở giao diện từ
cổng, nằm trong phần # của địa chỉ (không gửi tới máy chủ nào) và đổi mỗi lần cổng khởi động.
"""

import secrets
from urllib.parse import urlencode, urlsplit

from fastapi import HTTPException, Request
from fastapi.responses import RedirectResponse
from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

KEY_HEADER = "x-echogate-key"
# Giao diện chỉ được phép gọi tới hai tên này, theo connect-src trong ui/index.html.
LOOPBACK = ("127.0.0.1", "localhost")


class RemoteUI:
    def __init__(self, url: str) -> None:
        self.url = url
        parts = urlsplit(url)
        self.origin = f"{parts.scheme}://{parts.netloc}".lower()
        self.key = secrets.token_urlsafe(32)

    def open(self, request: Request) -> RedirectResponse:
        """Chuyển sang giao diện, kèm địa chỉ cổng và khoá."""
        if request.url.hostname not in LOOPBACK:
            raise HTTPException(403, "Hãy mở bằng 127.0.0.1 hoặc localhost.")
        headers = {
            "cache-control": "no-store",
            "referrer-policy": "no-referrer",
            # Trang đã mở cửa sổ này (nếu có) không giữ được liên kết để đọc khoá.
            "cross-origin-opener-policy": "same-origin",
        }
        # Trang web khác không được tự mở địa chỉ này để lấy khoá: chỉ nhận khi người dùng gõ địa
        # chỉ, mở dấu trang, hoặc bấm nút trong trang của cổng.
        if (
            request.headers.get("sec-fetch-site") not in ("none", "same-origin")
            or request.headers.get("sec-fetch-dest") != "document"
        ):
            return RedirectResponse("/_echogate/", headers=headers)
        gate = f"{request.url.scheme}://{request.url.netloc}"
        fragment = urlencode({"gate": gate, "key": self.key})
        return RedirectResponse(f"{self.url}#{fragment}", headers=headers)


class RemoteUIAccess:
    """Trả CORS cho đúng origin của giao diện, và chỉ khi request có khoá."""

    def __init__(self, app: ASGIApp, ui: RemoteUI) -> None:
        self.app, self.ui = app, ui

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope["path"].startswith("/_echogate/"):
            return await self.app(scope, receive, send)
        headers = Headers(scope=scope)
        if headers.get("origin", "").lower() != self.ui.origin:
            return await self.app(scope, receive, send)

        async def send_cors(message: Message) -> None:
            if message["type"] == "http.response.start":
                found = MutableHeaders(scope=message)
                found["access-control-allow-origin"] = self.ui.origin
                found.add_vary_header("origin")
            await send(message)

        if scope["method"] == "OPTIONS" and "access-control-request-method" in headers:
            response = Response(
                status_code=204,
                headers={
                    "access-control-allow-methods": "GET, PUT, DELETE",
                    "access-control-allow-headers": f"content-type, {KEY_HEADER}",
                    "access-control-max-age": "7200",
                },
            )
            return await response(scope, receive, send_cors)
        given = headers.get(KEY_HEADER, "")
        if not secrets.compare_digest(given.encode(), self.ui.key.encode()):
            response = JSONResponse({"detail": "Cần mở lại giao diện từ cổng."}, 401)
            return await response(scope, receive, send_cors)
        await self.app(scope, receive, send_cors)
