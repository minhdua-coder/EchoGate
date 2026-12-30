import asyncio
import json
import os
import sqlite3
import stat
import time
from contextlib import closing, contextmanager
from email.utils import formatdate

import httpx
import pytest

from echogate.app import create_app
from echogate.config import parse_config

from .conftest import serve


class Counter:
    """Trả số thứ tự của lượt gọi, nên hai thân giống nhau nghĩa là lấy từ cache."""

    def __init__(self):
        self.calls = 0
        self.bodies = []
        self.headers = []  # Header thêm vào phản hồi.
        self.status = 200
        self.pad = b""
        self.cut = False

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return
        data, more = b"", True
        while more:
            message = await receive()
            data += message.get("body", b"")
            more = message.get("more_body", False)
        self.calls += 1
        self.bodies.append(data)
        body = b"%d" % self.calls + self.pad
        headers = [(b"x-kept", b"a"), (b"x-kept", b"b"), *self.headers]
        await send({"type": "http.response.start", "status": self.status, "headers": headers})
        await send({"type": "http.response.body", "body": body, "more_body": True})
        await asyncio.sleep(0)
        if not self.cut:
            await send({"type": "http.response.body", "body": b""})


@pytest.fixture
def origin():
    app = Counter()
    with serve(app) as url:
        app.url = url
        yield app


@pytest.fixture
def start(origin, tmp_path):
    @contextmanager
    def run(cache=None, **route):
        config = parse_config(
            {
                "log": {"path": str(tmp_path / "log.db")},
                "cache": {"path": str(tmp_path / "cache.db"), **(cache or {})},
                "routes": {
                    "up": {"upstream": origin.url, **route},
                    "other": {"upstream": origin.url},
                },
            }
        )
        with serve(create_app(config)) as url:
            with httpx.Client(base_url=url, timeout=5, trust_env=False) as client:
                yield client

    return run


@pytest.fixture
def gate(start):
    with start() as client:
        yield client


def state(response):
    return response.headers.get("x-echogate-cache", "bypass")


def test_repeat_is_served_from_cache_unchanged(gate, origin):
    first, second = gate.get("/up/a?q=1"), gate.get("/up/a?q=1")
    assert (state(first), state(second), origin.calls) == ("miss", "hit", 1)
    assert first.content == second.content == b"1"
    assert second.headers.get_list("x-kept") == ["a", "b"]
    assert second.headers["age"] == "0"


def test_content_length_response_is_ready_for_the_very_next_request(gate, origin):
    origin.headers = [(b"content-length", b"1")]
    for n in range(20):
        assert [state(gate.get(f"/up/{n}")) for _ in range(2)] == ["miss", "hit"]
        origin.headers = [(b"content-length", b"%d" % len(str(origin.calls + 1)))]


@pytest.mark.parametrize(
    "change",
    [
        {"url": "/up/b"},
        {"url": "/up/a?q=2"},
        {"url": "/other/a"},
        {"headers": {"authorization": "Bearer other"}},
        {"headers": {"cookie": "session=other"}},
        {"headers": {"x-tenant": "other"}},
        {"headers": {"accept": "text/html"}},
    ],
    ids=str,
)
def test_different_input_or_user_never_shares(gate, change):
    base = {"url": "/up/a", "headers": {"authorization": "Bearer me", "cookie": "session=me"}}
    changed = {**base, **change, "headers": {**base["headers"], **change.get("headers", {})}}
    assert gate.get(**base).text == "1"
    assert gate.get(**changed).text == "2"
    assert gate.get(**base).text == "1"


def test_tracing_headers_do_not_defeat_the_cache(gate, origin):
    for n in "12":
        gate.get("/up/a", headers={"x-request-id": n, "traceparent": n, "user-agent": n})
    assert origin.calls == 1


@pytest.mark.parametrize(
    "headers",
    [
        {"cache-control": "no-store"},
        {"cache-control": "private, no-cache"},
        {"cache-control": "max-age=0"},
        {"cache-control": "max-age=60", "age": "60"},
        {"cache-control": "max-age=oops"},
        {"expires": "0"},
        {"expires": formatdate(0, usegmt=True)},
        {"set-cookie": "session=new"},
        {"vary": "*"},
        {"vary": "Accept, User-Agent"},
        {"content-type": "text/event-stream"},
    ],
    ids=str,
)
def test_upstream_can_refuse(gate, origin, headers):
    origin.headers = [(k.encode(), v.encode()) for k, v in headers.items()]
    assert [gate.get("/up/a").text for _ in range(2)] == ["1", "2"]


@pytest.mark.parametrize("status", [201, 404, 500])
def test_only_200_is_stored(gate, origin, status):
    origin.status = status
    assert [gate.get("/up/a").text for _ in range(2)] == ["1", "2"]


def test_incomplete_response_is_not_stored(gate, origin):
    origin.cut = True
    with pytest.raises(httpx.RemoteProtocolError):
        gate.get("/up/a")
    origin.cut = False
    assert gate.get("/up/a").text == "2"


def test_entries_expire(start, origin):
    with start(cache_ttl=0.5) as gate:
        assert [gate.get("/up/a").text for _ in range(2)] == ["1", "1"]
        time.sleep(0.6)
        assert gate.get("/up/a").text == "2"


def test_upstream_shortens_but_never_extends_ttl(start, origin, tmp_path):
    with start(cache={"ttl": 100}) as gate:
        for url, max_age in (("/up/short", 10), ("/up/long", 9999)):
            origin.headers = [(b"cache-control", b"max-age=%d" % max_age)]
            gate.get(url)
        with closing(sqlite3.connect(tmp_path / "cache.db")) as db:
            found = db.execute("SELECT expires_at - created_at FROM entries ORDER BY created_at")
            assert [round(ttl) for (ttl,) in found] == [10, 100]


def test_client_can_refresh_or_opt_out(gate):
    assert gate.get("/up/a").text == "1"
    assert gate.get("/up/a", headers={"cache-control": "no-cache"}).text == "2"
    assert gate.get("/up/a").text == "2"
    private = gate.get("/up/a", headers={"cache-control": "no-store"})
    assert (private.text, state(private)) == ("3", "bypass")
    assert gate.get("/up/a").text == "2"


def test_post_is_not_cached_by_default(gate, origin):
    assert [state(gate.post("/up/a", content=b"x")) for _ in range(2)] == ["bypass"] * 2
    assert origin.bodies == [b"x", b"x"]


def test_post_can_be_cached_by_body(start, origin):
    with start(cache={"max_entry_bytes": 1000}, cache_methods=["GET", "POST"]) as gate:
        assert [gate.post("/up/a", content=b).text for b in (b"x", b"y", b"x")] == ["1", "2", "1"]
        chunked = gate.post("/up/a", content=iter([b"z", b"w"]))
        assert (chunked.text, origin.bodies[-1]) == ("3", b"zw")
        # Body quá lớn: không cache nhưng phải tới upstream nguyên vẹn.
        big = b"0123456789" * 100_000
        assert [state(gate.post("/up/a", content=big)) for _ in range(2)] == ["bypass"] * 2
        assert origin.bodies[-2:] == [big, big]


def test_write_drops_the_cached_read(gate, origin):
    gate.get("/up/a?x=1")
    gate.get("/up/b")
    gate.put("/up/a", content=b"new")
    assert state(gate.get("/up/a?x=1")) == "miss"
    assert state(gate.get("/up/b")) == "hit"
    origin.status = 500
    gate.put("/up/b", content=b"new")
    assert state(gate.get("/up/b")) == "hit"


def test_size_limits(start, origin):
    origin.pad = b"x" * 600
    with start(cache={"max_entry_bytes": 1000, "max_total_bytes": 2000}) as gate:
        for path in "abcd":
            gate.get(f"/up/{path}")
        info = gate.get("/_echogate/cache").json()
        assert 0 < info["entries"] < 4 and 0 < info["bytes"] <= 2000
        assert state(gate.get("/up/d")) == "hit"
        origin.pad = b"x" * 1001
        assert [state(gate.get("/up/big")) for _ in range(2)] == ["miss", "miss"]


def test_switch_and_clear_while_running(gate):
    gate.get("/up/a")
    assert gate.put("/_echogate/cache", json={"enabled": False}).json()["enabled"] is False
    assert (gate.get("/up/a").text, state(gate.get("/up/a"))) == ("2", "bypass")
    gate.put("/_echogate/cache", json={"enabled": True})
    assert gate.get("/up/a").text == "1"

    info = gate.put("/_echogate/cache/up", json={"enabled": False}).json()
    assert (info["routes"]["up"]["enabled"], info["routes"]["other"]["enabled"]) == (False, True)
    assert state(gate.get("/up/a")) == "bypass"
    assert state(gate.get("/other/a")) == "miss"

    gate.put("/_echogate/cache/up", json={"enabled": True})
    assert gate.delete("/_echogate/cache").json() == {"deleted": 2, "edited": 0}
    assert state(gate.get("/up/a")) == "miss"


def test_switch_rejects_bad_input(gate):
    assert gate.put("/_echogate/cache", json={"enabled": "false"}).status_code == 422
    assert gate.put("/_echogate/cache/nope", json={"enabled": False}).status_code == 404
    assert gate.get("/_echogate/cache").json()["enabled"] is True


def test_can_start_disabled_then_enable(start):
    with start(cache={"enabled": False}) as gate:
        assert state(gate.get("/up/a")) == "bypass"
        gate.put("/_echogate/cache", json={"enabled": True})
        assert [state(gate.get("/up/a")) for _ in range(2)] == ["miss", "hit"]


def test_survives_restart_without_storing_credentials(start, tmp_path):
    headers = {"authorization": "Bearer TOPSECRET"}
    with start() as gate:
        gate.get("/up/a?token=TOPSECRET", headers=headers)
    path = tmp_path / "cache.db"
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert b"TOPSECRET" not in path.read_bytes()
    with start() as gate:
        assert state(gate.get("/up/a?token=TOPSECRET", headers=headers)) == "hit"


def test_broken_cache_does_not_break_requests(gate, tmp_path):
    with closing(sqlite3.connect(tmp_path / "cache.db")) as db:
        db.execute("DROP TABLE entries")
        db.commit()
    assert [gate.get("/up/a").text for _ in range(2)] == ["1", "2"]


def test_log_records_cache_status(start, tmp_path):
    with start() as gate:
        gate.get("/up/a")
        gate.get("/up/a")
        gate.post("/up/a")
    with closing(sqlite3.connect(tmp_path / "log.db")) as db:
        rows = db.execute(
            "SELECT cache, status, error, response_body, ttfb_ms IS NULL, response_headers"
            " FROM exchanges ORDER BY id"
        ).fetchall()
    assert [row[:5] for row in rows] == [
        ("miss", 200, None, "1", 0),
        ("hit", 200, None, "1", 1),
        ("bypass", 200, None, "2", 0),
    ]
    assert ["x-echogate-cache", "hit"] in json.loads(rows[1][5])
