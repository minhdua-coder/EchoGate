"""Cache phản hồi HTTP trong SQLite, theo nội dung request và người gọi, có thời hạn."""

import hashlib
import json
import logging
import os
import sqlite3
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from typing import TypeVar

import anyio.to_thread
import httpx

from .config import CacheConfig, Route
from .headers import RawHeaders

logger = logging.getLogger("echogate")

T = TypeVar("T")

# Mọi header khác đều nằm trong khoá, kể cả Authorization, Cookie và header tự đặt như X-Tenant,
# nên người dùng này không bao giờ nhận kết quả của người dùng khác. Các header dưới đây không
# ảnh hưởng tới kết quả, hoặc đổi theo từng request; nếu upstream nói ngược lại qua Vary thì
# phản hồi không được lưu.
_NOT_IN_KEY = frozenset(
    {
        b"user-agent", b"content-length", b"cache-control", b"pragma",
        b"request-id", b"x-request-id", b"x-correlation-id", b"postman-token",
        b"traceparent", b"tracestate", b"sentry-trace", b"x-amzn-trace-id",
        b"x-cloud-trace-context", b"b3", b"x-b3-traceid", b"x-b3-spanid", b"x-b3-parentspanid",
        b"x-b3-sampled",
    }
)  # fmt: skip

_SCHEMA = """
CREATE TABLE IF NOT EXISTS entries (
    key TEXT PRIMARY KEY,       -- băm của request, không chứa token ở dạng đọc được
    resource TEXT NOT NULL,     -- băm của route và đường dẫn, để xoá khi có lệnh ghi
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    size INTEGER NOT NULL,
    headers TEXT NOT NULL,
    body BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS entries_expires_at ON entries (expires_at);
CREATE INDEX IF NOT EXISTS entries_resource ON entries (resource);
"""


@dataclass(frozen=True)
class Entry:
    headers: RawHeaders
    body: bytes
    age: int


def _hash(*parts: object) -> str:
    return hashlib.sha256(repr(parts).encode()).hexdigest()


def request_key(route: Route, method: str, target: bytes, headers: RawHeaders, body: bytes) -> str:
    kept = sorted((n.lower(), v) for n, v in headers if n.lower() not in _NOT_IN_KEY)
    digest = hashlib.sha256(body).hexdigest()
    return _hash(route.name, route.upstream, method, target, kept, digest)


def resource_key(route: Route, path: bytes) -> str:
    return _hash(route.name, path)


def cache_control(value: str) -> dict[str, str]:
    directives = {}
    for part in value.split(","):
        name, _, argument = part.partition("=")
        directives[name.strip().lower()] = argument.strip(' "')
    return directives


def lifetime(status: int, headers: httpx.Headers, ttl: float) -> float:
    """Số giây được giữ phản hồi này, 0 nghĩa là không lưu. Upstream chỉ có thể rút ngắn `ttl`."""
    # Set-Cookie: lưu lại sẽ phát cùng một phiên đăng nhập cho nhiều người chưa đăng nhập.
    if status != 200 or "set-cookie" in headers:
        return 0
    # Phản hồi kết thúc bằng cách đóng kết nối thì không biết được là đủ hay bị đứt.
    if "content-length" not in headers and "transfer-encoding" not in headers:
        return 0
    if headers.get("content-type", "").lower().startswith("text/event-stream"):
        return 0
    vary = {name.strip().lower().encode() for name in headers.get("vary", "").split(",")}
    if b"*" in vary or vary & _NOT_IN_KEY:
        return 0

    control = cache_control(headers.get("cache-control", ""))
    if "no-store" in control or "no-cache" in control:
        return 0
    try:
        if "max-age" in control:
            ttl = min(ttl, int(control["max-age"]) - int(headers.get("age", 0)))
        elif "expires" in headers:
            ttl = min(ttl, parsedate_to_datetime(headers["expires"]).timestamp() - time.time())
    except (ValueError, OverflowError):
        return 0  # RFC 9111: thời hạn không đọc được thì coi như đã hết hạn.
    return max(ttl, 0)


class Cache:
    """`enabled` và `routes` đổi được khi cổng đang chạy. Lỗi SQLite không làm hỏng request."""

    def __init__(self, config: CacheConfig, routes: Mapping[str, Route]) -> None:
        self.enabled = config.enabled
        self.routes = {name: route.cache for name, route in routes.items()}
        self.ttl = config.ttl
        self.max_entry_bytes = config.max_entry_bytes
        self._max_total_bytes = config.max_total_bytes
        self._path = config.path
        self._lock = threading.Lock()

    def active(self, route: Route, method: str) -> bool:
        return self.enabled and self.routes[route.name] and method in route.cache_methods

    def ttl_for(self, route: Route) -> float:
        return self.ttl if route.cache_ttl is None else route.cache_ttl

    def open(self) -> None:
        # Phản hồi được lưu nguyên văn, nên chỉ chủ file được đọc.
        os.close(os.open(self._path, os.O_CREAT | os.O_RDWR, 0o600))
        self._db = sqlite3.connect(self._path, check_same_thread=False)
        self._db.execute("PRAGMA journal_mode = WAL")
        self._db.execute("PRAGMA synchronous = NORMAL")
        self._db.execute("PRAGMA secure_delete = ON")  # Mục đã xoá không còn đọc được từ file.
        self._db.executescript(_SCHEMA)
        with self._db:
            self._db.execute("DELETE FROM entries WHERE expires_at <= ?", (time.time(),))
        self._bytes = self._total()

    def close(self) -> None:
        self._db.close()

    async def get(self, key: str) -> Entry | None:
        return await self._run(lambda: self._get(key))

    async def put(
        self, key: str, resource: str, headers: RawHeaders, body: bytes, ttl: float
    ) -> None:
        await self._run(lambda: self._put(key, resource, headers, body, ttl))

    async def forget(self, resource: str) -> None:
        await self._run(lambda: self._delete("resource = ?", resource))

    async def clear(self) -> int:
        """Trả về số mục đã xoá. Lỗi được báo ra, vì đây là lệnh của người dùng."""
        return await anyio.to_thread.run_sync(self._locked, lambda: self._delete("1"))

    async def stats(self) -> dict[str, int]:
        return await anyio.to_thread.run_sync(self._locked, self._stats)

    async def _run(self, work: Callable[[], T]) -> T | None:
        try:
            return await anyio.to_thread.run_sync(self._locked, work)
        except sqlite3.Error as exc:
            logger.error("cache lỗi, bỏ qua cache cho request này: %s", exc)
            return None

    def _locked(self, work: Callable[[], T]) -> T:
        with self._lock:
            before = self._bytes
            try:
                with self._db:
                    return work()
            except BaseException:
                self._bytes = before  # Giao dịch đã được hoàn lại.
                raise

    def _total(self) -> int:
        return self._db.execute("SELECT coalesce(sum(size), 0) FROM entries").fetchone()[0]

    def _stats(self) -> dict[str, int]:
        count, size = self._db.execute(
            "SELECT count(*), coalesce(sum(size), 0) FROM entries WHERE expires_at > ?",
            (time.time(),),
        ).fetchone()
        return {"entries": count, "bytes": size}

    def _get(self, key: str) -> Entry | None:
        now = time.time()
        row = self._db.execute(
            "SELECT headers, body, created_at FROM entries WHERE key = ? AND expires_at > ?",
            (key, now),
        ).fetchone()
        if row is None:
            return None
        headers = [(n.encode("latin-1"), v.encode("latin-1")) for n, v in json.loads(row[0])]
        return Entry(headers, row[1], max(0, int(now - row[2])))

    def _put(self, key: str, resource: str, headers: RawHeaders, body: bytes, ttl: float) -> None:
        now = time.time()
        text = json.dumps([[n.decode("latin-1"), v.decode("latin-1")] for n, v in headers])
        size = len(body) + len(text)
        self._delete("key = ? OR expires_at <= ?", key, now)
        while self._bytes + size > self._max_total_bytes:
            if not self._delete("key IN (SELECT key FROM entries ORDER BY expires_at LIMIT 20)"):
                return  # Một mình mục này đã lớn hơn cả cache.
        self._db.execute(
            "INSERT INTO entries VALUES (?, ?, ?, ?, ?, ?, ?)",
            (key, resource, now, now + ttl, size, text, body),
        )
        self._bytes += size

    def _delete(self, where: str, *values: object) -> int:
        sizes = self._db.execute(
            f"DELETE FROM entries WHERE {where} RETURNING size", values
        ).fetchall()
        self._bytes -= sum(size for (size,) in sizes)
        return len(sizes)
