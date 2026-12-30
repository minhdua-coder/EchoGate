"""Chạy upstream giả và EchoGate trên cổng TCP thật để kiểm tra đúng những gì đi qua dây."""

import asyncio
import gzip
import json
import socket
import threading
import time
from contextlib import contextmanager

import httpx
import pytest
import uvicorn

from echogate.app import create_app
from echogate.config import parse_config


@contextmanager
def serve(app):
    sock = socket.create_server(("127.0.0.1", 0))
    server = uvicorn.Server(
        uvicorn.Config(app, log_level="error", server_header=False, date_header=False)
    )
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.01)
    try:
        yield f"http://127.0.0.1:{sock.getsockname()[1]}"
    finally:
        server.should_exit = True
        thread.join(5)
        sock.close()


class Upstream:
    def __init__(self):
        self.stream_closed = threading.Event()
        self.release = threading.Event()

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return
        path = scope["path"]

        async def start(status, headers=()):
            await send({"type": "http.response.start", "status": status, "headers": list(headers)})

        async def body(data=b"", more=False):
            await send({"type": "http.response.body", "body": data, "more_body": more})

        if path == "/stream":
            await start(200, [(b"content-type", b"text/event-stream")])
            await body(b"data: 1\n\n", True)
            while not self.release.is_set():
                await asyncio.sleep(0.01)
            await body(b"data: 2\n\n")
        elif path == "/endless":
            await start(200)
            await body(b"x", True)
            while (await receive())["type"] != "http.disconnect":
                pass
            self.stream_closed.set()
        elif path == "/slow":
            await asyncio.sleep(2)
            await start(200)
            await body()
        elif path == "/broken":
            await start(200)
            await body(b"partial", True)
        elif path == "/gzip":
            data = gzip.compress(b"hello")
            await start(200, [(b"content-encoding", b"gzip"), (b"x-len", b"%d" % len(data))])
            await body(data)
        elif path == "/login":
            await start(200, [(b"content-type", b"application/json"), (b"set-cookie", b"s=LEAK")])
            await body(b'{"access_token": "LEAK", "usage": {"total_tokens": 12}}')
        elif path == "/cookies":
            await start(200, [(b"set-cookie", b"a=1"), (b"set-cookie", b"b=2")])
            await body()
        elif path == "/304":
            # uvicorn ngắt kết nối vì thân ngắn hơn content-length, nên phải báo trước cho cổng.
            await start(
                304, [(b"content-length", b"50"), (b"etag", b'"v1"'), (b"connection", b"close")]
            )
            await body()
        elif path == "/redirect":
            await start(302, [(b"location", scope["query_string"])])
            await body()
        else:
            data, more = b"", True
            while more:
                message = await receive()
                data += message.get("body", b"")
                more = message.get("more_body", False)
            await start(418 if path == "/teapot" else 200, [(b"content-type", b"application/json")])
            seen = {
                "method": scope["method"],
                "raw_path": scope["raw_path"].decode(),
                "query": scope["query_string"].decode(),
                "headers": [[n.decode(), v.decode()] for n, v in scope["headers"]],
                "body": data.decode("latin-1"),
            }
            await body(json.dumps(seen).encode())


@pytest.fixture
def upstream():
    app = Upstream()
    with serve(app) as url:
        app.url = url
        yield app
        app.release.set()


@pytest.fixture
def log_path(tmp_path):
    return tmp_path / "log.db"


@pytest.fixture
def gate(upstream, log_path, tmp_path):
    with socket.create_server(("127.0.0.1", 0)) as sock:
        closed_port = sock.getsockname()[1]
    config = parse_config(
        {
            "log": {"path": str(log_path), "max_body_bytes": 1000, "mask": ["cccd"]},
            "cache": {"path": str(tmp_path / "cache.db")},
            "routes": {
                "up": {"upstream": upstream.url},
                "based": {"upstream": f"{upstream.url}/v1/"},
                "hasty": {"upstream": upstream.url, "read_timeout": 0.2},
                "down": {"upstream": f"http://127.0.0.1:{closed_port}"},
            },
        }
    )
    with serve(create_app(config)) as url:
        with httpx.Client(base_url=url, timeout=5, trust_env=False) as client:
            yield client
