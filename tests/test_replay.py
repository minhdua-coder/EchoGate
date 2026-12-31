import json
import sqlite3
import time
from contextlib import closing

import httpx
import pytest

from echogate import replay as replay_module
from echogate.app import create_app
from echogate.config import parse_config
from echogate.replay import Original, Originals

from . import test_azure_blob, test_llm
from .conftest import serve
from .test_azure_blob import azure  # noqa: F401
from .test_llm import llm  # noqa: F401


def wait_for(gate, count):
    deadline = time.monotonic() + 5
    while gate.get("/_echogate/logs").json()["latest"] < count:
        assert time.monotonic() < deadline
        time.sleep(0.02)


def log(gate, id):
    return gate.get(f"/_echogate/logs/{id}").raise_for_status().json()


def replay(gate, id):
    response = gate.put(f"/_echogate/logs/{id}/replay")
    assert response.status_code == 200, response.text
    return log(gate, response.json()["id"])


@pytest.fixture
def seen(upstream):
    """Ghi lại đúng những gì dịch vụ nhận được."""
    calls, original = [], type(upstream).__call__

    async def spy(self, scope, receive, send):
        async def watched(message):
            if message["type"] == "http.response.body" and message.get("body", b"")[:1] == b"{":
                calls.append(json.loads(message["body"]))
            await send(message)

        await original(self, scope, receive, watched)

    type(upstream).__call__ = spy
    yield calls
    type(upstream).__call__ = original


def test_same_bytes_and_secrets_reach_the_service(gate, seen, log_path):
    body = '{"a":  1.10, "password": "MATKHAU", "chữ": "Đua"}'.encode()
    gate.post(
        "/up/%C3%A1%2Fb?token=BIMAT&x=1", content=body, headers={"Authorization": "Bearer KHOAKHOA"}
    )
    wait_for(gate, 1)
    new = replay(gate, 1)
    assert (new["id"], new["replay_of"], new["status"]) == (2, 1, 200)
    assert len(seen) == 2 and seen[0] == seen[1]
    assert seen[1]["body"].encode("latin-1") == body
    # Thực hiện lại chính dòng vừa có cũng được.
    assert replay(gate, 2)["replay_of"] == 2
    assert seen[2] == seen[0]
    for file in log_path.parent.iterdir():
        for secret in (b"MATKHAU", b"BIMAT", b"KHOAKHOA"):
            assert file.is_dir() or secret not in file.read_bytes()
    assert "KHOAKHOA" not in repr(Original("GET", b"/", b"", [(b"a", b"KHOAKHOA")], b""))


def test_chunked_upload(gate, seen):
    gate.post("/up/x", content=iter([b"mot", b"hai"]))
    wait_for(gate, 1)
    replay(gate, 1)
    assert [call["body"] for call in seen] == ["mothai", "mothai"]


def test_get_skips_cache_and_refreshes_it(gate, seen):
    gate.get("/up/a")
    assert gate.get("/up/a").headers["x-echogate-cache"] == "hit"
    wait_for(gate, 2)
    assert replay(gate, 2)["cache"] == "miss"
    assert len(seen) == 2
    assert not any(name == "cache-control" for name, _ in seen[1]["headers"])
    assert gate.get("/up/a").headers["x-echogate-cache"] == "hit"


def test_request_that_never_left_the_gate_keeps_its_body(gate):
    gate.post("/down/x", json={"a": 1})
    gate.post("/nope/x", json={"a": 2})
    wait_for(gate, 2)
    for id, body, error in ((1, {"a": 1}, "upstream_unreachable"), (2, {"a": 2}, "unknown_route")):
        assert json.loads(log(gate, id)["request_body"]) == body
        new = replay(gate, id)
        assert (json.loads(new["request_body"]), new["error"]) == (body, error)


def test_too_large_body_is_refused(gate, monkeypatch, seen):
    monkeypatch.setattr(replay_module, "MAX_BODY", 2000)
    gate.post("/up/x", content=b"x" * 2001)
    wait_for(gate, 1)
    assert "body" in log(gate, 1)["replay"]["blocked"]
    assert gate.put("/_echogate/logs/1/replay").status_code == 409
    assert gate.put("/_echogate/logs/9/replay").status_code == 404
    assert len(seen) == 1


def test_endless_stream_is_cut(gate, upstream, monkeypatch):
    monkeypatch.setattr(replay_module, "_MAX_SECONDS", 0.2)
    with gate.stream("GET", "/up/endless"):
        pass
    wait_for(gate, 1)
    upstream.stream_closed.clear()
    assert replay(gate, 1)["error"] == "client_disconnected"
    assert upstream.stream_closed.wait(5)


def test_after_restart_only_unmasked_logs_can_run(upstream, tmp_path, seen):
    config = parse_config(
        {
            "log": {"path": str(tmp_path / "log.db"), "max_body_bytes": 100},
            "cache": {"path": str(tmp_path / "cache.db")},
            "routes": {"up": {"upstream": upstream.url}},
        }
    )

    def client(url):
        return httpx.Client(base_url=url, timeout=5, trust_env=False)

    with serve(create_app(config)) as url, client(url) as gate:
        gate.post("/up/plain?q=1", json={"chữ": "Đua"})
        gate.get("/up/key", headers={"Authorization": "Bearer KHOAKHOA"})
        gate.post("/up/body", json={"password": "x"})
        gate.post("/up/long", content=b"x" * 101)
        gate.get("/up/sas?sig=abc")
        wait_for(gate, 5)
    with serve(create_app(config)) as url, client(url) as gate:
        blocked = [log(gate, id)["replay"]["blocked"] for id in range(1, 6)]
        assert blocked[0] is None and all(blocked[1:])
        assert "ứng dụng" in blocked[1] and "ứng dụng" in blocked[4]
        assert "body" in blocked[2] and "body" in blocked[3]
        replay(gate, 1)
        assert json.loads(seen[-1]["body"].encode("latin-1")) == {"chữ": "Đua"}
        assert (seen[-1]["raw_path"], seen[-1]["query"]) == ("/plain", "q=1")
        assert gate.put("/_echogate/logs/2/replay").status_code == 409
        assert len(seen) == 6


def test_only_the_page_may_ask(gate, seen):
    gate.get("/up/a")
    wait_for(gate, 1)
    # Trang web lạ gửi được POST và GET mà không cần CORS cho phép.
    assert gate.post("/_echogate/logs/1/replay").status_code == 404
    assert gate.get("/_echogate/logs/1/replay").status_code == 404
    host = {"Host": "evil.example"}
    assert gate.put("/_echogate/logs/1/replay", headers=host).status_code == 403
    assert len(seen) == 1


def test_oldest_originals_are_dropped_first():
    originals = Originals(max_total=3 * 3000)
    item = Original("GET", b"/a", b"", [], b"x" * 900)
    for id in range(5):
        originals.put(id, item)
    assert [id for id in range(5) if originals.get(id)] == [2, 3, 4]
    originals.put(4, None)  # Id được dùng lại cho một request không giữ được.
    assert originals.get(4) is None


def test_llm_runs_again_but_keeps_edited_output(llm, tmp_path):  # noqa: F811
    with test_llm.start.__wrapped__(llm, tmp_path)() as gate:
        assert test_llm.chat(gate) == "trả lời 1"
        wait_for(gate.http, 1)
        new = replay(gate.http, 1)
        assert "trả lời 2" in json.loads(new["response_body"])["choices"][0]["message"]["content"]
        assert new["llm"] is True
        assert llm.seen[0][1:] == llm.seen[1][1:]
        assert test_llm.chat(gate) == "trả lời 2"
        gate.edit(1)
        replay(gate.http, 1)
        assert llm.calls == 3
        assert test_llm.chat(gate) == test_llm.ANSWER


def test_azure_download_uses_the_real_signature(azure, tmp_path):  # noqa: F811
    with test_azure_blob.start.__wrapped__(azure, tmp_path)() as gate:
        test_azure_blob.get(gate)
        assert test_azure_blob.state(test_azure_blob.get(gate)) == "hit"
        wait_for(gate, 2)
        azure.blobs["/docs/a.bin"] = b"moi"
        assert replay(gate, 2)["response_body"] == "moi"
        assert azure.calls[0] == azure.calls[1] and len(azure.calls) == 2
        assert test_azure_blob.get(gate).content == b"moi"
        with closing(sqlite3.connect(tmp_path / "log.db")) as db:
            assert "CHUKYGIA" not in str(db.execute("SELECT * FROM exchanges").fetchall())
