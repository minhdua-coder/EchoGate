from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from http.cookiejar import CookieJar, DefaultCookiePolicy

import anyio.to_thread
import httpx
from fastapi import FastAPI

from .admin import admin_router
from .cache import Cache
from .config import LITELLM_URL, Config
from .litellm_route import LiteLLMTransport
from .proxy import HttpProxy
from .recorder import Recorder
from .remote_ui import RemoteUI, RemoteUIAccess
from .tls import upstream_context


def create_app(config: Config) -> FastAPI:
    client = httpx.AsyncClient(
        verify=upstream_context(),
        follow_redirects=False,
        # Stream dài giữ kết nối lâu, nên không giới hạn tổng số kết nối.
        limits=httpx.Limits(max_connections=None, max_keepalive_connections=100),
        # Client dùng chung cho mọi người dùng nên không được nhớ cookie.
        cookies=CookieJar(DefaultCookiePolicy(allowed_domains=[])),
        mounts={LITELLM_URL: LiteLLMTransport()},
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
                recorder.salt = cache.salt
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

    remote_ui = RemoteUI(config.ui_url) if config.ui_url else None
    if remote_ui:
        app.add_middleware(RemoteUIAccess, ui=remote_ui)
    proxy = HttpProxy(config.routes, client, cache, recorder)
    app.include_router(admin_router(config, cache, remote_ui, proxy, recorder))
    app.mount("/", proxy)
    return app
