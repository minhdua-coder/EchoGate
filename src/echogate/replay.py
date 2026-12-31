"""Thực hiện lại một request đã có trong log, bằng cách cho nó đi qua cổng thêm lần nữa.

Log đã che khoá nên không đủ để gửi lại. Vì vậy request gốc của các lượt gần đây được giữ trong bộ
nhớ, không bao giờ ghi xuống ổ đĩa, và mất khi cổng tắt. Dòng log cũ hơn chỉ gửi lại được khi không
có gì bị che hay bị cắt.
"""

import asyncio
import threading
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from starlette.types import ASGIApp, Message

from .headers import RawHeaders
from .masking import MASK

MAX_BODY = 8 * 1024 * 1024
_MAX_TOTAL = 64 * 1024 * 1024
_OVERHEAD = 2048
_MAX_SECONDS = 600  # Có stream không bao giờ kết thúc.
SCOPE_KEY = "echogate.replay"


class CannotReplay(ValueError):
    pass


@dataclass(frozen=True, repr=False)  # repr=False: có khoá chưa che.
class Original:
    method: str
    raw_path: bytes  # Gồm cả tên route.
    query: bytes
    headers: RawHeaders
    body: bytes

    @property
    def size(self) -> int:
        headers = sum(len(name) + len(value) for name, value in self.headers)
        return len(self.body) + len(self.raw_path) + len(self.query) + headers + _OVERHEAD


class Upload:
    """Body ứng dụng đang gửi tới. `body` là None khi chưa nhận hết hoặc quá lớn."""

    def __init__(self, expected: bool) -> None:
        self._data: bytearray | None = bytearray()
        self.complete = not expected

    @property
    def wanted(self) -> bool:
        return not self.complete and self._data is not None

    @property
    def body(self) -> bytes | None:
        return bytes(self._data) if self.complete and self._data is not None else None

    def add(self, message: Message) -> None:
        if message["type"] != "http.request":
            return
        if self._data is not None:
            self._data += message.get("body", b"")
            if len(self._data) > MAX_BODY:
                self._data = None
        if not message.get("more_body", False):
            self.complete = True


class Originals:
    """Request gốc theo id của dòng log, bỏ cái cũ nhất khi đầy. Dùng được từ nhiều luồng."""

    def __init__(self, max_total: int = _MAX_TOTAL) -> None:
        self._max_total = max_total
        self._items: OrderedDict[int, Original] = OrderedDict()
        self._size = 0
        self._lock = threading.Lock()

    def put(self, id: int, original: Original | None) -> None:
        with self._lock:
            # Xoá bớt log thì SQLite có thể dùng lại id cũ.
            if old := self._items.pop(id, None):
                self._size -= old.size
            if original is None:
                return
            self._items[id] = original
            self._size += original.size
            while self._size > self._max_total:
                self._size -= self._items.popitem(last=False)[1].size

    def get(self, id: int) -> Original | None:
        with self._lock:
            return self._items.get(id)


@dataclass(frozen=True)
class Replay:
    """Đi kèm request trong scope, chỗ mà bên ngoài không đặt giá trị vào được."""

    of: int
    saved: Callable[[int | None], None]  # Gọi từ luồng ghi log, None nếu không ghi được.


def from_log(log: dict[str, Any], llm_body: bytes | None) -> Original:
    """Dựng lại từ dòng log. `llm_body` là body chưa che, chỉ có với LLM."""
    raw = log["request_headers"]
    if any(MASK in text for text in (log["path"], log["query"], *(value for _, value in raw))):
        raise CannotReplay(
            "Khoá của request này đã bị che trong log và không còn trong bộ nhớ của cổng"
            " (cổng đã khởi động lại hoặc log đã cũ). Hãy gọi lại một lần từ ứng dụng."
        )
    headers = {name: value for name, value in raw}
    state, text = log["request_body_state"], log["request_body"] or ""
    # Body chưa tới đủ vẫn được ghi là "full" hoặc "empty".
    missing = (
        log["error"] is not None
        if "transfer-encoding" in headers
        else headers.get("content-length", "0") != str(log["request_bytes"])
    )
    _, found, charset = headers.get("content-type", "").lower().partition("charset=")
    readable = not found or charset.partition(";")[0].strip(" \"'") in ("utf-8", "utf8")
    if llm_body is None:
        if missing or state not in ("empty", "full") or MASK in text or not readable:
            raise CannotReplay("Log không giữ đủ body gốc nên không gửi lại được.")
        body = text.encode()
    else:
        body = llm_body
    # Log giữ body đã giải nén, nên độ dài cũng khác.
    drop = ("content-length", "transfer-encoding", "content-encoding")
    kept = [(n.encode("latin-1"), v.encode("latin-1")) for n, v in raw if n not in drop]
    if body or "content-length" in headers:
        kept.append((b"content-length", b"%d" % len(body)))
    path, query = log["path"].encode("latin-1"), log["query"].encode("latin-1")
    return Original(log["method"], path, query, kept, body)


async def run(app: ASGIApp, original: Original, of: int) -> int | None:
    """Gửi lại và chờ xong. Trả về id dòng log mới, None nếu không ghi được log."""
    loop = asyncio.get_running_loop()
    done: asyncio.Future[int | None] = loop.create_future()

    def saved(id: int | None) -> None:
        loop.call_soon_threadsafe(lambda: done.done() or done.set_result(id))

    sent = False

    async def receive() -> Message:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": original.body, "more_body": False}
        await asyncio.sleep(_MAX_SECONDS)
        return {"type": "http.disconnect"}

    async def send(_: Message) -> None:
        pass  # Kết quả đã nằm trong log.

    scope = {
        "type": "http",
        # 2.3: báo ngắt kết nối qua receive, để stream vô tận dừng được.
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "scheme": "http",
        "method": original.method,
        "path": original.raw_path.decode("latin-1"),
        "raw_path": original.raw_path,
        "query_string": original.query,
        "root_path": "",
        "headers": list(original.headers),
        "client": None,
        "server": None,
        SCOPE_KEY: Replay(of, saved),
    }
    await app(scope, receive, send)
    try:
        return await asyncio.wait_for(done, 10)
    except TimeoutError:
        return None
