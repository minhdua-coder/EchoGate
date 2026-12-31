"""Số liệu cho dashboard: mỗi dịch vụ, mỗi API được gọi bao nhiêu, mất bao lâu, trúng cache mấy."""

import math
import statistics
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from functools import lru_cache

from .compare import api_of

STATES = ("hit", "miss", "bypass")
_MINUTE, _HOUR, _DAY = 60, 3600, 86400
_STEPS = (
    *(n * _MINUTE for n in (1, 2, 5, 10, 15, 30)),
    *(n * _HOUR for n in (1, 2, 3, 6, 12)),
    _DAY,
)
_MAX_COLUMNS = 48  # Nhiều hơn thì cột trên biểu đồ quá mảnh.
_MAX_ROWS = 200

# (started_at, route, method, path, cache, ttfb_ms, duration_ms, lỗi)
Call = tuple[str, str | None, str, str, str, float | None, float, int]


@dataclass
class _Tally:
    states: Counter[str] = field(default_factory=Counter)
    failed: int = 0
    hit_ms: list[float] = field(default_factory=list)
    upstream_ms: list[float] = field(default_factory=list)  # Chỉ những lần dịch vụ đã trả lời.
    waited_ms: float = 0  # Mọi lần không lấy từ cache, kể cả lần chờ rồi báo lỗi.

    def add(self, cache: str, ttfb: float | None, duration: float, failed: int) -> None:
        self.states[cache] += 1
        self.failed += failed
        if cache == "hit":
            self.hit_ms.append(duration)
            return
        self.waited_ms += duration
        if ttfb is not None:
            self.upstream_ms.append(duration)

    def merge(self, other: "_Tally") -> None:
        self.states += other.states
        self.failed += other.failed
        self.hit_ms += other.hit_ms
        self.upstream_ms += other.upstream_ms
        self.waited_ms += other.waited_ms

    def saved_ms(self) -> float | None:
        """Ước tính: mỗi lần trúng cache đỡ được một lần chờ dịch vụ ở mức trung vị."""
        if not self.hit_ms:
            return 0
        if not self.upstream_ms:
            return None  # Không có lần nào gọi dịch vụ để so.
        gain = statistics.median(self.upstream_ms) - statistics.median(self.hit_ms)
        return max(0, gain) * len(self.hit_ms)

    def summary(self) -> dict[str, object]:
        return {
            "total": self.states.total(),
            **{state: self.states[state] for state in STATES},
            "failed": self.failed,
            "hit_ms": _median(self.hit_ms),
            "upstream_ms": _median(self.upstream_ms),
            "upstream_p95_ms": _p95(self.upstream_ms),
            "waited_ms": self.waited_ms,
        }


def _median(values: list[float]) -> float | None:
    return statistics.median(values) if values else None


def _p95(values: list[float]) -> float | None:
    return sorted(values)[math.ceil(len(values) * 0.95) - 1] if values else None


def _merged(tallies: Iterable[_Tally]) -> _Tally:
    total = _Tally()
    for each in tallies:
        total.merge(each)
    return total


def _saved(tallies: Iterable[_Tally]) -> float | None:
    """Cộng theo từng API, vì API nhanh và API chậm không so chung một trung vị được."""
    known = [saved for each in tallies if (saved := each.saved_ms()) is not None]
    return sum(known) if known else None


def step_for(seconds: float) -> int:
    for step in _STEPS:
        if seconds <= step * _MAX_COLUMNS:
            return step
    return math.ceil(seconds / _MAX_COLUMNS / _DAY) * _DAY


def usage(
    calls: Iterable[Call],
    blob_routes: set[str],
    *,
    since: datetime,
    until: datetime,
    by_api: bool = False,
    method: str | None = None,
    api: str | None = None,
    offset: int = 0,
) -> dict[str, object]:
    """Tổng, diễn biến theo thời gian, và từng dịch vụ (hoặc từng API khi `by_api`).

    `offset` là số giây lệch so với UTC, để cột một ngày bắt đầu lúc 0 giờ ở nơi người xem.
    """
    start, end = since.timestamp(), until.timestamp()
    step = step_for(end - start)
    first = math.floor((start + offset) / step)
    columns = [_Tally() for _ in range(max(1, math.ceil((end + offset) / step) - first))]
    apis: dict[tuple[str | None, str, str], _Tally] = {}
    name_of = lru_cache(maxsize=10_000)(api_of)
    for at, route, verb, path, cache, ttfb, duration, failed in calls:
        name = name_of(path, route in blob_routes)
        if api is not None and (verb, name) != (method, api):
            continue
        column = math.floor((datetime.fromisoformat(at).timestamp() + offset) / step) - first
        columns[column].add(cache, ttfb, duration, failed)
        apis.setdefault((route, verb, name), _Tally()).add(cache, ttfb, duration, failed)

    groups: dict[tuple[str | None, ...], list[_Tally]] = {}
    for key, tally in apis.items():
        groups.setdefault(key if by_api else key[:1], []).append(tally)
    rows = [
        {
            **dict(zip(("route", "method", "api"), key, strict=False)),
            **_merged(tallies).summary(),
            "saved_ms": _saved(tallies),
        }
        for key, tallies in groups.items()
    ]
    rows.sort(key=lambda row: -row["total"])
    return {
        "since": start,
        "until": end,
        "step": step,
        "total": {**_merged(apis.values()).summary(), "saved_ms": _saved(apis.values())},
        "columns": [
            {"at": (first + index) * step - offset, **each.summary()}
            for index, each in enumerate(columns)
        ],
        "rows": rows[:_MAX_ROWS],
        "more": max(0, len(rows) - _MAX_ROWS),
    }
