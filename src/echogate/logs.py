"""Đọc và tìm trong file log mà `recorder.py` đang ghi."""

import json
import sqlite3
import statistics
import time
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import unquote

from .usage import Call

_SUMMARY = "id, started_at, route, method, path, query, status, error, cache, ttfb_ms, duration_ms"
_SUMMARY += ", llm_key IS NOT NULL AS llm, replay_of"
_SUMMARY += ", (SELECT why FROM cache_notes WHERE cache_notes.id = exchanges.id) AS why"
_FAILED = "(error IS NOT NULL OR status IS NULL OR status >= 400)"

# Tìm lần lượt từng cụm dòng, dừng khi hết giờ và trả về chỗ đã tìm tới. Nhờ vậy file log lớn
# đến đâu thì mỗi lượt gọi vẫn ngắn, và trang web bỏ dở được khi người dùng gõ từ khác.
_RECENT = 3000  # Gom nhóm và tìm lý do trong ngần này dòng log.
_WINDOW = 200
_TIME_BUDGET = 0.5


def _contains(needle: str, path: str, query: str, *fields: object) -> bool:
    # LIKE của SQLite chỉ bỏ qua hoa thường với chữ không dấu, nên so bằng Python.
    texts = (path, unquote(path), query, unquote(query.replace("+", " ")), *fields)
    return any(needle in str(text).casefold() for text in texts if text is not None)


class LogReader:
    """Mỗi lần gọi mở một kết nối chỉ đọc riêng, nên không vướng luồng đang ghi."""

    def __init__(self, path: str) -> None:
        self._uri = Path(path).resolve().as_uri() + "?mode=ro"

    def _connect(self) -> closing[sqlite3.Connection]:
        db = sqlite3.connect(self._uri, uri=True)
        db.row_factory = sqlite3.Row
        db.create_function("contains", -1, _contains, deterministic=True)
        return closing(db)

    def search(
        self,
        *,
        text: str = "",
        route: str | None = None,
        cache: str | None = None,
        failed: bool = False,
        before: int | None = None,
        after: int = 0,
        limit: int = 50,
    ) -> dict[str, object]:
        """Các dòng có `after < id < before`, mới nhất trước.

        `next` là giá trị `before` để tìm tiếp, None khi đã hết; có thể khác None dù `items` rỗng.
        """
        where = ["id >= :low", "id < :high"]
        if route is not None:
            where.append("route = :route")
        if cache is not None:
            where.append("cache = :cache")
        if failed:
            where.append(_FAILED)
        if text:
            # Đặt cuối cùng để chỉ đọc nội dung của những dòng đã qua các điều kiện trên.
            where.append(
                "contains(:text, path, query, method, status, error, request_headers,"
                " request_body, response_headers, response_body, sent_url, sent_headers)"
            )
        sql = f"SELECT {_SUMMARY} FROM exchanges WHERE {' AND '.join(where)}"
        sql += " ORDER BY id DESC LIMIT :limit"

        deadline = time.monotonic() + _TIME_BUDGET
        items: list[dict[str, object]] = []
        with self._connect() as db:
            first, latest = db.execute(
                "SELECT coalesce(min(id), 1), coalesce(max(id), 0) FROM exchanges"
            ).fetchone()
            floor = max(first, after + 1)
            high = latest + 1 if before is None else min(before, latest + 1)
            while high > floor:
                low = max(floor, high - _WINDOW)
                values = {
                    "low": low, "high": high, "route": route, "cache": cache,
                    "text": text.casefold(), "limit": limit - len(items),
                }  # fmt: skip
                items += map(dict, db.execute(sql, values))
                if len(items) == limit:
                    high = items[-1]["id"]
                    break
                high = low
                if time.monotonic() >= deadline:
                    break
        return {"items": items, "next": high if high > floor else None, "latest": latest}

    def get(self, id: int) -> dict[str, object] | None:
        with self._connect() as db:
            row = db.execute(
                "SELECT exchanges.*, salt, parts FROM exchanges LEFT JOIN cache_notes USING (id)"
                " WHERE id = ?",
                (id,),
            ).fetchone()
        if row is None:
            return None
        return {
            **row,
            "request_headers": json.loads(row["request_headers"]),
            "response_headers": json.loads(row["response_headers"]),
            "sent_headers": row["sent_headers"] and json.loads(row["sent_headers"]),
            "parts": row["parts"] and json.loads(row["parts"]),
        }

    def recent(
        self, *, route: str | None = None, method: str | None = None, until: int | None = None
    ) -> list[dict[str, object]]:
        """Các dòng log gần đây tới hết `until`, từ cũ tới mới, không kèm header và body."""
        where = ["route IS NOT NULL", "id > :until - :recent", "id <= :until"]
        if route is not None:
            where.append("route = :route")
        if method is not None:
            where.append("method = :method")
        with self._connect() as db:
            if until is None:
                until = db.execute("SELECT coalesce(max(id), 0) FROM exchanges").fetchone()[0]
            rows = db.execute(
                "SELECT id, started_at, route, method, path, query, status, error, cache,"
                " duration_ms, why, saved, ttl, salt, parts"
                " FROM exchanges LEFT JOIN cache_notes USING (id)"
                f" WHERE {' AND '.join(where)} ORDER BY id",
                {"route": route, "method": method, "until": until, "recent": _RECENT},
            ).fetchall()
        return [{**row, "parts": row["parts"] and json.loads(row["parts"])} for row in rows]

    def first_at(self) -> datetime | None:
        with self._connect() as db:
            found = db.execute("SELECT min(started_at) FROM exchanges").fetchone()[0]
        return found and datetime.fromisoformat(found)

    def calls(self, since: datetime, until: datetime, route: str | None = None) -> list[Call]:
        """Mọi lần gọi trong khoảng `since <= giờ gọi < until`, chỉ các cột nằm trước body."""
        where = "started_at >= :since AND started_at < :until"
        if route is not None:
            where += " AND route = :route"
        since, until = (
            at.astimezone(UTC).isoformat(timespec="milliseconds") for at in (since, until)
        )
        with self._connect() as db:
            db.row_factory = None
            return db.execute(
                "SELECT started_at, route, method, path, cache, ttfb_ms, duration_ms,"
                f" {_FAILED} FROM exchanges WHERE {where}",
                {"since": since, "until": until, "route": route},
            ).fetchall()

    def stats(self, hours: int = 24) -> dict[str, object]:
        since = (datetime.now(UTC) - timedelta(hours=hours)).isoformat(timespec="milliseconds")
        with self._connect() as db:
            rows = db.execute(
                f"SELECT cache, duration_ms, ttfb_ms, {_FAILED} FROM exchanges"
                " WHERE started_at >= ?",
                (since,),
            ).fetchall()
        hits = [ms for cache, ms, *_ in rows if cache == "hit"]
        # Có ttfb_ms nghĩa là dịch vụ đã trả lời, nên không tính lỗi do cổng sinh ra.
        others = [ms for _, ms, ttfb, _ in rows if ttfb is not None]
        return {
            "hours": hours,
            "total": len(rows),
            "failed": sum(failed for *_, failed in rows),
            "hits": len(hits),
            "misses": sum(cache == "miss" for cache, *_ in rows),
            # Trung vị, vì vài stream dài sẽ kéo lệch số trung bình.
            "hit_ms": statistics.median(hits) if hits else None,
            "upstream_ms": statistics.median(others) if others else None,
        }
