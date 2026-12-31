"""Ghi mỗi lượt request/response thành một dòng trong SQLite.

Việc che và ghi chạy ở một luồng riêng, nên không làm chậm request đang chuyển tiếp.
"""

import codecs
import json
import logging
import os
import queue
import sqlite3
import threading
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from .compare import fingerprint
from .config import LogConfig
from .headers import RawHeaders
from .masking import Masker
from .replay import Original, Originals

logger = logging.getLogger("echogate")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS exchanges (
    id INTEGER PRIMARY KEY,
    started_at TEXT NOT NULL,           -- giờ UTC, ISO 8601
    route TEXT,                         -- NULL nếu không khớp route nào
    method TEXT NOT NULL,
    path TEXT NOT NULL,
    query TEXT NOT NULL,
    status INTEGER,                     -- NULL nếu client ngắt trước khi có phản hồi
    error TEXT,                         -- NULL nếu trọn vẹn
    cache TEXT NOT NULL,                -- hit, miss, bypass
    ttfb_ms REAL,                       -- tới lúc nhận được header của upstream
    duration_ms REAL NOT NULL,          -- tới lúc gửi xong phản hồi
    request_headers TEXT NOT NULL,      -- JSON: [[tên, giá trị], ...]
    request_body TEXT,
    request_body_state TEXT NOT NULL,   -- empty, full, truncated, binary, encoded
    request_bytes INTEGER NOT NULL,
    response_headers TEXT NOT NULL,
    response_body TEXT,
    response_body_state TEXT NOT NULL,
    response_bytes INTEGER NOT NULL,
    llm_key TEXT,                       -- khoá cache của lần gọi LLM, NULL nếu không sửa được
    sent_url TEXT,                      -- địa chỉ cổng đã gọi, NULL nếu không gửi đi
    sent_headers TEXT,                  -- header cổng đã gửi; body thì giống hệt request_body
    replay_of INTEGER                   -- id dòng log được thực hiện lại, NULL nếu do ứng dụng gọi
);
-- Vì sao dùng hay không dùng được cache. Bảng riêng, vì đọc cột nằm sau body thì rất chậm.
CREATE TABLE IF NOT EXISTS cache_notes (
    id INTEGER PRIMARY KEY,             -- trùng id của exchanges
    why TEXT,                           -- lý do không tìm trong cache, NULL nếu có tìm
    saved TEXT,                         -- saved, hoặc lý do không lưu phản hồi
    ttl REAL,                           -- số giây được giữ
    salt TEXT NOT NULL,                 -- chỉ so được các dấu vân tay có cùng giá trị này
    parts TEXT NOT NULL                 -- JSON: {thành phần của khoá cache: dấu vân tay}
);
CREATE INDEX IF NOT EXISTS exchanges_started_at ON exchanges (started_at);
"""

# Quá mức này nghĩa là ổ đĩa không theo kịp: bỏ bớt dòng log thay vì ngốn hết RAM.
_MAX_PENDING_BYTES = 64 * 1024 * 1024
_ROW_OVERHEAD = 2048


class Captured:
    """Bản sao phần đầu của body, trong lúc body vẫn được stream qua cổng."""

    def __init__(self, limit: int, headers: RawHeaders | None = None) -> None:
        self.headers: RawHeaders = headers or []
        self.data = bytearray()
        self.size = 0
        self._limit = limit

    def add(self, chunk: bytes) -> None:
        self.size += len(chunk)
        if (room := self._limit - len(self.data)) > 0:
            self.data += chunk[:room]

    def header(self, name: bytes) -> str:
        return next((v.decode("latin-1") for n, v in self.headers if n.lower() == name), "")


@dataclass
class Exchange:
    started_at: float
    route: str | None
    method: str
    path: str
    query: str
    request: Captured
    response: Captured
    status: int | None = None
    error: str | None = None
    cache: str = "bypass"
    ttfb_ms: float | None = None
    duration_ms: float = field(default=0.0)
    llm_key: str | None = None
    sent: tuple[str, RawHeaders] | None = None  # Địa chỉ và header đã gửi tới dịch vụ.
    parts: dict[str, bytes] | None = None  # Thành phần của khoá cache, chưa che.
    why: str | None = None  # Vì sao không tìm trong cache.
    kept: str | None = None  # "saved", hoặc vì sao phản hồi không được lưu.
    ttl: float | None = None
    original: Original | None = None  # Chưa che, chỉ được giữ trong bộ nhớ.
    replay_of: int | None = None
    saved: Callable[[int | None], None] | None = None  # Nhận id dòng log, None nếu không ghi được.


def _decompress(data: bytes, limit: int) -> tuple[bytes, bool]:
    """Trả về (dữ liệu, còn thiếu). Giới hạn đầu ra để không dính bom nén."""
    try:
        decoder = zlib.decompressobj(47)  # Tự nhận gzip hoặc zlib.
        result = decoder.decompress(data, limit)
    except zlib.error:
        decoder = zlib.decompressobj(-15)  # Một số server gửi deflate không có header.
        result = decoder.decompress(data, limit)
    return result, not decoder.eof or bool(decoder.unused_data)


def render_body(body: Captured, limit: int, masker: Masker) -> tuple[str | None, str]:
    """Trả về (nội dung đã che, trạng thái). Không đọc được thì không lưu, vì không che được."""
    if not body.size:
        return None, "empty"
    data, truncated = bytes(body.data), body.size > len(body.data)
    if not data:
        return None, "truncated"
    encoding = body.header(b"content-encoding").strip().lower()
    if encoding in ("gzip", "x-gzip", "deflate"):
        try:
            data, incomplete = _decompress(data, limit)
        except zlib.error:
            return None, "encoded"
        truncated = truncated or incomplete
    elif encoding not in ("", "identity"):
        return None, "encoded"

    content_type = body.header(b"content-type")
    _, found, charset = content_type.lower().partition("charset=")
    charset = charset.partition(";")[0].strip(" \"'") if found else "utf-8"
    try:
        if codecs.lookup(charset).name == "utf-8":
            charset = "utf-8-sig"
        # Bản cắt cụt có thể dừng giữa một ký tự nhiều byte; bộ giải mã tăng dần bỏ qua phần đó.
        text = codecs.getincrementaldecoder(charset)().decode(data, final=not truncated)
    except (LookupError, ValueError, TypeError):
        return None, "binary"
    if "\0" in text:
        return None, "binary"
    masked = masker.body(text, content_type)
    # JSON có thể chứa surrogate lẻ, SQLite không nhận.
    masked = masked.encode("utf-8", "replace").decode("utf-8")
    return masked, "truncated" if truncated else "full"


class Recorder:
    def __init__(self, config: LogConfig) -> None:
        self.max_body_bytes = config.max_body_bytes
        self.originals = Originals()
        self.salt = b""
        self._path = config.path
        self._masker = Masker(config.mask)
        self._queue: queue.SimpleQueue[Exchange | None] = queue.SimpleQueue()
        self._lock = threading.Lock()
        self._pending = 0
        self._dropped = 0

    def open(self) -> None:
        # Log chứa nội dung trao đổi, nên chỉ chủ file được đọc.
        os.close(os.open(self._path, os.O_CREAT | os.O_RDWR, 0o600))
        self._db = sqlite3.connect(self._path, check_same_thread=False)
        self._db.execute("PRAGMA journal_mode = WAL")  # Đọc log được trong lúc đang ghi.
        self._db.execute("PRAGMA synchronous = NORMAL")
        self._db.executescript(_SCHEMA)
        # File tạo từ bản cũ hơn.
        columns = {row[1] for row in self._db.execute("PRAGMA table_info(exchanges)")}
        added = {"llm_key": "TEXT", "sent_url": "TEXT", "sent_headers": "TEXT"}
        for name, kind in {**added, "replay_of": "INTEGER"}.items():
            if name not in columns:
                self._db.execute(f"ALTER TABLE exchanges ADD COLUMN {name} {kind}")
        self._thread = threading.Thread(target=self._run, name="echogate-log", daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._queue.put(None)
        self._thread.join()
        self._db.close()

    def record(self, exchange: Exchange) -> None:
        with self._lock:
            # Ghi không kịp thì bỏ bản để thực hiện lại trước, rồi mới tới dòng log.
            if self._pending + self._cost(exchange) > _MAX_PENDING_BYTES // 2:
                exchange.original = None
            size = self._cost(exchange)
            kept = self._pending + size <= _MAX_PENDING_BYTES
            if kept:
                self._pending += size
            else:
                self._dropped += 1
        if kept:
            self._queue.put(exchange)
        elif exchange.saved:
            exchange.saved(None)

    @staticmethod
    def _cost(exchange: Exchange) -> int:
        original = exchange.original.size if exchange.original else 0
        return original + len(exchange.request.data) + len(exchange.response.data) + _ROW_OVERHEAD

    def _run(self) -> None:
        stopping = False
        while not stopping:
            batch = [self._queue.get()]
            while len(batch) < 100:
                try:
                    batch.append(self._queue.get_nowait())
                except queue.Empty:
                    break
            stopping = batch[-1] is None  # close() chỉ chạy khi không còn request nào.
            exchanges = [exchange for exchange in batch if exchange is not None]
            try:
                self._write(exchanges)
            except sqlite3.Error as exc:
                logger.error("không ghi được %d dòng log: %s", len(exchanges), exc)
                self._announce(exchanges, {})
            with self._lock:
                self._pending -= sum(map(self._cost, exchanges))
                dropped, self._dropped = self._dropped, 0
            if dropped:
                logger.warning("đã bỏ %d dòng log vì ghi không kịp", dropped)

    def _write(self, exchanges: list[Exchange]) -> None:
        rows = []
        for index, exchange in enumerate(exchanges):
            try:
                rows.append((index, self._row(exchange)))
            except Exception as exc:
                # Không in nội dung lỗi: có thể kèm dữ liệu chưa che.
                logger.error("bỏ một dòng log vì không xử lý được (%s)", type(exc).__name__)
        ids: dict[int, int] = {}
        if rows:
            names = ", ".join(rows[0][1])
            values = ", ".join(f":{name}" for name in rows[0][1])
            sql = f"INSERT INTO exchanges ({names}) VALUES ({values})"
            with self._db:
                for index, row in rows:
                    ids[index] = self._db.execute(sql, row).lastrowid
                    self._write_notes(ids[index], exchanges[index])
        self._announce(exchanges, ids)

    def _write_notes(self, id: int, exchange: Exchange) -> None:
        # Xoá bớt log thì SQLite có thể dùng lại id cũ.
        self._db.execute("DELETE FROM cache_notes WHERE id = ?", (id,))
        if exchange.parts is None:
            return
        body, seen = exchange.original and exchange.original.body, exchange.request
        if body is None and seen.size:
            # Quá lớn để giữ lại: so phần đầu và độ dài.
            body = b"%d:" % seen.size + bytes(seen.data)
        parts = {
            name: fingerprint(self.salt, name, value)
            for name, value in {**exchange.parts, "body": body or b""}.items()
        }
        self._db.execute(
            "INSERT INTO cache_notes VALUES (?, ?, ?, ?, ?, ?)",
            (
                id, exchange.why, exchange.kept, exchange.ttl,
                fingerprint(self.salt, "salt", b""), json.dumps(parts),
            ),
        )  # fmt: skip

    def _announce(self, exchanges: list[Exchange], ids: dict[int, int]) -> None:
        for index, exchange in enumerate(exchanges):
            if (id := ids.get(index)) is not None:
                self.originals.put(id, exchange.original)
            if exchange.saved:
                exchange.saved(id)

    def _row(self, exchange: Exchange) -> dict[str, object]:
        started = datetime.fromtimestamp(exchange.started_at, UTC)
        row: dict[str, object] = {
            "started_at": started.isoformat(timespec="milliseconds"),
            "route": exchange.route,
            "method": exchange.method,
            "path": self._masker.text(exchange.path),
            "query": self._masker.query(exchange.query),
            "status": exchange.status,
            "error": exchange.error,
            "cache": exchange.cache,
            "ttfb_ms": exchange.ttfb_ms,
            "duration_ms": exchange.duration_ms,
            "llm_key": exchange.llm_key,
            "sent_url": None,
            "sent_headers": None,
            "replay_of": exchange.replay_of,
        }
        if exchange.sent:
            url, headers = exchange.sent
            address, mark, query = url.partition("?")
            row["sent_url"] = self._masker.text(address) + mark + self._masker.query(query)
            row["sent_headers"] = json.dumps(self._masker.headers(headers), ensure_ascii=False)
        for side, body in (("request", exchange.request), ("response", exchange.response)):
            text, state = render_body(body, self.max_body_bytes, self._masker)
            headers = self._masker.headers(body.headers)
            row[f"{side}_headers"] = json.dumps(headers, ensure_ascii=False)
            row[f"{side}_body"] = text
            row[f"{side}_body_state"] = state
            row[f"{side}_bytes"] = body.size
        return row
