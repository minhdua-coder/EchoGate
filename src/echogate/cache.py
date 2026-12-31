"""Cache phản hồi HTTP trong SQLite, theo nội dung request và người gọi, có thời hạn."""

import hashlib
import json
import logging
import os
import secrets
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
from .files import FileStore
from .headers import RawHeaders
from .llm import Call, key_headers

logger = logging.getLogger("echogate")

T = TypeVar("T")

# Mọi header khác đều nằm trong khoá, kể cả Authorization, Cookie và header tự đặt như X-Tenant,
# nên người dùng này không bao giờ nhận kết quả của người dùng khác. Các header dưới đây không
# ảnh hưởng tới kết quả, hoặc đổi theo từng request; nếu upstream nói ngược lại qua Vary thì
# phản hồi không được lưu.
NOT_IN_KEY = frozenset(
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
    edited INTEGER NOT NULL DEFAULT 0,  -- 1: output do người dùng nhập
    body BLOB NOT NULL
);
-- Input nguyên văn của các lần gọi LLM, để copy và sửa output. Header không được lưu ở đây.
CREATE TABLE IF NOT EXISTS llm_inputs (
    key TEXT PRIMARY KEY,
    used_at REAL NOT NULL,
    size INTEGER NOT NULL,
    api TEXT NOT NULL,
    stream TEXT NOT NULL,
    model TEXT NOT NULL,
    body BLOB NOT NULL
);
-- Để dấu vân tay trong file log không dò ngược được ra khoá nếu chỉ có file log.
CREATE TABLE IF NOT EXISTS salt (id INTEGER PRIMARY KEY CHECK (id = 1), value BLOB NOT NULL);
CREATE INDEX IF NOT EXISTS llm_inputs_used_at ON llm_inputs (used_at);
CREATE INDEX IF NOT EXISTS entries_expires_at ON entries (expires_at);
CREATE INDEX IF NOT EXISTS entries_resource ON entries (resource);
"""


_INPUT_TTL = 7 * 24 * 3600  # Tính từ lần gọi gần nhất.
_FOREVER = 253402300799.0  # Cuối năm 9999.


@dataclass(frozen=True)
class Entry:
    headers: RawHeaders
    body: bytes
    age: int
    edited: bool = False
    expires_at: float | None = None  # None: không hết hạn

    def text(self) -> str:
        return httpx.Response(200, headers=self.headers, content=self.body).text


def _hash(*parts: object) -> str:
    return hashlib.sha256(repr(parts).encode()).hexdigest()


def kept_headers(route: Route, headers: RawHeaders) -> RawHeaders:
    if route.llm:
        headers = key_headers(headers)
    return [(n.lower(), v) for n, v in headers if n.lower() not in NOT_IN_KEY]


def request_key(route: Route, method: str, target: bytes, headers: RawHeaders, body: bytes) -> str:
    kept = sorted(kept_headers(route, headers))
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


def lifetime(status: int, headers: httpx.Headers, ttl: float) -> tuple[float, str | None]:
    """(số giây được giữ phản hồi này, lý do nếu không lưu). Upstream chỉ rút ngắn được `ttl`."""
    # Set-Cookie: lưu lại sẽ phát cùng một phiên đăng nhập cho nhiều người chưa đăng nhập.
    if status != 200:
        return 0, "status"
    if "set-cookie" in headers:
        return 0, "set_cookie"
    # Phản hồi kết thúc bằng cách đóng kết nối thì không biết được là đủ hay bị đứt.
    if "content-length" not in headers and "transfer-encoding" not in headers:
        return 0, "no_length"
    if headers.get("content-type", "").lower().startswith("text/event-stream"):
        return 0, "event_stream"
    vary = {name.strip().lower().encode() for name in headers.get("vary", "").split(",")}
    if b"*" in vary or vary & NOT_IN_KEY:
        return 0, "vary"

    control = cache_control(headers.get("cache-control", ""))
    if "no-store" in control or "no-cache" in control:
        return 0, "forbidden"
    try:
        if "max-age" in control:
            ttl = min(ttl, int(control["max-age"]) - int(headers.get("age", 0)))
        elif "expires" in headers:
            ttl = min(ttl, parsedate_to_datetime(headers["expires"]).timestamp() - time.time())
    except (ValueError, OverflowError):
        ttl = 0  # RFC 9111: thời hạn không đọc được thì coi như đã hết hạn.
    return (ttl, None) if ttl > 0 else (0, "no_time")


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
        # File tải từ Azure Blob nằm ngoài SQLite. None: không có route nào cần.
        self.files: FileStore | None = None
        if any(route.azure_blob for route in routes.values()):
            self.files = FileStore(config.files_path, config.files_max_total_bytes)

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
            self._db.execute("INSERT OR IGNORE INTO salt VALUES (1, ?)", (secrets.token_bytes(32),))
        self.salt: bytes = self._db.execute("SELECT value FROM salt").fetchone()[0]
        # File tạo từ bản chưa có LLM.
        if "edited" not in {row[1] for row in self._db.execute("PRAGMA table_info(entries)")}:
            self._db.execute("ALTER TABLE entries ADD COLUMN edited INTEGER NOT NULL DEFAULT 0")
        with self._db:
            self._db.execute("DELETE FROM entries WHERE expires_at <= ?", (time.time(),))
            self._db.execute(
                "DELETE FROM llm_inputs WHERE used_at <= ?", (time.time() - _INPUT_TTL,)
            )
        self._bytes = self._total("entries")
        self._input_bytes = self._total("llm_inputs")
        if self.files:
            self.files.open()

    def close(self) -> None:
        self._db.close()
        if self.files:
            self.files.close()

    async def get(self, key: str) -> Entry | None:
        return await self._run(lambda: self._get(key))

    async def put(
        self, key: str, resource: str, headers: RawHeaders, body: bytes, ttl: float
    ) -> bool | None:
        """False nếu không còn chỗ, None nếu SQLite lỗi."""
        return await self._run(lambda: self._put(key, resource, headers, body, ttl))

    async def forget(self, resource: str) -> None:
        await self._run(lambda: self._delete("resource = ?", resource))

    async def remember_input(self, key: str, call: Call) -> None:
        await self._run(lambda: self._remember_input(key, call))

    # Các hàm dưới đây báo lỗi ra ngoài, vì là lệnh của người dùng.

    async def clear(self, everything: bool = False) -> int:
        """Trả về số mục đã xoá. Giữ lại output do người dùng nhập, trừ khi `everything`."""

        def work() -> int:
            if everything:
                self._db.execute("DELETE FROM llm_inputs")
                self._input_bytes = 0
            return self._delete("1" if everything else "edited = 0")

        deleted = await anyio.to_thread.run_sync(self._locked, work)
        return deleted + (await self.files.clear() if self.files else 0)

    async def llm_call(self, key: str) -> tuple[Call | None, Entry | None]:
        """Input đã lưu và kết quả còn hạn của nó."""
        return await anyio.to_thread.run_sync(
            self._locked, lambda: (self._input(key), self._get(key))
        )

    async def edit(self, key: str, headers: RawHeaders, body: bytes, ttl: float | None) -> bool:
        """False nếu không còn chỗ."""
        return await anyio.to_thread.run_sync(
            self._locked, lambda: self._put(key, "", headers, body, ttl, edited=True)
        )

    async def remove(self, key: str) -> int:
        return await anyio.to_thread.run_sync(self._locked, lambda: self._delete("key = ?", key))

    async def stats(self) -> dict[str, int]:
        stats = await anyio.to_thread.run_sync(self._locked, self._stats)
        if self.files:
            count, size = await self.files.stats()
            stats["entries"] += count
            stats["bytes"] += size
        return stats

    async def _run(self, work: Callable[[], T]) -> T | None:
        try:
            return await anyio.to_thread.run_sync(self._locked, work)
        except sqlite3.Error as exc:
            logger.error("cache lỗi, bỏ qua cache cho request này: %s", exc)
            return None

    def _locked(self, work: Callable[[], T]) -> T:
        with self._lock:
            before = self._bytes, self._input_bytes
            try:
                with self._db:
                    return work()
            except BaseException:
                self._bytes, self._input_bytes = before  # Giao dịch đã được hoàn lại.
                raise

    def _total(self, table: str) -> int:
        return self._db.execute(f"SELECT coalesce(sum(size), 0) FROM {table}").fetchone()[0]

    def _stats(self) -> dict[str, int]:
        count, size, edited = self._db.execute(
            "SELECT count(*), coalesce(sum(size), 0), coalesce(sum(edited), 0)"
            " FROM entries WHERE expires_at > ?",
            (time.time(),),
        ).fetchone()
        return {"entries": count, "bytes": size, "edited": edited}

    def _get(self, key: str) -> Entry | None:
        now = time.time()
        row = self._db.execute(
            "SELECT headers, body, created_at, edited, expires_at FROM entries"
            " WHERE key = ? AND expires_at > ?",
            (key, now),
        ).fetchone()
        if row is None:
            return None
        headers = [(n.encode("latin-1"), v.encode("latin-1")) for n, v in json.loads(row[0])]
        expires_at = None if row[4] == _FOREVER else row[4]
        return Entry(headers, row[1], max(0, int(now - row[2])), bool(row[3]), expires_at)

    def _put(
        self,
        key: str,
        resource: str,
        headers: RawHeaders,
        body: bytes,
        ttl: float | None,
        edited: bool = False,
    ) -> bool:
        now = time.time()
        text = json.dumps([[n.decode("latin-1"), v.decode("latin-1")] for n, v in headers])
        size = len(body) + len(text)
        self._delete("expires_at <= ?", now)
        # Phản hồi của dịch vụ không được ghi đè output do người dùng nhập.
        same = self._db.execute("SELECT size, edited FROM entries WHERE key = ?", (key,)).fetchone()
        if same and same[1] and not edited:
            return False
        room = self._max_total_bytes - size + (same[0] if same else 0)
        while self._bytes > room:
            # Output do người dùng nhập không bị bỏ để lấy chỗ.
            if not self._delete(
                "key IN (SELECT key FROM entries WHERE edited = 0 AND key != ?"
                " ORDER BY expires_at LIMIT 20)",
                key,
            ):
                return False
        self._delete("key = ?", key)
        self._db.execute(
            "INSERT INTO entries (key, resource, created_at, expires_at, size, headers, body,"
            " edited) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (key, resource, now, _FOREVER if ttl is None else now + ttl, size, text, body, edited),
        )
        self._bytes += size
        return True

    def _input(self, key: str) -> Call | None:
        row = self._db.execute(
            "SELECT api, stream, model, body FROM llm_inputs WHERE key = ?", (key,)
        ).fetchone()
        return Call(*row) if row else None

    def _remember_input(self, key: str, call: Call) -> None:
        now, size = time.time(), len(call.body)
        if self._db.execute("UPDATE llm_inputs SET used_at = ? WHERE key = ?", (now, key)).rowcount:
            return
        if size > self._max_total_bytes:
            return
        self._forget_inputs("used_at <= ?", now - _INPUT_TTL)
        while self._input_bytes + size > self._max_total_bytes:
            self._forget_inputs("key IN (SELECT key FROM llm_inputs ORDER BY used_at LIMIT 20)")
        self._db.execute(
            "INSERT INTO llm_inputs VALUES (?, ?, ?, ?, ?, ?, ?)",
            (key, now, size, call.api, call.stream, call.model, call.body),
        )
        self._input_bytes += size

    def _forget_inputs(self, where: str, *values: object) -> None:
        sizes = self._db.execute(f"DELETE FROM llm_inputs WHERE {where} RETURNING size", values)
        self._input_bytes -= sum(size for (size,) in sizes.fetchall())

    def _delete(self, where: str, *values: object) -> int:
        sizes = self._db.execute(
            f"DELETE FROM entries WHERE {where} RETURNING size", values
        ).fetchall()
        self._bytes -= sum(size for (size,) in sizes)
        return len(sizes)
