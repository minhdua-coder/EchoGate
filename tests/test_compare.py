import sqlite3
import time
from contextlib import closing, contextmanager

import httpx
import pytest

from echogate.app import create_app
from echogate.compare import api_of
from echogate.config import parse_config

from .conftest import serve
from .test_cache import origin  # noqa: F401


class Gate:
    def __init__(self, http):
        self.http, self.calls = http, 0

    def call(self, method="GET", path="/up/x", **options):
        response = self.http.request(method, path, **options)
        self.calls += 1
        return response

    def _settled(self):
        deadline = time.monotonic() + 5
        while self.http.get("/_echogate/stats").json()["total"] < self.calls:
            assert time.monotonic() < deadline
            time.sleep(0.02)

    def get(self, path, **params):
        self._settled()
        return self.http.get(f"/_echogate/{path}", params=params).raise_for_status().json()

    def reason(self, id=None):
        self._settled()
        return self.get(f"logs/{id or self.calls}")["reason"]


@pytest.fixture
def start(origin, tmp_path):  # noqa: F811
    @contextmanager
    def run(cache=None, **route):
        config = parse_config(
            {
                "log": {"path": str(tmp_path / "log.db"), "max_body_bytes": 1000},
                "cache": {
                    "path": str(tmp_path / "cache.db"),
                    "files_path": str(tmp_path / "files"),
                    **(cache or {}),
                },
                "routes": {"up": {"upstream": origin.url, **route}},
            }
        )
        with serve(create_app(config)) as url:
            with httpx.Client(base_url=url, timeout=5, trust_env=False) as client:
                yield Gate(client)

    return run


@pytest.fixture
def gate(start):
    with start() as gate:
        yield gate


def test_names_the_header_that_changed_even_when_the_log_masks_it(gate):
    gate.call(headers={"authorization": "Bearer first-token", "x-a": "1"})
    gate.call(headers={"authorization": "Bearer first-token", "x-a": "2", "x-b": "1"})
    gate.call(headers={"authorization": "Bearer other-token", "x-a": "1", "user-agent": "z"})
    assert gate.reason(1) == {"code": "first"}
    assert gate.reason(2) == {"code": "changed", "with": 1, "changed": ["header:x-a", "header:x-b"]}
    # So với lần giống nhất, không phải lần gần nhất.
    assert gate.reason(3) == {"code": "changed", "with": 1, "changed": ["header:authorization"]}
    found = gate.get("compare", a=1, b=3)
    assert found["in_key"] == [
        {"name": "header:authorization", "how": "masked", "a": "***", "b": "***"}
    ]
    assert [each["name"] for each in found["ignored"]] == ["header:user-agent"]
    assert "token" not in str(found)


def test_reasons_for_the_same_request(gate, origin):  # noqa: F811
    gate.call()
    gate.call()
    assert gate.reason() == {"code": "hit"}
    gate.call(headers={"cache-control": "no-cache"})
    assert gate.reason()["code"] == "no_cache"
    gate.call(headers={"cache-control": "no-store"})
    assert gate.reason()["code"] == "no_store"
    gate.http.delete("/_echogate/cache")
    gate.call()
    assert (gate.reason()["code"], gate.reason()["with"]) == ("removed", 3)
    gate.http.put("/_echogate/cache/up", json={"enabled": False})
    gate.call()
    assert gate.reason()["code"] == "route_off"
    gate.http.put("/_echogate/cache", json={"enabled": False})
    gate.call()
    assert gate.reason()["code"] == "off"


def test_expired(start):
    with start(cache_ttl=0.2) as gate:
        gate.call()
        time.sleep(0.4)
        gate.call()
        reason = gate.reason()
        assert (reason["code"], reason["with"], reason["ttl"]) == ("expired", 1, 0.2)
        assert reason["age"] > 0.2


@pytest.mark.parametrize(
    ("status", "headers", "detail"),
    [
        (500, [], "status"),
        (200, [(b"set-cookie", b"a=1")], "set_cookie"),
        (200, [(b"cache-control", b"no-store")], "forbidden"),
        (200, [(b"cache-control", b"max-age=0")], "no_time"),
        (200, [(b"vary", b"*")], "vary"),
        (200, [(b"content-type", b"text/event-stream")], "event_stream"),
    ],
)
def test_says_why_the_last_response_was_not_saved(gate, origin, status, headers, detail):  # noqa: F811
    origin.status, origin.headers = status, headers
    gate.call()
    gate.http.cookies.clear()  # Gửi lại cookie thì đã là một request khác.
    gate.call()
    reason = gate.reason()
    assert (reason["code"], reason["detail"], reason["status"]) == ("not_saved", detail, status)


def test_too_large_is_not_saved(start, origin):  # noqa: F811
    origin.pad = b"x" * 100
    with start(cache={"max_entry_bytes": 50}) as gate:
        gate.call()
        gate.call()
        assert gate.reason()["detail"] == "too_large"


def test_post_group_counts_repeats(gate):
    for value in (1, 1, 2):
        gate.call("POST", "/up/search/12", json={"q": value})
    gate.call("POST", "/up/search/34", json={"q": 1})
    gate.call("GET", "/up/search/12")
    items = gate.get("apis")["items"]
    assert [(each["method"], each["api"], each["total"]) for each in items] == [
        ("GET", "/up/search/{id}", 1),
        ("POST", "/up/search/{id}", 4),
    ]
    posts = items[1]
    assert (posts["repeats"], posts["hits"]) == (1, 0)
    assert posts["reasons"] == [{"code": "method", "detail": None, "count": 4}]
    assert posts["varying"] == [
        {"name": "body", "values": 2, "of": 4},
        {"name": "path", "values": 2, "of": 4},
    ]
    one = gate.get("api", route="up", method="POST", api="/up/search/{id}")
    assert [run["id"] for run in one["runs"]] == [4, 3, 2, 1]
    assert one["special"] is False
    assert [(run["nearest"], run["changed"]) for run in one["runs"]] == [
        (2, ["path"]), (2, ["body"]), (1, []), (None, [])
    ]  # fmt: skip
    missing = {"route": "up", "method": "PUT", "api": "/up/search/{id}"}
    assert gate.http.get("/_echogate/api", params=missing).status_code == 404


def test_compares_bodies_field_by_field(gate):
    long = "a" * 400
    gate.call("POST", json={"q": long + "x", "n": 1, "list": [1, 2], "password": "one"})
    gate.call("POST", json={"q": long + "y", "n": True, "list": [1], "password": "one"})
    body = gate.get("compare", a=1, b=2)["request_body"]
    assert [each["path"] for each in body["changes"]] == ["q", "n", "list[1]"]
    assert body["changes"][0]["a"] == "…" + "a" * 40 + "x"
    assert body["changes"][1:] == [
        {"path": "n", "a": "1", "b": "true"},
        {"path": "list[1]", "a": "2", "b": None},
    ]


def test_differences_the_log_cannot_show(gate):
    gate.call("POST", content=b'{"password": "one"}')
    gate.call("POST", content=b'{"password": "two"}')
    gate.call("POST", content=b'{"a":1,"b":2}', headers={"content-type": "application/json"})
    gate.call("POST", content=b'{"b":2,"a":1}', headers={"content-type": "application/json"})
    gate.call("POST", content=b'{"a": 1,"b":2}', headers={"content-type": "application/json"})
    gate.call("POST", content=b"x" * 1500 + b"1")
    gate.call("POST", content=b"x" * 1500 + b"2")

    def how(a, b):
        return gate.get("compare", a=a, b=b)["request_body"]["how"]

    assert [how(1, 2), how(3, 4), how(3, 5), how(6, 7), how(1, 1)] == [
        "masked", "format", "format", "beyond", "same"
    ]  # fmt: skip


def test_query_order_is_reported(gate):
    gate.call(path="/up/x?a=1&b=2")
    gate.call(path="/up/x?b=2&a=1")
    gate.call(path="/up/x?a=1&b=3")
    assert gate.reason(2)["changed"] == ["query"]
    assert gate.get("compare", a=1, b=2)["in_key"][0]["how"] == "order"
    assert gate.reason(3)["changed"] == ["query:b"]
    assert gate.get("compare", a=1, b=3)["in_key"] == [
        {"name": "query:b", "how": "value", "a": "2", "b": "3"}
    ]


def test_llm_uses_its_own_rules(start):
    with start(llm=True) as gate:
        path = "/up/v1/chat/completions"
        gate.call("POST", path, json={"model": "m"}, headers={"idempotency-key": "1"})
        gate.call("POST", path, json={"model": "m"}, headers={"idempotency-key": "2"})
        gate.call("GET", "/up/v1/models")
        reason = gate.reason(2)
        # Phản hồi giả không phải của LLM nên không được lưu.
        assert (reason["code"], reason["detail"]) == ("not_saved", "incomplete")
        assert gate.reason(3)["code"] == "other_call"


def test_azure_blob_ignores_the_signature(start):
    with start(azure_blob=True) as gate:
        gate.call(path="/up/box/a.txt?sv=1&sig=AAAA")
        gate.call(path="/up/box/b.txt?sv=1&sig=AAAA")
        gate.call(path="/up/box/a.txt?sv=2&sig=BBBB", headers={"range": "bytes=0-1"})
        gate.call("HEAD", "/up/box/a.txt?sv=1&sig=AAAA")
        reason = gate.reason(3)
        assert (reason["with"], reason["changed"]) == (1, ["header:range"])
        assert gate.reason(2)["changed"] == ["path"]
        assert gate.reason(4)["code"] == "other_call"
        assert gate.get("apis")["items"][1]["api"] == "/up/box/{file}"


def test_notes_hold_no_secret_and_need_the_cache_file(gate, tmp_path):
    gate.call(headers={"authorization": "Bearer LEAKLEAKLEAK"})
    gate.reason()
    with closing(sqlite3.connect(tmp_path / "log.db")) as db:
        parts, salt = db.execute("SELECT parts, salt FROM cache_notes").fetchone()
        assert "LEAK" not in parts
    with closing(sqlite3.connect(tmp_path / "cache.db")) as db:
        key = db.execute("SELECT value FROM salt").fetchone()[0]
    assert len(key) == 32
    assert key.hex() not in parts + salt


def test_rows_from_before_the_upgrade(start, tmp_path):
    with start() as gate:
        gate.call(headers={"authorization": "Bearer some-token", "x-a": "1"})
        gate.call(headers={"authorization": "Bearer some-token", "x-a": "2"})
        gate.reason()
    with closing(sqlite3.connect(tmp_path / "log.db")) as db, db:
        db.execute("DROP TABLE cache_notes")
    with start() as gate:
        gate.calls = 3
        gate.http.get("/up/x")
        assert gate.reason(1) == {"code": "old_log"}
        assert gate.reason(3) == {"code": "first"}
        found = gate.get("compare", a=1, b=2)
        assert found["exact"] is False
        assert [(each["name"], each["how"]) for each in found["in_key"]] == [
            ("header:authorization", "unknown"),
            ("header:x-a", "value"),
        ]


def test_new_cache_file_does_not_look_like_a_change(start, tmp_path):
    with start() as gate:
        gate.call()
        gate.reason()
    for file in tmp_path.glob("cache.db*"):
        file.unlink()
    with start() as gate:
        gate.calls = 1
        gate.call()
        assert gate.reason() == {"code": "first"}


def test_requests_that_match_no_route(gate):
    gate.call(path="/nothing/x")
    assert gate.reason() is None
    assert gate.get("apis")["items"] == []


@pytest.mark.parametrize(
    ("path", "api"),
    [
        ("/up/users/12/orders/7", "/up/users/{id}/orders/{id}"),
        ("/up/0f8fad5b-d9cb-469f-a165-70867728950e", "/up/{id}"),
        ("/up/612b6eb26a214a24800a847667cf5d68", "/up/{id}"),
        ("/up/api/2.0/v1/query", "/up/api/2.0/v1/query"),
        ("/up", "/up"),
    ],
)
def test_api_of(path, api):
    assert api_of(path) == api
