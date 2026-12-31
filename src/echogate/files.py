"""Lưu file đã tải từ Azure Blob xuống ổ đĩa. File có thể rất lớn nên không đi qua bộ nhớ."""

import json
import logging
import os
import re
import sqlite3
import threading
import time
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, TypeVar

import anyio
import anyio.to_thread

from .headers import RawHeaders

logger = logging.getLogger("echogate")

T = TypeVar("T")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    key TEXT PRIMARY KEY,
    name TEXT NOT NULL,         -- tên file trong thư mục này
    route TEXT NOT NULL,
    path TEXT NOT NULL,         -- /container/đường dẫn, để xoá khi có lệnh ghi
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    used_at REAL NOT NULL,
    size INTEGER NOT NULL,
    status INTEGER NOT NULL,
    headers TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS files_used_at ON files (used_at);
CREATE INDEX IF NOT EXISTS files_path ON files (route, path);
"""
_CHUNK = 1024 * 1024
# Chỉ dọn những file do cổng tạo, phòng khi files_path trỏ nhầm vào thư mục có sẵn dữ liệu.
_OWN_NAME = re.compile(r"[0-9a-f]{32}\.blob")


@dataclass(frozen=True)
class StoredFile:
    file: BinaryIO
    status: int
    headers: RawHeaders
    age: int

    async def chunks(self) -> AsyncIterator[bytes]:
        while chunk := await anyio.to_thread.run_sync(self.file.read, _CHUNK):
            yield chunk


class Download:
    """Bản sao của một lượt tải đang diễn ra. Tạo trước khi gọi Azure, luôn kết thúc bằng close."""

    def __init__(self, store: "FileStore", key: str, route: str, path: str) -> None:
        self.key, self.route, self.path = key, route, path
        self.saved = False
        self.stale = False  # Có lệnh ghi xen vào, nên thứ đang tải có thể là bản cũ.
        self.size = 0
        self._store = store
        self._file: BinaryIO | None = None
        self._buffer = bytearray()

    async def begin(self, status: int, headers: RawHeaders, length: int, ttl: float) -> None:
        self.status, self.headers, self.length, self.ttl = status, headers, length, ttl
        self.name = f"{uuid.uuid4().hex}.blob"
        await self._try(self._open)

    async def add(self, chunk: bytes) -> None:
        if self._file is None:
            return
        self.size += len(chunk)
        self._buffer += chunk
        if len(self._buffer) >= _CHUNK:
            await self._try(self._flush)
        if self.size == self.length:
            await self._try(self._commit)

    async def close(self) -> None:
        self._store.downloads.discard(self)
        if self._file is not None:
            await self._try(self._discard)

    async def _try(self, work: Callable[[], None]) -> None:
        try:
            await anyio.to_thread.run_sync(work)
        except (OSError, sqlite3.Error) as exc:
            logger.error("không lưu được file, vẫn chuyển tiếp bình thường: %s", exc)
            await anyio.to_thread.run_sync(self._discard)

    def _open(self) -> None:
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
        self._file = os.fdopen(os.open(self._store.folder / self.name, flags, 0o600), "wb")

    def _flush(self) -> None:
        self._file.write(self._buffer)
        self._buffer.clear()

    def _commit(self) -> None:
        self._flush()
        self._file.flush()
        os.fsync(self._file.fileno())  # Mất điện thì không để lại file đủ dài mà sai nội dung.
        self._file.close()
        self._store.commit(self)
        self._file = None

    def _discard(self) -> None:
        file, self._file = self._file, None
        self._buffer.clear()
        if file is None:
            return
        try:
            file.close()
        except OSError:
            pass  # Ổ đĩa đầy: phần còn trong bộ đệm không ghi được nữa.
        self._store.remove(self.name)


class FileStore:
    def __init__(self, folder: str, max_total_bytes: int) -> None:
        self.folder = Path(folder)
        self.max_total_bytes = max_total_bytes
        self.downloads: set[Download] = set()  # Chỉ đụng tới ở luồng của event loop.
        self._undeleted: set[str] = set()
        self._lock = threading.Lock()

    def open(self) -> None:
        # File được lưu nguyên văn, nên chỉ chủ thư mục được đọc.
        self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        index = self.folder / "index.db"
        os.close(os.open(index, os.O_CREAT | os.O_RDWR, 0o600))
        self._db = sqlite3.connect(index, check_same_thread=False)
        self._db.execute("PRAGMA journal_mode = WAL")
        self._db.executescript(_SCHEMA)
        with self._db:
            self._delete("expires_at <= ?", time.time())
        # Bản tải dở của lần chạy trước.
        known = {name for (name,) in self._db.execute("SELECT name FROM files")}
        for file in self.folder.iterdir():
            if _OWN_NAME.fullmatch(file.name) and file.name not in known:
                self.remove(file.name)

    def close(self) -> None:
        self._db.close()

    def download(self, key: str, route: str, path: str) -> Download:
        download = Download(self, key, route, path)
        self.downloads.add(download)
        return download

    async def get(self, key: str) -> StoredFile | None:
        """Nơi gọi phải đóng `file`."""
        try:
            return await anyio.to_thread.run_sync(self._locked, lambda: self._get(key))
        except (OSError, sqlite3.Error) as exc:
            logger.error("không đọc được file đã lưu, sẽ gọi Azure: %s", exc)
            return None

    async def forget(self, route: str, path: str) -> None:
        """Xoá file này và mọi thứ nằm dưới nó, vì path có thể là cả container."""
        folder = path.rstrip("/") + "/"
        for download in self.downloads:
            if download.route == route and (download.path + "/").startswith(folder):
                download.stale = True
        try:
            await anyio.to_thread.run_sync(
                self._locked,
                lambda: self._delete(
                    "route = ? AND substr(path || '/', 1, ?) = ?", route, len(folder), folder
                ),
            )
        except sqlite3.Error as exc:
            logger.error("không xoá được bản đã lưu của %s: %s", route, exc)

    async def clear(self) -> int:
        for download in self.downloads:
            download.stale = True
        return await anyio.to_thread.run_sync(self._locked, lambda: self._delete("1"))

    async def stats(self) -> tuple[int, int]:
        """(số file, số byte)"""
        return await anyio.to_thread.run_sync(self._locked, self._stats)

    # Các hàm dưới đây chạy ở luồng phụ.

    def commit(self, download: Download) -> None:
        def work() -> bool:
            if download.stale:
                return False
            now = time.time()
            self._delete("key = ? OR expires_at <= ?", download.key, now)
            while self._stats()[1] + download.size > self.max_total_bytes:
                # Đầy thì bỏ file lâu không dùng nhất.
                if not self._delete("key IN (SELECT key FROM files ORDER BY used_at LIMIT 1)"):
                    return False
            headers = [[n.decode("latin-1"), v.decode("latin-1")] for n, v in download.headers]
            self._db.execute(
                "INSERT INTO files VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    download.key, download.name, download.route, download.path, now,
                    now + download.ttl, now, download.size, download.status, json.dumps(headers),
                ),
            )  # fmt: skip
            return True

        download.saved = self._locked(work)
        if not download.saved:
            self.remove(download.name)

    def remove(self, name: str) -> None:
        # Windows không cho xoá file đang có người đọc; để lần sau thử lại.
        self._undeleted.add(name)
        for each in list(self._undeleted):
            try:
                (self.folder / each).unlink(missing_ok=True)
            except OSError:
                continue
            self._undeleted.discard(each)

    def _locked(self, work: Callable[[], T]) -> T:
        with self._lock, self._db:
            return work()

    def _stats(self) -> tuple[int, int]:
        return self._db.execute("SELECT count(*), coalesce(sum(size), 0) FROM files").fetchone()

    def _get(self, key: str) -> StoredFile | None:
        now = time.time()
        row = self._db.execute(
            "SELECT name, size, status, headers, created_at FROM files"
            " WHERE key = ? AND expires_at > ?",
            (key, now),
        ).fetchone()
        if row is None:
            return None
        name, size, status, headers, created_at = row
        try:
            file = open(self.folder / name, "rb")  # noqa: SIM115
        except FileNotFoundError:
            self._delete("key = ?", key)
            return None
        if os.fstat(file.fileno()).st_size != size:
            file.close()
            self._delete("key = ?", key)
            return None
        self._db.execute("UPDATE files SET used_at = ? WHERE key = ?", (now, key))
        pairs = [(n.encode("latin-1"), v.encode("latin-1")) for n, v in json.loads(headers)]
        return StoredFile(file, status, pairs, max(0, int(now - created_at)))

    def _delete(self, where: str, *values: object) -> int:
        rows = self._db.execute(f"DELETE FROM files WHERE {where} RETURNING name", values)
        names = [name for (name,) in rows.fetchall()]
        for name in names:
            self.remove(name)
        return len(names)
