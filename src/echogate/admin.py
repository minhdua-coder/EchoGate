"""Trang web xem log, bật tắt cache, và các API đứng sau nó, dưới /_echogate."""

import ipaddress
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

import anyio.to_thread
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi import Path as PathParam
from fastapi.responses import FileResponse, RedirectResponse
from pydantic import BaseModel, StrictBool

from .cache import Cache
from .config import Config
from .logs import LogReader

_UI = Path(__file__).parent / "ui"
# Khai báo kiểu tại đây vì trên Windows, kiểu của .js lấy từ registry và có thể sai.
_FILES = {
    "": ("index.html", "text/html"),
    "app.js": ("app.js", "text/javascript"),
    "style.css": ("style.css", "text/css"),
}
_UI_HEADERS = {
    "cache-control": "no-cache",
    "content-security-policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self';"
        " img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
    "referrer-policy": "no-referrer",
    "x-content-type-options": "nosniff",
}


class Switch(BaseModel):
    enabled: StrictBool


def admin_router(config: Config, cache: Cache) -> APIRouter:
    logs = LogReader(config.log.path) if config.log.enabled else None

    def check_host(request: Request, response: Response) -> None:
        """Chặn DNS rebinding: trang web lạ trỏ tên miền của nó về 127.0.0.1 để đọc log.

        Trình duyệt khi đó gửi Host là tên miền lạ, còn địa chỉ IP thì không giả được kiểu này.
        """
        response.headers["cache-control"] = "no-store"
        try:
            host = urlsplit("//" + request.headers.get("host", "")).hostname or ""
            if host in ("localhost", config.host.lower()):
                return
            ipaddress.ip_address(host)
        except ValueError:
            raise HTTPException(
                403, "Hãy mở bằng localhost hoặc địa chỉ IP, không dùng tên miền."
            ) from None

    router = APIRouter(prefix="/_echogate", dependencies=[Depends(check_host)])

    def reader() -> LogReader:
        if logs is None:
            raise HTTPException(409, "Log đang tắt trong cấu hình ([log] enabled = false).")
        return logs

    Logs = Annotated[LogReader, Depends(reader)]

    @router.get("/logs")
    async def search_logs(
        logs: Logs,
        q: str = "",
        route: str | None = None,
        cache: Literal["hit", "miss", "bypass"] | None = None,
        failed: bool = False,
        before: Annotated[int | None, Query(ge=0, lt=2**63)] = None,
        after: Annotated[int, Query(ge=0, lt=2**62)] = 0,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
    ) -> dict[str, object]:
        return await anyio.to_thread.run_sync(
            lambda: logs.search(
                text=q.strip(), route=route, cache=cache, failed=failed,
                before=before, after=after, limit=limit,
            )
        )  # fmt: skip

    @router.get("/logs/{id}")
    async def one_log(
        logs: Logs, id: Annotated[int, PathParam(ge=0, lt=2**63)]
    ) -> dict[str, object]:
        if (row := await anyio.to_thread.run_sync(logs.get, id)) is None:
            raise HTTPException(404, "Không có dòng log này.")
        return row

    @router.get("/stats")
    async def stats(logs: Logs) -> dict[str, object]:
        return await anyio.to_thread.run_sync(logs.stats)

    # Chỉ dùng PUT và DELETE để đổi trạng thái: trang web lạ mở trong trình duyệt không gửi được
    # hai method này tới cổng nếu không được CORS cho phép.
    @router.get("/cache")
    async def cache_status() -> dict[str, object]:
        routes = {
            name: {
                "enabled": cache.routes[name],
                "ttl": cache.ttl_for(route),
                "methods": route.cache_methods,
            }
            for name, route in config.routes.items()
        }
        return {"enabled": cache.enabled, "routes": routes, **await cache.stats()}

    @router.put("/cache")
    async def switch_cache(switch: Switch) -> dict[str, object]:
        cache.enabled = switch.enabled
        return await cache_status()

    @router.put("/cache/{route}")
    async def switch_route_cache(route: str, switch: Switch) -> dict[str, object]:
        if route not in cache.routes:
            raise HTTPException(404, "Không có route này trong cấu hình EchoGate.")
        cache.routes[route] = switch.enabled
        return await cache_status()

    @router.delete("/cache")
    async def clear_cache() -> dict[str, int]:
        return {"deleted": await cache.clear()}

    @router.get("", include_in_schema=False)
    async def add_slash() -> RedirectResponse:
        return RedirectResponse("/_echogate/")

    def serve(path: str, name: str, media_type: str) -> None:
        @router.get(f"/{path}")
        async def ui_file() -> FileResponse:
            return FileResponse(_UI / name, media_type=media_type, headers=_UI_HEADERS)

    for path, (name, media_type) in _FILES.items():
        serve(path, name, media_type)
    return router
