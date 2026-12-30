from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from http.cookiejar import CookieJar, DefaultCookiePolicy

import anyio.to_thread
import httpx
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, StrictBool

from .cache import Cache
from .config import Config
from .proxy import HttpProxy
from .recorder import Recorder


class Switch(BaseModel):
    enabled: StrictBool


def create_app(config: Config) -> FastAPI:
    client = httpx.AsyncClient(
        follow_redirects=False,
        # Stream dài giữ kết nối lâu, nên không giới hạn tổng số kết nối.
        limits=httpx.Limits(max_connections=None, max_keepalive_connections=100),
        # Client dùng chung cho mọi người dùng nên không được nhớ cookie.
        cookies=CookieJar(DefaultCookiePolicy(allowed_domains=[])),
    )

    recorder = Recorder(config.log) if config.log.enabled else None
    cache = Cache(config.cache, config.routes)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        async with client:
            cache.open()
            try:
                if recorder is None:
                    yield
                    return
                recorder.open()
                try:
                    yield
                finally:
                    # Chờ ghi nốt các dòng còn trong hàng đợi.
                    await anyio.to_thread.run_sync(recorder.close)
            finally:
                cache.close()

    app = FastAPI(
        title="EchoGate", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None
    )

    @app.get("/_echogate/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    # Chỉ dùng PUT và DELETE để đổi trạng thái: trang web lạ mở trong trình duyệt không gửi được
    # hai method này tới cổng nếu không được CORS cho phép.
    @app.get("/_echogate/cache")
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

    @app.put("/_echogate/cache")
    async def switch_cache(switch: Switch) -> dict[str, object]:
        cache.enabled = switch.enabled
        return await cache_status()

    @app.put("/_echogate/cache/{route}")
    async def switch_route_cache(route: str, switch: Switch) -> dict[str, object]:
        if route not in cache.routes:
            raise HTTPException(404, "Không có route này trong cấu hình EchoGate.")
        cache.routes[route] = switch.enabled
        return await cache_status()

    @app.delete("/_echogate/cache")
    async def clear_cache() -> dict[str, int]:
        return {"deleted": await cache.clear()}

    app.mount("/", HttpProxy(config.routes, client, cache, recorder))
    return app
