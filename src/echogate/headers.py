"""Lọc header khi chuyển tiếp. Header giữ nguyên dạng cặp bytes để không mất header trùng tên."""

from urllib.parse import urljoin

RawHeaders = list[tuple[bytes, bytes]]

# Header chỉ có nghĩa trên một chặng kết nối (RFC 9110, mục 7.6.1).
_HOP_BY_HOP = frozenset(
    {
        b"connection",
        b"keep-alive",
        b"proxy-authenticate",
        b"proxy-authorization",
        b"proxy-connection",
        b"te",
        b"trailer",
        b"transfer-encoding",
        b"upgrade",
    }
)

# Lời dặn trình duyệt về tên miền của upstream, không đúng với địa chỉ của cổng. Để lọt HSTS qua
# HTTPS thì trình duyệt sẽ từ chối mở http://localhost, ở mọi port, trong cả năm.
ORIGIN_ONLY = frozenset({b"strict-transport-security", b"alt-svc"})


def _end_to_end(headers: RawHeaders) -> RawHeaders:
    drop = set(_HOP_BY_HOP)
    for name, value in headers:
        if name.lower() == b"connection":
            drop.update(token.strip().lower() for token in value.split(b","))
    return [(name, value) for name, value in headers if name.lower() not in drop]


def request_headers(headers: RawHeaders) -> RawHeaders:
    # httpx tự đặt Host theo upstream; uvicorn đã tự trả lời Expect: 100-continue.
    drop = {b"host", b"expect"}
    if any(name.lower() == b"transfer-encoding" for name, _ in headers):
        drop.add(b"content-length")
    return [(n, v) for n, v in _end_to_end(headers) if n.lower() not in drop]


def response_headers(
    headers: RawHeaders, *, status: int, request_url: str, upstream: str, route: str
) -> RawHeaders:
    result = []
    for name, value in _end_to_end(headers):
        lower = name.lower()
        if lower in ORIGIN_ONLY:
            continue
        if lower == b"content-length" and status in (204, 304):
            continue  # Không có thân; uvicorn sẽ báo lỗi nếu chờ đủ số byte này.
        if lower == b"location":
            location = rewrite_location(value.decode("latin-1"), request_url, upstream, route)
            value = location.encode("latin-1")
        result.append((lower, value))
    return result


def rewrite_location(location: str, request_url: str, upstream: str, route: str) -> str:
    """Giữ redirect trong cùng upstream đi tiếp qua cổng, còn lại trả URL tuyệt đối."""
    target = urljoin(request_url, location)
    rest = target.removeprefix(upstream)
    if rest != target and (not rest or rest[0] in "/?#"):
        return f"/{route}{rest}"
    return target
