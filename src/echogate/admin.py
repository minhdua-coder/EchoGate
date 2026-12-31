"""Trang web xem log, bật tắt cache, và các API đứng sau nó, dưới /_echogate."""

import ipaddress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

import anyio.to_thread
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi import Path as PathParam
from fastapi.responses import FileResponse, RedirectResponse
from pydantic import AwareDatetime, BaseModel, Field, StrictBool
from starlette.types import ASGIApp

from .cache import Cache, Entry
from .compare import api_of, compare, explain, group, one_api
from .config import Config
from .curl import NoCurl, build_curl
from .llm import Call, OutputError, build_reply, check_output, editable, input_text, read_output
from .logs import LogReader
from .recorder import Recorder
from .remote_ui import RemoteUI
from .replay import CannotReplay, Original, from_log, run
from .usage import usage

_UI = next(
    folder
    # Khi đóng gói, thư mục ui/ ở gốc repo được chép vào trong gói (xem pyproject.toml).
    for folder in (Path(__file__).parent / "ui", Path(__file__).parents[2] / "ui")
    if folder.is_dir()
)
# Khai báo kiểu tại đây vì trên Windows, kiểu của .js lấy từ registry và có thể sai.
_FILES = {
    "": ("index.html", "text/html"),
    "app.js": ("app.js", "text/javascript"),
    "dashboard.js": ("dashboard.js", "text/javascript"),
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


class NewOutput(BaseModel):
    text: str
    ttl: Annotated[float, Field(gt=0, le=10 * 365 * 24 * 3600)] | None  # None: không hết hạn


def admin_router(
    config: Config,
    cache: Cache,
    remote_ui: RemoteUI | None,
    proxy: ASGIApp,
    recorder: Recorder | None,
) -> APIRouter:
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
        blocked = None
        try:
            await original_of(row)
        except CannotReplay as exc:
            blocked = str(exc)
        row["replay"] = {"blocked": blocked}
        row["api"] = row["reason"] = None
        if row["route"] is not None:
            blob = row["route"] in blobs
            row["api"] = api_of(row["path"], blob)
            earlier = await anyio.to_thread.run_sync(same_api, logs, row, blob)
            row |= {name: earlier[-1][name] for name in ("reason", "nearest", "changed")}
        del row["parts"], row["salt"]
        row["llm"] = row.pop("llm_key") is not None
        return row

    blobs = {name for name, route in config.routes.items() if route.azure_blob}

    def same_api(logs: LogReader, row: dict[str, object], blob: bool) -> list[dict[str, object]]:
        rows = logs.recent(route=row["route"], method=row["method"], until=row["id"])
        rows = [each for each in rows if api_of(each["path"], blob) == row["api"]]
        explain(rows)
        return rows

    @router.get("/apis")
    async def list_apis(logs: Logs) -> dict[str, object]:
        """Các lần gọi gần đây, gom theo API."""
        items = await anyio.to_thread.run_sync(lambda: group(logs.recent(), blobs))
        return {"items": items}

    @router.get("/api")
    async def one(
        logs: Logs,
        route: str,
        method: str,
        api: str,
        limit: Annotated[int, Query(ge=1, le=200)] = 100,
    ) -> dict[str, object]:
        def work() -> dict[str, object] | None:
            rows = logs.recent(route=route, method=method)
            return one_api(rows, api, route in blobs, limit)

        if (found := await anyio.to_thread.run_sync(work)) is None:
            raise HTTPException(404, "Không có lần gọi nào gần đây tới API này.")
        known = config.routes.get(route)
        return found | {"special": known is not None and (known.llm or known.azure_blob)}

    @router.get("/compare")
    async def compare_logs(
        logs: Logs,
        a: Annotated[int, Query(ge=0, lt=2**63)],
        b: Annotated[int, Query(ge=0, lt=2**63)],
    ) -> dict[str, object]:
        def work() -> dict[str, object] | None:
            first, second = logs.get(a), logs.get(b)
            if first is None or second is None:
                return None
            route = config.routes.get(second["route"])
            shown = ("id", "started_at", "route", "method", "path", "query", "status", "error",
                     "cache", "duration_ms", "response_bytes")  # fmt: skip
            return {
                "a": {name: first[name] for name in shown},
                "b": {name: second[name] for name in shown},
                "api": second["route"] and api_of(second["path"], second["route"] in blobs),
                **compare(first, second, route),
            }

        if (found := await anyio.to_thread.run_sync(work)) is None:
            raise HTTPException(404, "Không có dòng log này.")
        return found

    async def original_of(row: dict[str, object]) -> Original:
        if recorder and (original := recorder.originals.get(row["id"])):
            return original
        call = None
        if row["llm_key"] is not None:
            call, _ = await cache.llm_call(row["llm_key"])
        return from_log(row, call.body if call else None)

    @router.put("/logs/{id}/replay")
    async def replay(
        logs: Logs, id: Annotated[int, PathParam(ge=0, lt=2**63)]
    ) -> dict[str, object]:
        """Gửi lại request này qua cổng, không lấy từ cache. Trả về khi đã có kết quả."""
        if (row := await anyio.to_thread.run_sync(logs.get, id)) is None:
            raise HTTPException(404, "Không có dòng log này.")
        try:
            original = await original_of(row)
        except CannotReplay as exc:
            raise HTTPException(409, str(exc)) from None
        if (new_id := await run(proxy, original, id)) is None:
            raise HTTPException(500, "Đã thực hiện lại nhưng không ghi được log.")
        return {"id": new_id}

    async def llm_log(
        logs: Logs, id: Annotated[int, PathParam(ge=0, lt=2**63)]
    ) -> tuple[dict[str, object], Call, Entry | None]:
        row = await anyio.to_thread.run_sync(logs.get, id)
        if row is None or row["llm_key"] is None:
            raise HTTPException(404, "Không có lần gọi LLM này.")
        call, entry = await cache.llm_call(row["llm_key"])
        if call is None:
            raise HTTPException(410, "Input gốc đã bị xoá, vì quá 7 ngày hoặc để lấy chỗ.")
        return row, call, entry

    LlmLog = Annotated[tuple[dict[str, object], Call, Entry | None], Depends(llm_log)]

    @router.get("/logs/{id}/llm")
    async def llm_details(found: LlmLog) -> dict[str, object]:
        row, call, entry = found
        output, source = None, None
        if entry:
            output, source = read_output(call, entry.text()), "cache"
        elif row["response_body_state"] == "full" and row["status"] == 200:
            output, source = read_output(call, row["response_body"]), "log"
        route = config.routes.get(row["route"])
        return {
            "model": call.model,
            "stream": bool(call.stream),
            "input": input_text(call),
            "raw": call.body.decode("utf-8", "replace"),
            "editable": editable(call),
            "output": output and output.text,
            "only_text": output is None or output.only_text,
            "source": source if output else None,
            "edited": entry is not None and entry.edited,
            "expires_at": entry and entry.expires_at,
            "active": route is not None and cache.active(route, "POST"),
        }

    @router.put("/logs/{id}/llm")
    async def edit_output(found: LlmLog, new: NewOutput) -> dict[str, object]:
        row, call, _ = found
        if not editable(call):
            raise HTTPException(409, "Kiểu gọi này không có output dạng chữ để sửa.")
        try:
            headers, body = build_reply(call, check_output(call, new.text))
        except OutputError as exc:
            raise HTTPException(422, str(exc)) from None
        headers.append((b"x-echogate-edited", b"1"))
        if not await cache.edit(row["llm_key"], headers, body, new.ttl):
            raise HTTPException(507, "Cache đã đầy, hãy tăng max_total_bytes trong cấu hình.")
        return await llm_details(await llm_log(reader(), row["id"]))

    @router.delete("/logs/{id}/llm")
    async def remove_output(found: LlmLog) -> dict[str, object]:
        """Lần gọi sau với input này sẽ gọi lại LLM."""
        row, *_ = found
        await cache.remove(row["llm_key"])
        return await llm_details(await llm_log(reader(), row["id"]))

    @router.get("/logs/{id}/curl")
    async def curl_command(
        logs: Logs, id: Annotated[int, PathParam(ge=0, lt=2**63)]
    ) -> dict[str, object]:
        if (row := await anyio.to_thread.run_sync(logs.get, id)) is None:
            raise HTTPException(404, "Không có dòng log này.")
        original = None
        if row["llm_key"] is not None:
            call, _ = await cache.llm_call(row["llm_key"])
            if call is not None:
                original = call.body.decode("utf-8", "replace")
        try:
            return build_curl(row, config.routes.get(row["route"]), original)
        except NoCurl as exc:
            raise HTTPException(409, str(exc)) from None

    @router.get("/stats")
    async def stats(logs: Logs) -> dict[str, object]:
        return await anyio.to_thread.run_sync(logs.stats)

    @router.get("/usage")
    async def usage_over_time(
        logs: Logs,
        since: AwareDatetime | None = None,
        until: AwareDatetime | None = None,
        route: str | None = None,
        method: str | None = None,
        api: str | None = None,
        offset: Annotated[int, Query(ge=-86400, le=86400)] = 0,
    ) -> dict[str, object]:
        """Số liệu cho dashboard. Không có `since` thì tính từ dòng log đầu tiên."""
        if api is not None and (route is None or method is None):
            raise HTTPException(422, "Cần cả dịch vụ và method của API.")

        def work() -> dict[str, object]:
            end = until or datetime.now(UTC)
            start = since or logs.first_at() or end - timedelta(hours=1)
            if start >= end:
                raise HTTPException(422, "Giờ bắt đầu phải trước giờ kết thúc.")
            return usage(
                logs.calls(start, end, route), blobs, since=start, until=end,
                by_api=route is not None, method=method, api=api, offset=offset,
            )  # fmt: skip

        return await anyio.to_thread.run_sync(work)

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
    async def clear_cache(everything: bool = False) -> dict[str, int]:
        deleted = await cache.clear(everything)
        return {"deleted": deleted, "edited": (await cache.stats())["edited"]}

    @router.get("", include_in_schema=False)
    async def add_slash() -> RedirectResponse:
        return RedirectResponse("/_echogate/")

    @router.get("/ui", include_in_schema=False)
    async def open_remote_ui(request: Request) -> Response:
        if remote_ui is None:
            raise HTTPException(404, 'Giao diện ngoài đang tắt trong cấu hình (ui_url = "").')
        return remote_ui.open(request)

    def serve(path: str, name: str, media_type: str) -> None:
        @router.get(f"/{path}")
        async def ui_file() -> FileResponse:
            return FileResponse(_UI / name, media_type=media_type, headers=_UI_HEADERS)

    for path, (name, media_type) in _FILES.items():
        serve(path, name, media_type)
    return router
