import gzip
import json
import os
import sqlite3
import time
from contextlib import closing

import httpx
import pytest

from echogate.app import create_app
from echogate.config import parse_config
from echogate.recorder import _SCHEMA

from .conftest import serve


@pytest.fixture
def rows(gate, log_path):
    def read(count=1):
        # Dòng log được ghi sau khi phản hồi đã gửi xong.
        deadline = time.monotonic() + 5
        while True:
            with closing(sqlite3.connect(log_path)) as db:
                db.row_factory = sqlite3.Row
                found = [dict(row) for row in db.execute("SELECT * FROM exchanges ORDER BY id")]
            if len(found) >= count or time.monotonic() > deadline:
                assert len(found) == count
                return found
            time.sleep(0.02)

    return read


def test_logs_request_and_response(gate, rows):
    gate.post("/up/teapot?q=1", json={"hỏi": "xin chào"})
    [row] = rows()
    assert (row["route"], row["method"], row["path"], row["query"]) == (
        "up", "POST", "/up/teapot", "q=1"
    )  # fmt: skip
    assert (row["status"], row["error"], row["cache"]) == (418, None, "bypass")
    assert json.loads(row["request_body"]) == {"hỏi": "xin chào"}
    assert json.loads(row["response_body"])["method"] == "POST"
    assert row["request_body_state"] == row["response_body_state"] == "full"
    assert ["content-type", "application/json"] in json.loads(row["response_headers"])
    assert 0 < row["ttfb_ms"] <= row["duration_ms"]


def test_secrets_never_reach_the_file(gate, rows, log_path, caplog):
    caplog.set_level("INFO")
    response = gate.post(
        "/up/login?api_key=LEAK",
        json={"password": "LEAK", "cccd": "LEAK", "max_tokens": 5},
        headers={"Authorization": "Bearer LEAK", "Cookie": "s=LEAK"},
    )
    gate.get("/up/login/sk-LEAKLEAKLEAKLEAK")
    # Ứng dụng vẫn nhận dữ liệu gốc.
    assert response.json()["access_token"] == "LEAK"
    first, _ = rows(2)
    assert json.loads(first["request_body"])["max_tokens"] == 5
    assert json.loads(first["response_body"])["usage"] == {"total_tokens": 12}
    for path in log_path.parent.glob("log.db*"):
        assert b"LEAK" not in path.read_bytes()
    assert "LEAK" not in "".join(r.getMessage() for r in caplog.records if r.name == "echogate")


def test_compressed_bodies_are_readable(gate, rows):
    gate.get("/up/gzip")
    gate.post("/up/x", content=gzip.compress(b"nen"), headers={"Content-Encoding": "gzip"})
    gate.post("/up/x", content=b"\x0b\x02\x80", headers={"Content-Encoding": "br"})
    gate.post("/up/x", content=b"\x89PNG\xff\x00")
    first, second, third, fourth = rows(4)
    assert first["response_body"] == "hello"
    assert second["request_body"] == "nen"
    assert (third["request_body"], third["request_body_state"]) == (None, "encoded")
    assert (fourth["request_body"], fourth["request_body_state"]) == (None, "binary")


def test_long_body_is_truncated_in_log_only(gate, rows):
    payload = "đ" * 5000
    assert len(gate.post("/up/x", content=payload).json()["body"]) == 10000
    gate.post(
        "/up/x", content=gzip.compress(b"0" * 1_000_000), headers={"content-encoding": "gzip"}
    )
    first, second = rows(2)
    assert (first["request_body"], first["request_bytes"]) == ("đ" * 500, 10000)
    assert first["request_body_state"] == second["request_body_state"] == "truncated"
    assert second["request_body"] == "0" * 1000


def test_stream_is_logged_whole(gate, upstream, rows):
    upstream.release.set()
    gate.get("/up/stream")
    assert rows()[0]["response_body"] == "data: 1\n\ndata: 2\n\n"


@pytest.mark.parametrize(
    "path, status, error",
    [
        ("/nope/x", 404, "unknown_route"),
        ("/down/x", 502, "upstream_unreachable"),
        ("/hasty/slow", 504, "upstream_timeout"),
    ],
)
def test_gateway_errors_are_logged(gate, rows, path, status, error):
    gate.get(path)
    assert (rows()[0]["status"], rows()[0]["error"]) == (status, error)


def test_interrupted_responses_are_logged(gate, rows):
    with pytest.raises(httpx.RemoteProtocolError):
        gate.get("/up/broken")
    with gate.stream("GET", "/up/endless") as response:
        next(response.iter_raw())
    broken, endless = rows(2)
    assert (broken["error"], broken["response_body"]) == ("upstream_disconnected", "partial")
    assert (endless["status"], endless["error"]) == (200, "client_disconnected")


def test_health_is_not_logged(gate, rows):
    gate.get("/_echogate/health")
    gate.get("/up/x")
    assert rows()[0]["path"] == "/up/x"


@pytest.mark.skipif(os.name == "nt", reason="Windows không dùng quyền kiểu Unix")
def test_file_is_private(gate, log_path):
    assert log_path.stat().st_mode & 0o077 == 0


def test_shutdown_flushes_and_disabled_writes_nothing(upstream, tmp_path):
    for enabled in (True, False):
        path = tmp_path / f"{enabled}.db"
        config = parse_config(
            {
                "log": {"path": str(path), "enabled": enabled},
                "cache": {"path": str(tmp_path / "cache.db")},
                "routes": {"up": {"upstream": upstream.url}},
            }
        )
        with serve(create_app(config)) as url, httpx.Client(trust_env=False) as client:
            for _ in range(50):
                assert client.get(f"{url}/up/x").status_code == 200
        assert path.exists() == enabled
    with closing(sqlite3.connect(tmp_path / "True.db")) as db:
        assert db.execute("SELECT count(*) FROM exchanges").fetchone() == (50,)


def test_what_was_sent_to_the_service(gate, rows, upstream):
    seen = gate.post(
        "/based/a%20b?q=1&api_key=LEAK",
        content=iter([b"x"]),
        headers={"Authorization": "Bearer LEAK", "X-Tenant": "acme", "Connection": "x-hop"}
        | {"X-Hop": "1"},
    ).json()
    gate.get("/up/a")
    gate.get("/up/a")
    gate.get("/nope")
    post, miss, hit, unknown = rows(4)
    assert post["sent_url"] == f"{upstream.url}/v1/a%20b?q=1&api_key=***"
    # Đúng những gì dịch vụ nhận được, chỉ khác phần bị che.
    received = [[n, "***" if n == "authorization" else v] for n, v in seen["headers"]]
    assert sorted(json.loads(post["sent_headers"])) == sorted(received)
    assert ["host", upstream.url.removeprefix("http://")] in received
    assert "x-hop" not in post["sent_headers"]
    assert miss["sent_url"] == f"{upstream.url}/a"
    assert hit["sent_url"] is hit["sent_headers"] is unknown["sent_url"] is None


def test_old_log_file_is_upgraded(upstream, tmp_path):
    path = tmp_path / "old.db"
    old = _SCHEMA.split("    llm_key TEXT,")[0].rstrip().rstrip(",") + "\n);"
    with closing(sqlite3.connect(path)) as db:
        db.executescript(old)
        db.execute(
            "INSERT INTO exchanges VALUES (1, '2026-12-30T00:00:00', 'up', 'GET', '/up/a',"
            " '', 200, NULL, 'miss', 1, 1, '[]', NULL, 'empty', 0, '[]', NULL, 'empty', 0)"
        )
        db.commit()
    config = parse_config(
        {
            "log": {"path": str(path)},
            "cache": {"path": str(tmp_path / "cache.db")},
            "routes": {"up": {"upstream": upstream.url}},
        }
    )
    with serve(create_app(config)) as url, httpx.Client(base_url=url, trust_env=False) as client:
        assert client.get("/_echogate/logs/1").json()["sent_headers"] is None
        assert upstream.url in client.get("/_echogate/logs/1/curl").json()["bash"]["command"]
