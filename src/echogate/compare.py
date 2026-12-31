"""Gom các lần gọi cùng một API, nói vì sao từng lần không lấy được từ cache, và so sánh hai lần.

Log đã che khoá, nên hai token khác nhau trông giống nhau. Vì vậy mỗi thành phần của khoá cache còn
được ghi thêm một dấu vân tay (HMAC). Khoá của HMAC nằm trong file cache, không nằm trong file log.
"""

import hmac
import json
import re
from collections import Counter, OrderedDict
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any
from urllib.parse import unquote, unquote_plus

from . import azure_blob
from .cache import kept_headers
from .config import Route
from .headers import RawHeaders, request_headers
from .masking import MASK

Row = dict[str, Any]
Parts = dict[str, bytes]

_ID = re.compile(r"\d+|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}|(?=[a-f]*\d)[0-9a-f]{16,}", re.I)
_NEAREST = 20  # Chỉ tìm lần gọi giống nhất trong ngần này kiểu gọi gần đây.
_MAX_CHANGES = 100
_BEFORE, _EXCERPT = 40, 240


def key_parts(route: Route, path: bytes, query: bytes, headers: RawHeaders) -> Parts:
    """Các thành phần của khoá cache, trừ body. Hai lần gọi chỉ dùng chung cache khi giống hết."""
    parameters = query.split(b"&") if query else []
    if route.azure_blob:
        kept, parameters = azure_blob.kept_headers(headers), azure_blob.kept_parameters(query)
        parts = {"path": azure_blob.blob_path(path).encode()}
    else:
        kept = kept_headers(route, headers)
        parts = {"path": path, "query": query}  # Thứ tự tham số cũng nằm trong khoá.
    parts["upstream"] = route.upstream.encode()
    values: dict[str, list[bytes]] = {}
    for name, value in kept:
        values.setdefault("header:" + name.decode("latin-1").lower(), []).append(value)
    for parameter in parameters:
        name, _, value = parameter.partition(b"=")
        values.setdefault("query:" + unquote_plus(name.decode("latin-1")), []).append(value)
    return parts | {name: repr(sorted(found)).encode() for name, found in values.items()}


def fingerprint(salt: bytes, name: str, value: bytes) -> str:
    message = name.encode("utf-8", "replace") + b"\0" + value
    return hmac.new(salt, message, "sha256").hexdigest()[:16]


def api_of(path: str, blob: bool = False) -> str:
    """/up/users/12 và /up/users/34 là một API. Với Azure Blob thì mỗi container là một API."""
    if blob:
        first = path.split("/", 3)[:3]
        return "/".join(first) + ("/{file}" if path.count("/") > 2 else "")
    return "/".join("{id}" if _ID.fullmatch(part) else part for part in path.split("/"))


def _signature(row: Row) -> str:
    return repr((row["salt"], sorted(row["parts"].items())))


def differences(a: Mapping[str, str], b: Mapping[str, str]) -> list[str]:
    names = [name for name in sorted(a.keys() | b.keys()) if a.get(name) != b.get(name)]
    if "query" in names and any(name.startswith("query:") for name in names):
        names.remove("query")  # Đã nói rõ tham số nào khác.
    return names


def _started(row: Row) -> float:
    return datetime.fromisoformat(row["started_at"]).timestamp()


def explain(rows: Iterable[Row]) -> None:
    """Thêm `reason` và lần trước đó giống nhất (`nearest`, `changed`) vào từng lần gọi của một API.

    `rows` xếp từ cũ tới mới.
    """
    last: dict[str, Row] = {}  # Lần gần nhất đi tìm cache, theo toàn bộ nội dung.
    kinds: OrderedDict[str, Row] = OrderedDict()  # Mỗi kiểu gọi một lần, mới nhất ở cuối.
    by_path: dict[str, OrderedDict[str, Row]] = {}
    seen: dict[str, int] = {}
    for row in rows:
        if row["parts"] is None:
            row["reason"] = {"code": "hit" if row["cache"] == "hit" else "old_log"}
            row["repeat"], row["nearest"], row["changed"] = False, None, []
            continue
        signature = _signature(row)
        same_path = by_path.setdefault(row["parts"].get("path", ""), OrderedDict())
        row["repeat"] = signature in seen
        if row["repeat"]:
            row["nearest"], row["changed"] = seen[signature], []
        else:
            row["nearest"], row["changed"] = _nearest(row, same_path or kinds)
        row["reason"] = _reason(row, last.get(signature))
        seen[signature] = row["id"]
        for group in (kinds, same_path):
            group[signature] = row
            group.move_to_end(signature)
            if len(group) > _NEAREST:
                group.popitem(last=False)
        if row["cache"] == "miss":
            last[signature] = row


def _nearest(row: Row, others: Mapping[str, Row]) -> tuple[int | None, list[str]]:
    nearest, changed = None, []
    for other in reversed(others.values()):
        if other["salt"] != row["salt"]:
            continue  # File cache đã bị xoá và tạo lại, dấu vân tay không so được nữa.
        found = differences(other["parts"], row["parts"])
        if nearest is None or len(found) < len(changed):
            nearest, changed = other["id"], found
    return nearest, changed


def _reason(row: Row, same: Row | None) -> dict[str, object]:
    if row["cache"] == "hit":
        return {"code": "hit"}
    if row["why"]:
        return {"code": row["why"]}
    if row["cache"] == "bypass":
        return {"code": "gate_error"}
    if same:
        found = {"with": same["id"], "ttl": same["ttl"]}
        age = _started(row) - _started(same)
        if age * 1000 < same["duration_ms"]:
            return {"code": "concurrent", **found}
        if same["saved"] != "saved":
            return {"code": "not_saved", "detail": same["saved"], "status": same["status"], **found}
        # Bản lưu bắt đầu tính giờ khi đã nhận xong.
        age -= same["duration_ms"] / 1000
        return {"code": "removed" if age < same["ttl"] else "expired", "age": age, **found}
    if not row["changed"]:
        return {"code": "first"}
    return {"code": "changed", "with": row["nearest"], "changed": row["changed"]}


def _varying(rows: list[Row]) -> list[dict[str, object]]:
    """Thành phần nào đổi giữa các lần gọi, đổi nhiều nhất trước."""
    known = [row for row in rows if row["parts"] is not None]
    known = [row for row in known if row["salt"] == known[-1]["salt"]]
    names = {name for row in known for name in row["parts"]}
    counts = {name: len({row["parts"].get(name) for row in known}) for name in names}
    if any(name.startswith("query:") and count > 1 for name, count in counts.items()):
        counts.pop("query", None)
    found = [{"name": n, "values": c, "of": len(known)} for n, c in counts.items() if c > 1]
    return sorted(found, key=lambda each: (-each["values"], each["name"]))


def _summary(api: str, rows: list[Row]) -> dict[str, object]:
    explain(rows)
    states = Counter(row["cache"] for row in rows)
    reasons = Counter(
        (row["reason"]["code"], row["reason"].get("detail"))
        for row in rows
        if row["cache"] != "hit"
    )
    return {
        "route": rows[-1]["route"],
        "method": rows[-1]["method"],
        "api": api,
        "total": len(rows),
        "hits": states["hit"],
        # Không được cache, dù giống hệt một lần trước đó.
        "repeats": sum(row["repeat"] and row["cache"] == "bypass" for row in rows),
        "latest": rows[-1]["id"],
        "started_at": rows[-1]["started_at"],
        "reasons": [
            {"code": code, "detail": detail, "count": count}
            for (code, detail), count in reasons.most_common()
        ],
        "varying": _varying(rows),
    }


def group(rows: Iterable[Row], blob_routes: set[str]) -> list[dict[str, object]]:
    """`rows` xếp từ cũ tới mới. API vừa được gọi nằm trước."""
    groups: dict[tuple[str, str, str], list[Row]] = {}
    for row in rows:
        api = api_of(row["path"], row["route"] in blob_routes)
        groups.setdefault((row["route"], row["method"], api), []).append(row)
    found = [_summary(api, each) for (_, _, api), each in groups.items()]
    return sorted(found, key=lambda each: -each["latest"])


def one_api(rows: Iterable[Row], api: str, blob: bool, limit: int) -> dict[str, object] | None:
    rows = [row for row in rows if api_of(row["path"], blob) == api]
    if not rows:
        return None
    summary = _summary(api, rows)
    hidden = ("salt", "parts", "why", "saved", "ttl", "repeat")
    return summary | {
        "runs": [
            {name: value for name, value in row.items() if name not in hidden}
            for row in reversed(rows[-limit:])
        ]
    }


# --- So sánh hai lần ---


def compare(a: Row, b: Row, route: Route | None) -> dict[str, object]:
    """`a` và `b` là hai dòng log đầy đủ. Giá trị trả về đã được che như trong log."""
    parts_a, parts_b = _logged_parts(a, route), _logged_parts(b, route)
    exact = bool(a["parts"] and b["parts"]) and a["salt"] == b["salt"]
    prints_a, prints_b = (a["parts"], b["parts"]) if exact else ({}, {})
    names = parts_a.keys() | parts_b.keys() | prints_a.keys() | prints_b.keys()
    in_key, ignored = [], []
    for name in sorted(names - {"body", "query", "upstream"}, key=_order):
        va, vb = parts_a.get(name), parts_b.get(name)
        counted = name in prints_a or name in prints_b if exact else _in_key(name, a, b, route)
        if exact and counted:
            differs = prints_a.get(name) != prints_b.get(name)
        else:
            differs = va != vb
        # Hai giá trị đã che trông giống nhau, và không có dấu vân tay để biết có giống thật không.
        unknown = not differs and not exact and MASK in (va or "")
        if differs or unknown:
            how = "unknown" if unknown else "masked" if va == vb else "value"
            short_a, short_b = _excerpts(va, vb)
            each = {"name": name, "how": how, "a": short_a, "b": short_b}
            (in_key if counted else ignored).append(each)
    if exact and prints_a.get("upstream") != prints_b.get("upstream"):
        in_key.append({"name": "upstream", "how": "hidden", "a": None, "b": None})
    if not any(each["name"].startswith("query:") for each in in_key):
        if exact and prints_a.get("query") != prints_b.get("query"):
            in_key.append({"name": "query", "how": "order", "a": a["query"], "b": b["query"]})
        elif not exact and a["query"] != b["query"] and not (route and route.azure_blob):
            in_key.append({"name": "query", "how": "order", "a": a["query"], "b": b["query"]})
    same_body = prints_a.get("body") == prints_b.get("body") if exact else None
    return {
        "exact": exact,
        "in_key": in_key,
        "ignored": ignored,
        "request_body": _compare_bodies(a, b, "request", same_body),
        "response_body": _compare_bodies(a, b, "response", None),
    }


def _order(name: str) -> tuple[int, str]:
    return ("path", "query", "header").index(name.partition(":")[0]), name


def _logged_parts(row: Row, route: Route | None) -> dict[str, str]:
    path = unquote(row["path"]) if route and route.azure_blob else row["path"]
    values: dict[str, list[str]] = {}
    for name, value in row["request_headers"]:
        values.setdefault(f"header:{name}", []).append(value)
    for parameter in row["query"].split("&") if row["query"] else []:
        name, _, value = parameter.partition("=")
        values.setdefault(f"query:{unquote_plus(name)}", []).append(unquote_plus(value))
    return {"path": path} | {name: ", ".join(sorted(found)) for name, found in values.items()}


def _in_key(name: str, a: Row, b: Row, route: Route | None) -> bool:
    """Dòng log cũ không ghi thành phần của khoá, nên tính lại theo cấu hình hiện tại."""
    if route is None:
        return True
    for row in (a, b):
        raw = [(n.encode("latin-1", "replace"), v.encode("latin-1", "replace"))
               for n, v in row["request_headers"]]  # fmt: skip
        if name in key_parts(route, b"", row["query"].encode(), request_headers(raw)):
            return True
    return False


def _compare_bodies(a: Row, b: Row, side: str, same: bool | None) -> dict[str, object]:
    """`same` là kết quả so dấu vân tay, None nếu không có. `how` cho biết khác kiểu gì."""
    text_a, text_b = a[f"{side}_body"], b[f"{side}_body"]
    states = {a[f"{side}_body_state"], b[f"{side}_body_state"]}
    if same:
        return {"how": "same", "changes": []}
    if states == {"empty"}:
        return {"how": "same", "changes": []}
    if states & {"binary", "encoded"} or (text_a is None and text_b is None):
        sizes = a[f"{side}_bytes"], b[f"{side}_bytes"]
        differs = same is False or sizes[0] != sizes[1]
        return {"how": "unreadable" if differs else "unknown", "changes": []}
    if text_a == text_b:
        if same is None:
            certain = states == {"full"} and MASK not in text_a
            return {"how": "same" if certain else "unknown", "changes": []}
        how = "beyond" if "truncated" in states else "masked" if MASK in text_a else "format"
        return {"how": how, "changes": []}
    changes: list[dict[str, object]] = []
    try:
        _walk(json.loads(text_a or ""), json.loads(text_b or ""), "", changes)
    except (ValueError, RecursionError):
        short_a, short_b = _excerpts(text_a, text_b)
        changes = [{"path": "", "a": short_a, "b": short_b}]
    how, more = "value" if changes else "format", len(changes) > _MAX_CHANGES
    return {"how": how, "changes": changes[:_MAX_CHANGES], "more": more}


_MISSING = object()


def _walk(a: Any, b: Any, path: str, changes: list[dict[str, object]]) -> None:
    if len(changes) > _MAX_CHANGES:
        return
    if isinstance(a, dict) and isinstance(b, dict):
        for name in [*a, *(name for name in b if name not in a)]:
            inner = f"{path}.{name}" if path else name
            _walk(a.get(name, _MISSING), b.get(name, _MISSING), inner, changes)
    elif isinstance(a, list) and isinstance(b, list):
        for index in range(max(len(a), len(b))):
            left = a[index] if index < len(a) else _MISSING
            right = b[index] if index < len(b) else _MISSING
            _walk(left, right, f"{path}[{index}]", changes)
    elif type(a) is not type(b) or a != b:
        short_a, short_b = _excerpts(_shown(a), _shown(b))
        changes.append({"path": path, "a": short_a, "b": short_b})


def _shown(value: Any) -> str | None:
    if value is _MISSING:
        return None
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def _excerpts(a: str | None, b: str | None) -> tuple[str | None, str | None]:
    """Cắt hai chuỗi dài quanh chỗ khác nhau đầu tiên."""
    start = 0
    if a is not None and b is not None and max(len(a), len(b)) > _EXCERPT:
        same = next((i for i, (x, y) in enumerate(zip(a, b, strict=False)) if x != y), None)
        start = max(0, (min(len(a), len(b)) if same is None else same) - _BEFORE)

    def cut(text: str | None) -> str | None:
        if text is None:
            return None
        end = start + _EXCERPT
        return ("…" if start else "") + text[start:end] + ("…" if len(text) > end else "")

    return cut(a), cut(b)
