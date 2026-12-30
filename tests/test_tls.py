"""Dịch vụ HTTPS thật với chứng chỉ do CA riêng ký, như CA nội bộ của công ty."""

import socket
import ssl
import sys
import threading
import time
from contextlib import contextmanager
from types import SimpleNamespace

import httpx
import pytest
import uvicorn

from echogate import tls
from echogate.app import create_app
from echogate.certs import create
from echogate.config import parse_config

from .conftest import serve


@pytest.fixture
def https_upstream(upstream, tmp_path):
    create(tmp_path, [])
    with socket.create_server(("0.0.0.0", 0)) as sock:
        server = uvicorn.Server(
            uvicorn.Config(
                upstream,
                log_level="critical",
                ssl_certfile=tmp_path / "certs/echogate.crt",
                ssl_keyfile=tmp_path / "certs/echogate.key",
            )
        )
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        while not server.started:
            time.sleep(0.01)
        yield SimpleNamespace(port=sock.getsockname()[1], ca=tmp_path / "certs/echogate-ca.crt")
        server.should_exit = True
        thread.join(5)


@pytest.fixture
def call(tmp_path, monkeypatch):
    monkeypatch.setenv("no_proxy", "127.0.0.1,127.0.0.2")

    @contextmanager
    def start(url):
        config = parse_config(
            {
                "log": {"enabled": False},
                "cache": {"path": str(tmp_path / "cache.db")},
                "routes": {"up": {"upstream": url}},
            }
        )
        with serve(create_app(config)) as gate:
            yield httpx.post(f"{gate}/up/x", content=b"hello", trust_env=False)

    return start


def test_private_ca_is_explained_then_trusted(https_upstream, call, monkeypatch):
    url = f"https://127.0.0.1:{https_upstream.port}"
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    with call(url) as response:
        assert response.status_code == 502
        assert response.headers["x-echogate-error"] == "upstream_certificate"
        assert "SSL_CERT_FILE" in response.json()["error"]["message"]
    monkeypatch.setenv("SSL_CERT_FILE", str(https_upstream.ca))
    with call(url) as response:
        assert response.json()["body"] == "hello"


def test_wrong_name_is_refused_even_with_a_trusted_ca(https_upstream, call, monkeypatch):
    monkeypatch.setenv("SSL_CERT_FILE", str(https_upstream.ca))
    with call(f"https://127.0.0.2:{https_upstream.port}") as response:
        assert response.headers["x-echogate-error"] == "upstream_certificate"
        assert "tên miền" in response.json()["error"]["message"]


def test_windows_without_truststore_still_checks(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setitem(sys.modules, "truststore", None)
    monkeypatch.setattr(ssl, "enum_certificates", lambda store: [], raising=False)
    context = tls.upstream_context()
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
    assert not context.verify_flags & ssl.VERIFY_X509_STRICT


def test_reasons_are_told_apart(call):
    with socket.create_server(("127.0.0.1", 0)) as sock:
        port = sock.getsockname()[1]
    with call(f"http://127.0.0.1:{port}") as response:
        assert "từ chối" in response.json()["error"]["message"]

    error = httpx.ConnectError("x")
    error.__cause__ = socket.gaierror(socket.EAI_NONAME, "x")
    assert "DNS" in tls.explain(error)[2]
    assert "Proxy" in tls.explain(httpx.ProxyError("x"))[2]


def test_only_connection_failures_say_nothing_was_sent():
    def explained(kind):
        status, code, message = tls.explain(kind("x"))
        return status, code, "chưa được gửi" in message

    assert explained(httpx.ConnectError) == (502, "upstream_unreachable", True)
    assert explained(httpx.ConnectTimeout) == (504, "upstream_connect_timeout", True)
    assert explained(httpx.ReadTimeout) == (504, "upstream_timeout", False)
    assert explained(httpx.ReadError) == (502, "upstream_disconnected", False)
    assert explained(httpx.RemoteProtocolError) == (502, "upstream_disconnected", False)
