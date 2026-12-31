"""Azure Blob Storage: lời gọi nào là tải file, và nhận ra cùng một lượt tải ở lần sau."""

import hashlib
from urllib.parse import unquote_plus, unquote_to_bytes

from .cache import NOT_IN_KEY
from .config import Route
from .headers import RawHeaders
from .llm import key_headers

# Tham số của chữ ký SAS. Chuỗi SAS được cấp lại định kỳ, file thì vẫn là file cũ.
_SAS = frozenset(
    {
        "sv", "ss", "srt", "sr", "sp", "st", "se", "sip", "spr", "si", "sig", "sdd", "ses", "scid",
        "skoid", "sktid", "skt", "ske", "sks", "skv", "saoid", "suoid", "skdutid", "sduoid",
    }
)  # fmt: skip
# Đổi theo từng lần gọi hoặc theo bản SDK, không ảnh hưởng tới nội dung file.
_NOT_IN_KEY = NOT_IN_KEY | {
    b"accept", b"accept-encoding", b"date", b"x-ms-date", b"x-ms-version",
    b"x-ms-client-request-id", b"x-ms-return-client-request-id",
}  # fmt: skip

CLIENT_REQUEST_ID = b"x-ms-client-request-id"


def _parameters(query: bytes) -> list[tuple[str, bytes]]:
    parts = [part for part in query.split(b"&") if part]
    return [(unquote_plus(p.partition(b"=")[0].decode("latin-1")).lower(), p) for p in parts]


def blob_path(path: bytes) -> str:
    """SDK này gửi `a/b`, SDK khác gửi `a%2Fb`, đều là một file."""
    return "/" + unquote_to_bytes(path).decode("utf-8", "replace").lstrip("/")


def is_download(method: str, path: bytes, query: bytes) -> bool:
    # comp và restype là các lệnh khác: liệt kê, đọc tag, đọc quyền...
    names = {name for name, _ in _parameters(query)}
    return method == "GET" and blob_path(path) != "/" and not names & {"comp", "restype"}


def kept_headers(headers: RawHeaders) -> RawHeaders:
    return [(n.lower(), v) for n, v in key_headers(headers) if n.lower() not in _NOT_IN_KEY]


def kept_parameters(query: bytes) -> list[bytes]:
    return [part for name, part in _parameters(query) if name not in _SAS]


def download_key(route: Route, path: bytes, query: bytes, headers: RawHeaders) -> str:
    """Header Range nằm trong khoá, vì SDK chia file lớn thành nhiều đoạn, tải riêng từng đoạn."""
    kept, rest = sorted(kept_headers(headers)), sorted(kept_parameters(query))
    parts = (route.name, route.upstream, unquote_to_bytes(path), rest, kept)
    return hashlib.sha256(repr(parts).encode()).hexdigest()


def replayed(headers: RawHeaders, request: RawHeaders) -> RawHeaders:
    """SDK .NET báo lỗi nếu mã này trong phản hồi khác mã nó vừa gửi."""
    ids = [(CLIENT_REQUEST_ID, v) for n, v in request if n.lower() == CLIENT_REQUEST_ID]
    return [*((n, v) for n, v in headers if n.lower() != CLIENT_REQUEST_ID), *ids[:1]]
