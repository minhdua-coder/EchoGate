from datetime import UTC, datetime, timedelta

import pytest

from echogate.usage import step_for, usage

from .test_admin import settled  # noqa: F401

START = datetime(2026, 1, 1, tzinfo=UTC)


def call(minute, path="/up/x", cache="miss", ms=100.0, route="up", method="GET", failed=0):
    at = (START + timedelta(minutes=minute)).isoformat(timespec="milliseconds")
    return (at, route, method, path, cache, None if cache == "hit" else ms / 2, ms, failed)


def run(calls, hours=1, **options):
    return usage(calls, set(), since=START, until=START + timedelta(hours=hours), **options)


def test_counts_times_and_columns_agree():
    found = run(
        [call(n, ms=100.0 * (n + 1)) for n in range(20)]
        + [call(30, cache="hit", ms=2.0), call(59, cache="bypass", ms=50.0, failed=1)]
    )
    total = found["total"]
    assert [total[name] for name in ("total", "hit", "miss", "bypass", "failed")] == [
        22, 1, 20, 1, 1,
    ]  # fmt: skip
    assert (total["hit_ms"], total["upstream_ms"], total["upstream_p95_ms"]) == (2, 1000, 1900)
    assert total["waited_ms"] == 21050
    assert total["saved_ms"] == 998
    assert found["step"] == 120 and len(found["columns"]) == 30
    assert sum(each["total"] for each in found["columns"]) == 22
    assert found["columns"][15]["hit"] == 1
    assert found["columns"][16]["upstream_ms"] is None


def test_saving_is_estimated_per_api():
    calls = [call(1, "/up/slow", ms=1000.0)] + [call(1, "/up/fast", ms=10.0)] * 9
    calls += [call(2, "/up/fast", "hit", 1.0)] * 10 + [call(2, "/up/only-hits", "hit", 1.0)]
    assert run(calls)["total"]["saved_ms"] == 90
    assert run([call(1, cache="hit")])["total"]["saved_ms"] is None


def test_waiting_for_an_error_counts_as_waiting_only():
    at, route, method, path, cache, _, ms, _ = call(1, ms=5000.0)
    total = run([(at, route, method, path, cache, None, ms, 1)])["total"]
    assert (total["waited_ms"], total["upstream_ms"]) == (5000, None)


def test_groups_by_service_then_by_api():
    calls = [call(1, "/up/users/1"), call(1, "/up/users/2"), call(1, "/up/users/2", method="POST")]
    calls += [call(1, "/b/y", route="b"), call(1, "/nope", route=None, failed=1)]
    assert [(row["route"], row["total"]) for row in run(calls)["rows"]] == [
        ("up", 3), ("b", 1), (None, 1),
    ]  # fmt: skip
    rows = run(calls[:3], by_api=True)["rows"]
    assert [(row["method"], row["api"], row["total"]) for row in rows] == [
        ("GET", "/up/users/{id}", 2), ("POST", "/up/users/{id}", 1),
    ]  # fmt: skip
    one = run(calls[:3], by_api=True, method="POST", api="/up/users/{id}")
    assert one["total"]["total"] == 1 and sum(each["total"] for each in one["columns"]) == 1


def test_day_columns_start_at_local_midnight():
    calls = [call(16 * 60 + 59), call(17 * 60)]  # 23:59 và 0:00 giờ Việt Nam.
    found = run(calls, hours=24 * 30, offset=7 * 3600)
    assert found["step"] == 86400
    assert [each["total"] for each in found["columns"][:3]] == [1, 1, 0]
    assert found["columns"][1]["at"] == START.timestamp() + 17 * 3600


@pytest.mark.parametrize("days", [1 / 24, 1, 7, 30, 365, 9999])
def test_number_of_columns_is_bounded(days):
    assert days * 86400 / step_for(days * 86400) <= 48


def test_endpoint_filters_by_time_and_route(gate, settled):  # noqa: F811
    gate.get("/up/a")
    gate.get("/up/a")
    gate.post("/based/b")
    gate.get("/nope")
    settled(4)

    def get(**params):
        return gate.get("/_echogate/usage", params=params)

    now = datetime.now(UTC)
    hour = {"since": (now - timedelta(hours=1)).isoformat()}
    for params in ({}, hour):
        found = get(**params).json()
        assert {row["route"]: row["total"] for row in found["rows"]} == {
            "up": 2, "based": 1, None: 1,
        }  # fmt: skip
        assert (found["total"]["hit"], found["total"]["failed"]) == (1, 1)
    assert get(until=(now - timedelta(hours=1)).isoformat(), **{
        "since": (now - timedelta(hours=2)).isoformat()}).json()["total"]["total"] == 0  # fmt: skip
    found = get(route="up").json()
    assert [(row["api"], row["hit"], row["miss"]) for row in found["rows"]] == [("/up/a", 1, 1)]
    assert get(route="up", method="GET", api="/up/a").json()["total"]["total"] == 2
    assert get(api="/up/a").status_code == 422
    assert get(since="2026-01-01T00:00:00").status_code == 422
    assert get(since="2026-01-02T00:00:00Z", until="2026-01-01T00:00:00Z").status_code == 422


def test_endpoint_with_an_empty_log(gate):
    found = gate.get("/_echogate/usage").json()
    assert found["total"]["total"] == 0 and found["rows"] == []
