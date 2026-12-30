"""Che password, token và khoá trước khi ghi log.

Che theo hai cách bổ sung nhau: theo tên trường (`password`, `access_token`, `x-api-key`...) và
theo hình dạng của giá trị (JWT, `sk-...`, `Bearer ...`), vì bí mật có thể nằm ở trường tên lạ.
Thà che nhầm còn hơn bỏ sót.
"""

import json
import re
from collections.abc import Iterable
from typing import Any
from urllib.parse import unquote_plus

MASK = "***"

# So khớp trên tên đã bỏ dấu ngăn cách và viết thường: X-Api-Key -> xapikey.
_CONTAINS = (
    "password", "passwd", "passphrase", "secret", "credential", "authorization", "cookie",
    "apikey", "privatekey", "accesskey", "accountkey", "encryptionkey",
    "authkey", "subscriptionkey", "signature",
)  # fmt: skip
# Chỉ so phần đuôi, để max_tokens, token_type hay prompt_tokens không bị che.
_ENDS = ("token", "pwd", "auth", "jwt", "otp")
# Các tên quá chung để che trong JSON nhưng trong query thường là khoá.
_QUERY_ONLY = frozenset({"key", "sig"})

_SECRET_VALUES = re.compile(
    r"""
    (?P<keep>\b(?:[Bb]earer\s+(?=[\w.~+/=-]{8})|Basic\s+(?=[A-Za-z0-9+/=]{12})))[\w.~+/=-]+
    | (?P<user>://[^\s/:@]*:)[^\s/@]+(?=@)
    | (?<=[?&;]sig=)[\w%+/=-]+  # Link SAS của Azure nằm trong header hoặc nội dung.
    | \beyJ[\w-]{8,}\.[\w.-]+
    | \b(?:sk|pk|rk)[-_][\w-]{12,}
    | \b(?:gh[pousr]_|github_pat_|glpat-|hf_|xox[a-z]-|npm_)[\w-]{10,}
    | \b(?:AKIA|ASIA)[A-Z0-9]{16}\b
    | \bAIza[\w-]{30,}
    | \d{8,10}:[\w-]{35}
    | -----BEGIN\ [A-Z ]*PRIVATE\ KEY-----.*?(?:-----END\ [A-Z ]*PRIVATE\ KEY-----|\Z)
    """,
    re.VERBOSE | re.DOTALL,
)
_JSON_KEY = re.compile(r'(?<!\\)(\\*+)"([\w .$-]{1,100})\1"\s*:\s*')
_QUOTE = re.compile(r'(?<!\\)(\\*+)"')
_JSON_SCALAR = re.compile(r"[^\s,}\]]*")
_KEY = re.compile(r"(?<![\w.-])([\w.-]++)[ \t]{0,8}[=:][ \t]{0,8}")
_PLAIN_VALUE = re.compile(r""""[^"]*"?|'[^']*'?|[^\s&"'<>]*""")
_LINE_REST = re.compile(r"[^\r\n]*")
_XML = re.compile(r"(<([\w:.-]+)[^<>]*+>)([^<]+)")
_MULTIPART = re.compile(
    r'(name="([^"\r\n]{1,100})"[^\r\n]*\r?\n(?:[^\r\n]+\r?\n){0,10}\r?\n)(.*?)(?=\r?\n--|\Z)',
    re.DOTALL,
)


def _compact(name: str) -> str:
    return re.sub(r"[\W_]", "", name).lower()


class Masker:
    def __init__(self, extra_names: Iterable[str] = ()) -> None:
        self._extra = frozenset(_compact(name) for name in extra_names)

    def is_sensitive(self, name: str) -> bool:
        name = _compact(name)
        return name in self._extra or name.endswith(_ENDS) or any(s in name for s in _CONTAINS)

    def headers(self, headers: Iterable[tuple[bytes, bytes]]) -> list[list[str]]:
        result = []
        for raw_name, raw_value in headers:
            name, value = raw_name.decode("latin-1").lower(), raw_value.decode("latin-1")
            result.append([name, MASK if self.is_sensitive(name) else self.text(value)])
        return result

    def query(self, query: str) -> str:
        """Dùng cho cả query string lẫn body dạng form."""
        parts = []
        for part in query.split("&"):
            name, equals, value = part.partition("=")
            plain_name = unquote_plus(name)
            if equals and (self.is_sensitive(plain_name) or _compact(plain_name) in _QUERY_ONLY):
                value = MASK
            elif (plain := unquote_plus(value)) != (masked := self.text(plain)):
                value = masked
            parts.append(name + equals + value)
        return "&".join(parts)

    def body(self, text: str, content_type: str) -> str:
        kind = content_type.partition(";")[0].strip().lower()
        if kind == "application/x-www-form-urlencoded":
            return self.query(text)
        if kind.startswith("multipart/"):
            text = _MULTIPART.sub(
                lambda m: m[1] + (MASK if self.is_sensitive(m[2]) else m[3]), text
            )
        return self.text(text)

    def text(self, text: str) -> str:
        if (masked := self._json(text)) is not None:
            return masked
        if "\n" in text:  # SSE và NDJSON: mỗi dòng là một JSON riêng.
            text = "\n".join(self._line(line) for line in text.split("\n"))
        text = self._broken_json(text)
        text = _XML.sub(lambda m: m[1] + (MASK if self.is_sensitive(m[2]) else m[3]), text)
        text = self._key_values(text)
        return _SECRET_VALUES.sub(lambda m: (m["keep"] or m["user"] or "") + MASK, text)

    def _line(self, line: str) -> str:
        prefix = "data:" if line.startswith("data:") else ""
        masked = self._json(line.removeprefix(prefix))
        return line if masked is None else f"{prefix} {masked}" if prefix else masked

    def _json(self, text: str) -> str | None:
        if not text.lstrip().startswith(("{", "[")):
            return None
        try:
            return json.dumps(self._value(json.loads(text)), ensure_ascii=False)
        except (ValueError, RecursionError):
            return None

    def _value(self, value: Any) -> Any:
        if isinstance(value, dict):
            name = value.get("name", value.get("key"))
            if "value" in value and isinstance(name, str) and self.is_sensitive(name):
                value = {**value, "value": MASK}  # {"name": "cookie", "value": "..."}
            return {
                key: MASK
                if self.is_sensitive(key) and item is not None and not isinstance(item, bool)
                else self._value(item)
                for key, item in value.items()
            }
        if isinstance(value, list):
            match value:
                case [str(name), str()] if self.is_sensitive(name):
                    return [name, MASK]  # Header dạng cặp: ["cookie", "..."]
            return [self._value(item) for item in value]
        return self.text(value) if isinstance(value, str) else value

    def _broken_json(self, text: str) -> str:
        """JSON bị cắt cụt hoặc nằm lẫn trong văn bản, nên không parse được."""
        result, position = [], 0
        while match := _JSON_KEY.search(text, position):
            result.append(text[position : match.end()])
            position = match.end()
            if not self.is_sensitive(match[2]):
                continue
            if text[position : position + 1] in ("{", "["):
                # Không biết giá trị kết thúc ở đâu, nên bỏ hẳn phần còn lại.
                return "".join(result) + MASK
            quote = match[1] + '"'
            if text.startswith(quote, position):
                position = _string_end(text, position + len(quote), len(match[1]))
                result.append(f"{quote}{MASK}{quote}")
            else:
                position = _JSON_SCALAR.match(text, position).end()
                result.append(MASK)
        return "".join(result) + text[position:]

    def _key_values(self, text: str) -> str:
        result, position = [], 0
        while match := _KEY.search(text, position):
            result.append(text[position : match.end()])
            position = match.end()
            name = _compact(match[1])
            if not self.is_sensitive(name):
                continue  # Giá trị có thể chứa cặp khác, ví dụ url=https://x?token=abc.
            # Giá trị của hai loại này có dấu cách: "Authorization: Basic abc".
            whole_line = "authorization" in name or "cookie" in name
            value = (_LINE_REST if whole_line else _PLAIN_VALUE).match(text, position)
            if value[0]:
                result.append(MASK)
                position = value.end()
        return "".join(result) + text[position:]


def _string_end(text: str, start: int, escapes: int) -> int:
    """Vị trí ngay sau dấu nháy đóng. `escapes` là số dấu \\ trước nháy mở, khác 0 khi JSON nằm
    trong một chuỗi JSON khác."""
    for quote in _QUOTE.finditer(text, start):
        if len(quote[1]) % (2 * (escapes + 1)) == escapes:
            return quote.end()
    return len(text)
