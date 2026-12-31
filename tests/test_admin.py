import sqlite3
import time
from contextlib import closing

import httpx
import pytest

from echogate import logs as logs_module
from echogate.app import create_app
from echogate.config import parse_config

from .conftest import serve


@pytest.fixture
def search(gate):
    """Tìm tới khi hết log, như trang web làm."""

    def run(**params):
        found, before = [], None
        while True:
            query = params if before is None else {**params, "before": before}
            page = gate.get("/_echogate/logs", params=query).raise_for_status().json()
            found += page["items"]
            before = page["next"]
            if before is None:
                return [item["path"] for item in found]

    return run


@pytest.fixture
def settled(gate):
    """Chờ tới khi đủ dòng log, vì log được ghi sau khi phản hồi đã gửi xong."""

    def wait(count):
        deadline = time.monotonic() + 5
        while gate.get("/_echogate/stats").json()["total"] < count:
            assert time.monotonic() < deadline
            time.sleep(0.02)

    return wait


def test_search_covers_every_part_and_ignores_case(gate, search, settled):
    gate.post("/up/body", json={"hỏi": "XIN CHÀO Đua"})
    gate.get("/up/t%C3%ACm?q=c%C3%A0+ph%C3%AA")
    gate.get("/up/header", headers={"X-Tenant": "Acme"})
    gate.get("/up/teapot")
    settled(4)
    assert search(q="xin chào đua") == ["/up/body"]
    assert search(q="TÌM") == ["/up/t%C3%ACm"]
    assert search(q="cà phê") == ["/up/t%C3%ACm"]
    assert search(q="acme") == ["/up/header"]
    assert search(q="418") == ["/up/teapot"]
    assert search(q="100%_") == []
    assert search() == ["/up/teapot", "/up/header", "/up/t%C3%ACm", "/up/body"]


def test_filters(gate, search, settled):
    gate.get("/up/a")
    gate.get("/up/a")
    gate.get("/based/b")
    gate.get("/down/c")
    settled(4)
    assert search(route="based") == ["/based/b"]
    assert search(cache="hit") == ["/up/a"]
    assert search(failed=True) == ["/down/c"]
    assert search(cache="miss", route="up") == ["/up/a"]
    assert gate.get("/_echogate/logs", params={"cache": "x"}).status_code == 422
    assert gate.get("/_echogate/logs", params={"limit": 0}).status_code == 422


@pytest.mark.parametrize("budget", [0.5, 0])
def test_paging_loses_and_repeats_nothing(gate, settled, search, monkeypatch, budget):
    monkeypatch.setattr(logs_module, "_WINDOW", 3)
    monkeypatch.setattr(logs_module, "_TIME_BUDGET", budget)
    for n in range(10):
        gate.post(f"/up/{n}")
    settled(10)
    # Hết giờ ngay từ đầu thì mỗi lượt vẫn phải tiến được.
    assert search(limit=4) == [f"/up/{n}" for n in reversed(range(10))]
    assert search(limit=1, q="/up/2") == ["/up/2"]
    page = gate.get("/_echogate/logs", params={"after": 8}).json()
    assert [item["id"] for item in page["items"]] == [10, 9]
    assert (page["next"], page["latest"]) == (None, 10)


def test_one_log_and_stats(gate, settled):
    gate.get("/up/a")
    gate.get("/up/a")
    gate.get("/nope")
    settled(3)
    log = gate.get("/_echogate/logs/1").json()
    assert log["path"] == "/up/a"
    assert ["x-echogate-cache", "miss"] in log["response_headers"]
    assert '"method": "GET"' in log["response_body"]
    assert gate.get("/_echogate/logs/99").status_code == 404
    stats = gate.get("/_echogate/stats").json()
    assert (stats["total"], stats["failed"], stats["hits"], stats["misses"]) == (3, 1, 1, 1)
    assert stats["hit_ms"] > 0 and stats["upstream_ms"] > 0


def test_only_local_names_may_read_or_switch(gate):
    for host in ("evil.example", "127.0.0.1.evil.example", "", "[", "a@127.0.0.1x"):
        for path in ("/_echogate/logs", "/_echogate/cache", "/_echogate/"):
            assert gate.get(path, headers={"Host": host}).status_code == 403
        response = gate.put("/_echogate/cache", json={"enabled": False}, headers={"Host": host})
        assert response.status_code == 403
    for host in ("localhost:8080", "192.168.1.5:8080", "[::1]:8080"):
        assert gate.get("/_echogate/cache", headers={"Host": host}).json()["enabled"] is True


def test_page_and_its_files(gate, settled):
    page = gate.get("/_echogate/")
    assert page.headers["content-type"].startswith("text/html")
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    for name in ("app.js", "dashboard.js"):
        found = gate.get(f"/_echogate/{name}").headers["content-type"]
        assert found.startswith("text/javascript")
    assert gate.get("/_echogate/style.css").headers["content-type"].startswith("text/css")
    assert gate.get("/_echogate").headers["location"] == "/_echogate/"
    # Xem log không được sinh thêm log.
    gate.get("/up/x")
    settled(1)
    assert gate.get("/_echogate/stats").json()["total"] == 1


def test_log_disabled(upstream, tmp_path):
    config = parse_config(
        {
            "log": {"path": str(tmp_path / "off.db"), "enabled": False},
            "cache": {"path": str(tmp_path / "cache.db")},
            "routes": {"up": {"upstream": upstream.url}},
        }
    )
    with serve(create_app(config)) as url, httpx.Client(base_url=url, trust_env=False) as client:
        assert client.get("/_echogate/logs").status_code == 409
        assert client.get("/_echogate/cache").status_code == 200
        assert client.get("/_echogate/").status_code == 200


def test_reader_handles_odd_paths(tmp_path):
    path = tmp_path / "a b#c?đ.db"
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE exchanges (id INTEGER PRIMARY KEY)")
    with logs_module.LogReader(str(path))._connect() as db:
        assert db.execute("SELECT count(*) FROM exchanges").fetchone()[0] == 0
