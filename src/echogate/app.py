from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from http.cookiejar import CookieJar, DefaultCookiePolicy

import httpx
from fastapi import FastAPI

from .config import Config
from .proxy import HttpProxy


def create_app(config: Config) -> FastAPI:
    client = httpx.AsyncClient(
        follow_redirects=False,
        # Stream dài giữ kết nối lâu, nên không giới hạn tổng số kết nối.
        limits=httpx.Limits(max_connections=None, max_keepalive_connections=100),
        # Client dùng chung cho mọi người dùng nên không được nhớ cookie.
        cookies=CookieJar(DefaultCookiePolicy(allowed_domains=[])),
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        async with client:
            yield

    app = FastAPI(
        title="EchoGate", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None
    )

    @app.get("/_echogate/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    app.mount("/", HttpProxy(config.routes, client))
    return app
