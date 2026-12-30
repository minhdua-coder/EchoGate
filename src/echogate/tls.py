"""Kiểm tra chứng chỉ của dịch vụ và giải thích vì sao không kết nối được tới dịch vụ."""

import logging
import os
import socket
import ssl
import sys
from collections.abc import Iterator

import certifi
import httpx

logger = logging.getLogger("echogate")

# Mã của OpenSSL (X509_V_ERR_*) và của Windows (CERT_E_*).
_EXPIRED = frozenset({9, 10, 0x800B0101})
_WRONG_NAME = frozenset({62, 64, 0x800B010F})

_NOT_SENT = "Request chưa được gửi đi."


def upstream_context() -> ssl.SSLContext:
    """Trên Windows, để chính Windows kiểm tra chứng chỉ như trình duyệt.

    httpx chỉ tin danh sách certifi, nên không biết CA mà công ty cài vào Windows. Windows còn tự
    tải chứng chỉ trung gian khi dịch vụ gửi thiếu, việc mà OpenSSL không làm.
    """
    if sys.platform != "win32":
        return httpx.create_ssl_context()
    try:
        import truststore
    except ModuleNotFoundError:
        logger.warning(
            "chưa cài truststore nên cổng không tự tải được chứng chỉ trung gian còn thiếu,"
            " hãy chạy lại setup.bat"
        )
        context = httpx.create_ssl_context()
        context.load_default_certs()  # CA trong kho chứng chỉ của Windows.
        # Python 3.13 trở lên đòi các trường mà CA nội bộ hay thiếu, còn Windows thì không.
        context.verify_flags &= ~ssl.VERIFY_X509_STRICT
        return context
    context = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    # Chỉ được hỏi tới khi Windows không tin, để dịch vụ đang chạy được không bị hỏng.
    context.load_verify_locations(os.environ.get("SSL_CERT_FILE") or certifi.where())
    return context


def _causes(exc: BaseException | None) -> Iterator[BaseException]:
    while exc is not None:
        yield exc
        if isinstance(exc, BaseExceptionGroup):
            for inner in exc.exceptions:
                yield from _causes(inner)
        exc = exc.__cause__ or exc.__context__


def explain(exc: httpx.TransportError) -> tuple[int, str, str]:
    """Trả về (status, mã lỗi, lời giải thích) cho ứng dụng gọi cổng.

    Mã upstream_unreachable, upstream_certificate và upstream_connect_timeout chắc chắn là chưa gửi
    gì của request. Trang log dựa vào đó để báo cho người xem.
    """
    if isinstance(exc, (httpx.ConnectTimeout, httpx.PoolTimeout)):
        return 504, "upstream_connect_timeout", f"Quá hạn khi kết nối tới upstream. {_NOT_SENT}"
    if isinstance(exc, httpx.TimeoutException):
        return 504, "upstream_timeout", "Upstream không phản hồi kịp, có thể đã nhận request."
    if not isinstance(exc, (httpx.ConnectError, httpx.ProxyError, httpx.UnsupportedProtocol)):
        return (
            502,
            "upstream_disconnected",
            "Kết nối tới upstream đứt trước khi có phản hồi, upstream có thể đã nhận request.",
        )
    code, reason = "upstream_unreachable", "Không kết nối được tới upstream."
    if isinstance(exc, httpx.ProxyError):
        reason = "Proxy của máy không cho kết nối tới upstream."
    for cause in _causes(exc):
        if isinstance(cause, ssl.SSLCertVerificationError):
            code, reason = "upstream_certificate", _explain_certificate(cause)
        elif isinstance(cause, ssl.SSLError):
            reason = "Không bắt tay HTTPS được với upstream."
        elif isinstance(cause, socket.gaierror):
            reason = "Không tìm thấy tên miền của upstream (DNS)."
        elif isinstance(cause, ConnectionRefusedError):
            reason = "Upstream từ chối kết nối, hãy kiểm tra địa chỉ và port."
        else:
            continue
        break
    return 502, code, f"{reason} {_NOT_SENT}"


def _explain_certificate(exc: ssl.SSLCertVerificationError) -> str:
    code = getattr(exc, "verify_code", 0) & 0xFFFFFFFF
    if code in _EXPIRED:
        return "Chứng chỉ HTTPS của upstream đã hết hạn hoặc chưa tới ngày dùng."
    if code in _WRONG_NAME:
        return "Chứng chỉ HTTPS của upstream không dành cho tên miền này."
    if sys.platform == "win32":
        return (
            "Windows không tin chứng chỉ HTTPS của upstream. Hãy cài chứng chỉ CA của công ty"
            " vào Windows (Trusted Root Certification Authorities) rồi khởi động lại cổng."
        )
    return (
        "Không tin chứng chỉ HTTPS của upstream. Hãy đặt biến môi trường SSL_CERT_FILE"
        " là file PEM chứa chứng chỉ CA rồi khởi động lại cổng."
    )
