"""Dựng lệnh curl gửi thẳng tới dịch vụ, giống request mà cổng đã chuyển tiếp."""

import json
import re
import shlex
from typing import Any

from .config import LITELLM_URL, Route
from .headers import request_headers
from .masking import MASK

PLACEHOLDER = "THAY_KHOA_VAO_DAY"

# curl tự tính độ dài; kiểu nén được thay bằng --compressed để đọc được kết quả.
_OWN_HEADERS = frozenset({b"content-length", b"accept-encoding"})
_CMD_LIMIT = 8000  # Command Prompt nhận tối đa 8191 ký tự.
_BASH_LIMIT = 100_000  # Linux nhận tối đa 128 KB cho một tham số.


class NoCurl(ValueError):
    pass


def cmd_quote(text: str) -> str:
    """Cho lệnh dán vào Command Prompt, không phải cho file .bat (nơi % phải viết đôi)."""
    # Chương trình Windows chỉ hiểu \\ là ký tự thoát khi nó đứng ngay trước dấu nháy.
    quoted = re.sub(r'(\\*)"', r'\1\1\\"', text)
    quoted = re.sub(r"(\\+)$", r"\1\1", quoted)
    if '"' not in text and "%" not in text:
        return f'"{quoted}"'
    # cmd không biết \" nên sẽ hiểu sai chỗ đóng mở nháy. Đặt ^ trước mọi ký tự đặc biệt để nó
    # không coi gì là nháy cả; ^% cũng ngăn %TÊN% bị thay bằng biến môi trường.
    return '^"' + re.sub(r'[&|<>^"%()!]', r"^\g<0>", quoted) + '^"'


def _is_json(text: str) -> bool:
    try:
        json.loads(text)
    except (ValueError, RecursionError):
        return False
    return True


def _one_ascii_line(text: str) -> str:
    r"""JSON tương đương trên một dòng: curl trên Windows có thể gửi sai chữ có dấu,
    còn cmd có thể thay %TÊN% bằng biến môi trường.

    Trong JSON hợp lệ, xuống dòng chỉ nằm ngoài chuỗi, còn chữ có dấu và % chỉ nằm trong chuỗi.
    """

    def escape(match: re.Match[str]) -> str:
        units = match[0].encode("utf-16-be", "surrogatepass")
        return "".join(f"\\u{units[i : i + 2].hex()}" for i in range(0, len(units), 2))

    return re.sub(r"[^\x00-\x7f]|%", escape, re.sub(r"[\r\n\t]+", " ", text))


def build_curl(log: dict[str, Any], route: Route | None, original: str | None) -> dict[str, object]:
    """`original` là body chưa che, chỉ có với LLM."""
    sent = log["sent_url"] is not None
    if not sent and (route is None or log["error"] == "invalid_path"):
        raise NoCurl("Request này không được chuyển tới dịch vụ nào nên không có lệnh curl.")
    if not sent and route.upstream == LITELLM_URL:
        raise NoCurl("LiteLLM gọi nhà cung cấp ngay trong cổng nên không có lệnh curl.")

    if sent:
        url = log["sent_url"]
    else:
        # Trả từ cache, hoặc log có từ trước khi cổng ghi lại request đã gửi: dựng theo cấu hình.
        url = route.upstream + log["path"].removeprefix(f"/{route.name}")
        if url.count("/") == 2:
            url += "/"
        if log["query"]:
            url += f"?{log['query']}"

    state = "full" if original is not None else log["request_body_state"]
    body = original if original is not None else log["request_body"]
    if state in ("truncated", "binary", "encoded"):
        body = None
    has_body = state != "empty"

    notes = []
    if log["cache"] == "hit":
        notes.append("Lần này cổng trả từ cache. Lệnh dưới đây sẽ gọi dịch vụ thật.")
    raw = [(n.encode("latin-1", "replace"), v.encode("latin-1", "replace"))
           for n, v in log["sent_headers" if sent else "request_headers"]]  # fmt: skip
    headers, secret, compressed = [], [], False
    for raw_name, raw_value in request_headers(raw):
        name, value = raw_name.decode("latin-1"), raw_value.decode("latin-1")
        if raw_name == b"accept-encoding" and (sent or not route.llm):
            compressed = value.strip().lower() not in ("", "identity")
        # Log giữ body đã giải nén.
        if raw_name in _OWN_HEADERS or (raw_name == b"content-encoding" and body is not None):
            continue
        if value == MASK:
            value = f"Bearer {PLACEHOLDER}" if name == "authorization" else PLACEHOLDER
            secret.append(name)
        headers.append(f"{name}: {value}" if value else f"{name};")
    if has_body and not any(name == b"content-type" for name, _ in raw):
        headers.append("content-type:")  # Không thì curl tự thêm kiểu form.
    if secret:
        notes.append(f"Thay {PLACEHOLDER} bằng giá trị thật ở header {', '.join(secret)}.")
        if "authorization" in secret:
            notes.append("Nếu ứng dụng không dùng Bearer thì sửa cả chữ đó.")
    if route is not None and route.azure_blob and "sig=" in url:
        notes.append(f"Chữ ký SAS (sig) đã bị che thành {MASK}, lấy lại từ connection string.")
    if MASK in url or any(MASK in header for header in headers):
        notes.append(f"Chỗ {MASK} trong địa chỉ hoặc header đã bị che, cần điền lại.")
    if original is None and body and MASK in body:
        notes.append(f"Chỗ {MASK} trong body có thể đã bị che, cần điền lại.")

    options = []
    if log["method"] == "HEAD":
        options.append(["--head"])
    elif log["method"] != ("POST" if has_body else "GET"):
        options.append(["-X", log["method"]])
    if re.search(r"[][{}]", url):
        options.append(["--globoff"])
    if compressed:
        options.append(["--compressed"])
    options += [["-H", header] for header in headers]

    is_json = body is not None and _is_json(body)
    file_name = f"echogate-{log['id']}.{'json' if is_json else 'txt' if body else 'bin'}"
    if has_body and body is None:
        notes.append(
            f"Log không giữ đủ body. Hãy tự lưu body gốc thành {file_name} trong thư mục Downloads."
        )

    def command(quote: Any, join: str, inline: str | None, folder: str, limit: int) -> dict:
        lines = [f"curl {quote(url)}"]
        lines += [" ".join([option, *map(quote, values)]) for option, *values in options]
        file = None
        if has_body:
            if inline is not None:
                full = join.join([*lines, f"--data-raw {quote(inline)}"])
                if len(full.encode()) <= limit:
                    return {"command": full, "file": None}
                file = {"name": file_name, "text": body}
            elif body is not None:
                file = {"name": file_name, "text": body}
            lines.append(f'--data-binary "@{folder}{file_name}"')
        return {"command": join.join(lines), "file": file}

    inline = body
    if is_json:
        inline = _one_ascii_line(body)
    elif body and re.search(r"[^\x20-\x7e]", body):
        inline = None  # cmd không giữ được xuống dòng và chữ có dấu.
    return {
        "notes": notes,
        "cmd": command(cmd_quote, " ^\n  ", inline, "%USERPROFILE%\\Downloads\\", _CMD_LIMIT),
        "bash": command(shlex.quote, " \\\n  ", body, "$HOME/Downloads/", _BASH_LIMIT),
    }
