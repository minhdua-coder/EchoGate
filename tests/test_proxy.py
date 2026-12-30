import socket

import httpx
import pytest


def raw_get(gate, target: str) -> bytes:
    """Gửi request thô, vì httpx tự chuẩn hoá đường dẫn trước khi gửi."""
    with socket.create_connection((gate.base_url.host, gate.base_url.port), 5) as sock:
        sock.sendall(f"GET {target} HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n".encode())
        data = b""
        while chunk := sock.recv(65536):
            data += chunk
        return data


@pytest.mark.parametrize("method", ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "PURGE"])
def test_forwards_method_body_and_status(gate, method):
    response = gate.request(method, "/up/teapot", content=b"xin ch\xc3\xa0o")
    assert response.status_code == 418
    assert response.json()["method"] == method
    assert response.json()["body"].encode("latin-1") == b"xin ch\xc3\xa0o"


def test_head_has_no_body(gate):
    response = gate.head("/up/x")
    assert response.status_code == 200
    assert response.content == b""


def test_target_is_sent_byte_for_byte(gate):
    raw = raw_get(gate, "/up/a%2Fb%20c//d'%7e?q=a+b%20c&q=%2F&x='[]")
    assert b'"raw_path": "/a%2Fb%20c//d\'%7e"' in raw
    assert b'"query": "q=a+b%20c&q=%2F&x=\'[]"' in raw


@pytest.mark.parametrize(
    "sent, received",
    [("/based", "/v1"), ("/based/", "/v1/"), ("/based/a", "/v1/a"), ("/up", "/")],
)
def test_joins_base_path(gate, sent, received):
    assert gate.get(sent).json()["raw_path"] == received


@pytest.mark.parametrize("path", ["../admin", "%2e%2E/admin", "a/..%2fadmin", "./x"])
def test_cannot_escape_base_path(gate, path):
    raw = raw_get(gate, f"/based/{path}")
    assert raw.startswith(b"HTTP/1.1 400")
    assert b"x-echogate-error: invalid_path" in raw


def test_request_headers(gate, upstream):
    request = httpx.Request(
        "GET",
        gate.base_url.join("/up/x"),
        headers=[
            ("Authorization", "Bearer t"),
            ("X-Many", "1"),
            ("X-Many", "2"),
            ("Connection", "keep-alive, X-Hop"),
            ("X-Hop", "secret"),
            ("Proxy-Authorization", "secret"),
        ],
    )
    headers = gate.send(request).json()["headers"]
    assert ["host", upstream.url.removeprefix("http://")] in headers
    assert ["authorization", "Bearer t"] in headers
    assert [v for n, v in headers if n == "x-many"] == ["1", "2"]
    # Không rò header theo chặng, cũng không thêm header mà client không gửi.
    assert {n for n, _ in headers} == {"host", "authorization", "x-many"}


def test_chunked_upload(gate):
    response = gate.post("/up/x", content=iter([b"mot", b"hai"]))
    assert response.json()["body"] == "mothai"


def test_large_upload_keeps_content_length(gate):
    payload = b"z" * 3_000_000
    seen = gate.post("/up/x", content=payload).json()
    assert len(seen["body"]) == len(payload)
    assert ["content-length", str(len(payload))] in seen["headers"]


def test_compressed_response_is_untouched(gate):
    with gate.stream("GET", "/up/gzip") as response:
        raw = b"".join(response.iter_raw())
    assert response.headers["content-encoding"] == "gzip"
    assert len(raw) == int(response.headers["x-len"])
    assert gate.get("/up/gzip").text == "hello"


def test_cookies_pass_through_but_are_not_remembered(gate):
    response = httpx.get(gate.base_url.join("/up/cookies"), trust_env=False)
    assert response.headers.get_list("set-cookie") == ["a=1", "b=2"]
    headers = httpx.get(gate.base_url.join("/up/x"), trust_env=False).json()["headers"]
    assert "cookie" not in dict(headers)


def test_304_then_connection_still_usable(gate):
    response = gate.get("/up/304")
    assert response.status_code == 304
    assert response.headers["etag"] == '"v1"'
    assert gate.get("/up/x").status_code == 200


def test_streams_chunks_as_they_arrive(gate, upstream):
    with gate.stream("GET", "/up/stream") as response:
        chunks = response.iter_raw()
        # Upstream chỉ gửi phần 2 sau release, nên nhận được phần 1 nghĩa là không bị gom.
        assert next(chunks) == b"data: 1\n\n"
        upstream.release.set()
        assert b"".join(chunks) == b"data: 2\n\n"


def test_client_disconnect_closes_upstream(gate, upstream):
    with gate.stream("GET", "/up/endless") as response:
        next(response.iter_raw())
    assert upstream.stream_closed.wait(3)


def test_truncated_upstream_is_not_reported_as_complete(gate):
    with pytest.raises(httpx.RemoteProtocolError):
        gate.get("/up/broken")
    assert gate.get("/up/x").status_code == 200


def test_redirects(gate, upstream):
    def location(route, target):
        return gate.get(f"/{route}/redirect?{target}").headers["location"]

    assert location("up", "/login") == "/up/login"
    assert location("up", f"{upstream.url}/a?b=1") == "/up/a?b=1"
    assert location("up", "next") == "/up/next"
    assert location("up", "https://other.test/x") == "https://other.test/x"
    assert location("up", f"{upstream.url}0/x") == f"{upstream.url}0/x"


@pytest.mark.parametrize(
    "path, status, code",
    [
        ("/nope/x", 404, "unknown_route"),
        ("/", 404, "unknown_route"),
        ("/down/x", 502, "upstream_unreachable"),
        ("/hasty/slow", 504, "upstream_timeout"),
    ],
)
def test_gateway_errors(gate, path, status, code):
    response = gate.get(path)
    assert response.status_code == status
    assert response.headers["x-echogate-error"] == code
    assert response.json()["error"]["code"] == code


def test_health(gate):
    assert gate.get("/_echogate/health").json() == {"status": "ok"}
