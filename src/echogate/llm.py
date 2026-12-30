"""Hiểu nội dung một lần gọi LLM: input dạng chữ để copy, output dạng chữ để sửa, và dựng lại
phản hồi đúng dạng mà SDK của ứng dụng đang chờ, kể cả khi ứng dụng gọi kiểu stream."""

import base64
import json
import re
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs

from .headers import RawHeaders

# Đuôi đường dẫn -> dạng API. Đường dẫn khác (files, batches, models...) chỉ được chuyển tiếp.
_APIS = (
    (re.compile(r"/chat/completions/?$"), "chat"),  # OpenAI và các dịch vụ tương thích
    (re.compile(r"/responses/?$"), "responses"),  # OpenAI Responses
    (re.compile(r"/messages/?$"), "messages"),  # Anthropic
    (re.compile(r":(?:streamG|g)enerateContent$"), "gemini"),
    (re.compile(r"/embeddings/?$"), "embeddings"),  # Chỉ cache, output không phải chữ để sửa.
)
# Khác nhau ở mỗi lần gọi hoặc mỗi lần thử lại, không ảnh hưởng tới câu trả lời.
_NOT_IN_KEY = frozenset({b"idempotency-key", b"x-client-request-id", b"accept-encoding"})
# Chỉ đúng với lần gọi gốc, phát lại từ cache sẽ làm ứng dụng hiểu sai.
_STALE_HEADERS = re.compile(
    rb"date|retry-after.*|x-ratelimit-.*|anthropic-ratelimit-.*|server-timing"
)


@dataclass(frozen=True)
class Call:
    api: str
    stream: str  # "" (một JSON), "sse" hoặc "array" (Gemini stream không có alt=sse)
    model: str
    body: bytes  # Nguyên văn những gì ứng dụng gửi.

    @property
    def data(self) -> dict[str, Any]:
        return json.loads(self.body)


@dataclass(frozen=True)
class Output:
    text: str
    complete: bool  # False: bị cắt, báo lỗi hoặc chưa xong, nên không được cache.
    only_text: bool = True  # False: có tool call hay nội dung khác ngoài chữ.


def parse_call(method: str, path: str, query: str, body: bytes) -> Call | None:
    """None nếu đây không phải lần gọi mà cùng input thì dùng lại được output."""
    api = next((name for pattern, name in _APIS if pattern.search(path)), None)
    if method != "POST" or api is None:
        return None
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    # Kết quả còn phụ thuộc vào trạng thái dịch vụ đang giữ, hoặc phải hỏi lại mới có.
    if api == "responses" and (data.get("background") or data.get("conversation")):
        return None
    model = data.get("model")
    if api == "gemini":
        model = path.rpartition("/")[2].partition(":")[0]
        stream = ""
        if path.endswith(":streamGenerateContent"):
            stream = "sse" if parse_qs(query).get("alt") == ["sse"] else "array"
    else:
        stream = "sse" if data.get("stream") is True else ""
    return Call(api, stream, model if isinstance(model, str) else "", body)


def key_headers(headers: RawHeaders) -> RawHeaders:
    return [
        (name, _identity(value) if name.lower() == b"authorization" else value)
        for name, value in headers
        if name.lower() not in _NOT_IN_KEY and not name.lower().startswith(b"x-stainless-")
    ]


def _identity(authorization: bytes) -> bytes:
    """Token Entra ID đổi khoảng mỗi giờ, nên nhận người gọi theo tài khoản ghi trong token.

    Chữ ký không được kiểm tra: cổng không xác thực ai, và người gọi được cổng cũng xem được log.
    """
    scheme, _, token = authorization.partition(b" ")
    parts = token.strip().split(b".")
    if scheme.lower() != b"bearer" or len(parts) != 3:
        return authorization
    try:
        claims = json.loads(base64.urlsafe_b64decode(parts[1] + b"=" * (-len(parts[1]) % 4)))
        if not (claims["iss"] and (claims.get("oid") or claims.get("sub"))):
            return authorization
    except (ValueError, LookupError, TypeError, AttributeError, RecursionError):
        return authorization
    names = ("iss", "tid", "aud", "oid", "sub", "appid", "azp", "scp", "roles")
    return json.dumps([claims.get(name) for name in names]).encode()


def plain_encoding(headers: RawHeaders) -> RawHeaders:
    """Xin phản hồi không nén, để luôn đọc và kiểm tra được dù ứng dụng nhận br hay zstd."""
    kept = [(name, value) for name, value in headers if name.lower() != b"accept-encoding"]
    return [*kept, (b"accept-encoding", b"identity")]


def stored_headers(headers: RawHeaders) -> RawHeaders:
    return [(name, value) for name, value in headers if not _STALE_HEADERS.fullmatch(name.lower())]


# ---- Input ----


def _part(part: Any) -> str:
    if isinstance(part, str):
        return part
    if not isinstance(part, dict):
        return json.dumps(part, ensure_ascii=False)
    if isinstance(part.get("text"), str) and part.get("type") != "tool_result":
        return part["text"]
    if part.get("type") in ("reasoning", "thinking", "redacted_thinking"):
        return ""
    if part.get("type") == "tool_result":
        return f"[kết quả tool]\n{_content(part.get('content'))}"
    dumped = json.dumps(part, ensure_ascii=False)
    # Ảnh, âm thanh, file: chuỗi base64 dán vào khung chat không có tác dụng gì.
    if re.search(r'"(?:data|file_data|url|image_url)": ?"(?:data:|[A-Za-z0-9+/=_-]{200})', dumped):
        return ATTACHMENT
    return dumped


ATTACHMENT = "[File đính kèm không copy được dưới dạng chữ, cần gửi riêng]"


def _content(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, list):
        return "\n\n".join(filter(None, map(_part, content)))
    return _part(content)


def _turns(call: Call) -> Iterator[tuple[str, str]]:
    data = call.data
    if call.api == "gemini":
        system = data.get("systemInstruction", data.get("system_instruction"))
        messages = data.get("contents")
    else:
        system = data.get("system" if call.api == "messages" else "instructions")
        messages = data.get("input" if call.api == "responses" else "messages")
    if isinstance(system, dict):
        system = system.get("parts")
    if system:
        yield "system", _content(system)
    for message in messages if isinstance(messages, list) else [messages]:
        if not isinstance(message, dict):
            yield "user", _content(message)
            continue
        content = message.get("content", message.get("parts"))
        if content is None and "role" not in message and "parts" not in message:
            yield str(message.get("type", "user")), _part(message)  # function_call của Responses
            continue
        text = _content(content)
        if message.get("tool_calls"):
            calls = json.dumps(message["tool_calls"], ensure_ascii=False)
            text = "\n\n".join(filter(None, (text, f"[gọi tool] {calls}")))
        yield str(message.get("role", "user")), text


def _schema(call: Call) -> Any:
    """Yêu cầu output là JSON: schema, {} nếu chỉ cần là JSON, None nếu không yêu cầu."""

    def dig(*path: str) -> Any:
        value: Any = call.data
        for name in path:
            value = value.get(name) if isinstance(value, dict) else None
        return value

    if call.api == "gemini":
        for config in ("generationConfig", "generation_config"):
            for mime in ("responseMimeType", "response_mime_type"):
                if dig(config, mime) == "application/json":
                    names = ("responseJsonSchema", "responseSchema", "response_schema")
                    return next((s for name in names if (s := dig(config, name))), {})
        return None
    if call.api == "messages":
        wanted = dig("output_config", "format") or dig("output_format")
    else:
        wanted = dig("response_format") if call.api == "chat" else dig("text", "format")
    if not isinstance(wanted, dict) or wanted.get("type") not in ("json_object", "json_schema"):
        return None
    nested = wanted.get("json_schema")
    nested = nested if isinstance(nested, dict) else {}
    return wanted.get("schema") or nested.get("schema") or {}


def input_text(call: Call) -> str:
    """Toàn bộ input dưới dạng chữ. Chữ trong từng tin nhắn được giữ nguyên văn."""
    turns = [(role, text) for role, text in _turns(call) if text]
    schema, tools = _schema(call), call.data.get("tools")
    if tools:
        turns.append(("tools", json.dumps(tools, ensure_ascii=False, indent=2)))
    if schema is not None:
        rule = "Chỉ trả về JSON hợp lệ."
        if schema:
            rule = "Chỉ trả về JSON hợp lệ theo schema:\n" + json.dumps(
                schema, ensure_ascii=False, indent=2
            )
        turns.append(("định dạng output", rule))
    if len(turns) == 1:
        return turns[0][1]
    return "\n\n".join(f"### {role}\n\n{text}" for role, text in turns)


# ---- Đọc output ----


def _events(text: str) -> Iterator[Any]:
    """Phần data đã parse của từng sự kiện SSE."""
    for block in re.split(r"\r?\n\r?\n", text):
        lines = [line[5:].strip() for line in block.splitlines() if line.startswith("data:")]
        if lines and (data := "\n".join(lines)) != "[DONE]":
            yield json.loads(data)


def read_output(call: Call, body: str) -> Output | None:
    """None nếu không hiểu được phản hồi."""
    try:
        if call.stream == "sse":
            items = list(_events(body))
        else:
            data = json.loads(body)
            items = data if isinstance(data, list) else [data]
        if not items or any(item.get("error") for item in items):
            return None
        return _READERS[call.api](items, bool(call.stream))
    except (ValueError, LookupError, TypeError, AttributeError, RecursionError):
        return None


def _read_chat(items: list[dict], stream: bool) -> Output:
    texts, complete, only_text = [], False, True
    for item in items:
        for choice in item.get("choices") or []:
            message = choice["delta" if stream else "message"] or {}
            only_text &= not (message.get("tool_calls") or message.get("function_call"))
            complete |= choice.get("finish_reason") is not None
            if not choice.get("index"):
                texts.append(message.get("content") or "")
    return Output("".join(texts), complete, only_text)


def _read_messages(items: list[dict], stream: bool) -> Output:
    if not stream:
        blocks = items[0]["content"]
        text = "".join(block["text"] for block in blocks if block["type"] == "text")
        return Output(text, items[0].get("stop_reason") is not None, _plain(blocks))
    texts = [
        item["delta"]["text"]
        for item in items
        if item["type"] == "content_block_delta" and item["delta"]["type"] == "text_delta"
    ]
    blocks = [item["content_block"] for item in items if item["type"] == "content_block_start"]
    return Output("".join(texts), items[-1]["type"] == "message_stop", _plain(blocks))


def _plain(blocks: list[dict]) -> bool:
    return all(block["type"] in ("text", "thinking", "redacted_thinking") for block in blocks)


def _read_responses(items: list[dict], stream: bool) -> Output:
    response = items[-1]["response"] if stream else items[0]
    messages = [item for item in response["output"] if item["type"] == "message"]
    parts = [part for message in messages for part in message["content"]]
    return Output(
        "".join(part["text"] for part in parts if part["type"] == "output_text"),
        response["status"] == "completed",
        all(item["type"] in ("message", "reasoning") for item in response["output"]),
    )


def _read_gemini(items: list[dict], stream: bool) -> Output:
    texts, complete, only_text = [], False, True
    for item in items:
        for candidate in (item.get("candidates") or [])[:1]:
            complete |= candidate.get("finishReason") is not None
            for part in (candidate.get("content") or {}).get("parts") or []:
                only_text &= "text" in part
                if not part.get("thought"):
                    texts.append(part.get("text", ""))
    return Output("".join(texts), complete, only_text)


_READERS = {
    "chat": _read_chat,
    "messages": _read_messages,
    "responses": _read_responses,
    "gemini": _read_gemini,
    "embeddings": lambda items, _: Output("", bool(items[0]["data"]), False),
}


class StreamEnd:
    """Nhận ra sự kiện cuối của SSE. SDK thường ngắt ngay tại đó, không đợi hết kết nối."""

    _LAST = {
        "chat": rb"data: ?\[DONE\]",
        "messages": rb"event: ?message_stop\b",
        "responses": rb"event: ?response\.completed\b",
    }

    def __init__(self, call: Call | None) -> None:
        last = self._LAST.get(call.api) if call and call.stream == "sse" else None
        self._pattern = re.compile(last) if last else None
        self._event = bytearray()

    def seen(self, chunk: bytes) -> bool:
        if self._pattern is None:
            return False
        # Dấu kết thúc sự kiện có thể nằm vắt qua hai đoạn, nên tìm trên phần đã ghép.
        self._event += chunk.replace(b"\r", b"")
        *done, rest = self._event.split(b"\n\n")
        self._event = bytearray(rest)
        return any(self._pattern.match(event.lstrip()) for event in done)


# ---- Dựng phản hồi từ output do người dùng nhập ----


class OutputError(ValueError):
    pass


def check_output(call: Call, text: str) -> str:
    """Bản sẽ lưu. Ứng dụng cần JSON thì bỏ khung ``` mà agent chat hay thêm, rồi kiểm tra."""
    if not text.strip():
        raise OutputError("Output đang trống.")
    if _schema(call) is None:
        return text
    if fenced := re.fullmatch(r"\s*```[\w-]*\s*\n(.*?)\n?\s*```\s*", text, re.DOTALL):
        text = fenced[1]
    try:
        json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise OutputError(f"Ứng dụng cần JSON nhưng output chưa phải JSON hợp lệ: {exc}") from None
    return text


def _sse(events: list[dict], *, named: bool = False) -> bytes:
    lines = []
    for event in events:
        name = f"event: {event['type']}\n" if named else ""
        lines.append(f"{name}data: {json.dumps(event, ensure_ascii=False)}\n\n")
    return "".join(lines).encode("utf-8", "replace")


def build_reply(call: Call, text: str) -> tuple[RawHeaders, bytes]:
    result = _BUILDERS[call.api](call, text, uuid.uuid4().hex)
    if isinstance(result, bytes):
        return [(b"content-type", b"text/event-stream; charset=utf-8")], result
    body = json.dumps(result, ensure_ascii=False).encode("utf-8", "replace")
    return [
        (b"content-type", b"application/json"),
        (b"content-length", b"%d" % len(body)),
    ], body


# Không gọi LLM nên số token luôn là 0; các trường vẫn phải có để SDK đọc được.


def _build_chat(call: Call, text: str, id: str) -> dict | bytes:
    data = call.data
    usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    base = {"id": f"chatcmpl-{id}", "created": int(time.time()), "model": call.model}
    count = data.get("n") if isinstance(data.get("n"), int) else 1
    message = {"role": "assistant", "content": text}
    if not call.stream:
        choices = [
            {
                "index": i,
                "message": {**message, "refusal": None},
                "logprobs": None,
                "finish_reason": "stop",
            }
            for i in range(count)
        ]
        return {**base, "object": "chat.completion", "choices": choices, "usage": usage}
    base["object"] = "chat.completion.chunk"
    events = []
    for i in range(count):
        for delta, reason in ((message, None), ({}, "stop")):
            choice = {"index": i, "delta": delta, "logprobs": None, "finish_reason": reason}
            events.append({**base, "choices": [choice]})
    if (data.get("stream_options") or {}).get("include_usage"):
        events.append({**base, "choices": [], "usage": usage})
    return _sse(events) + b"data: [DONE]\n\n"


def _build_messages(call: Call, text: str, id: str) -> dict | bytes:
    message = {
        "id": f"msg_{id}",
        "type": "message",
        "role": "assistant",
        "model": call.model,
        "content": [{"type": "text", "text": text}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {"input_tokens": 0, "output_tokens": 0},
    }
    if not call.stream:
        return message
    ending = {"stop_reason": "end_turn", "stop_sequence": None}
    events = [
        {"type": "message_start", "message": {**message, "content": [], "stop_reason": None}},
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "text", "text": ""},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": text},
        },
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": ending, "usage": {"output_tokens": 0}},
        {"type": "message_stop"},
    ]
    return _sse(events, named=True)


def _build_responses(call: Call, text: str, id: str) -> dict | bytes:
    data = call.data
    part = {"type": "output_text", "text": text, "annotations": [], "logprobs": []}
    item = {
        "type": "message",
        "id": f"msg_{id}",
        "status": "completed",
        "role": "assistant",
        "content": [part],
    }
    response = {
        "id": f"resp_{id}",
        "object": "response",
        "created_at": int(time.time()),
        "status": "completed",
        "error": None,
        "incomplete_details": None,
        "instructions": data.get("instructions"),
        "metadata": data.get("metadata") or {},
        "model": call.model,
        "output": [item],
        "parallel_tool_calls": data.get("parallel_tool_calls", True),
        "previous_response_id": data.get("previous_response_id"),
        "temperature": data.get("temperature"),
        "text": data.get("text") or {"format": {"type": "text"}},
        "tool_choice": data.get("tool_choice", "auto"),
        "tools": data.get("tools") or [],
        "top_p": data.get("top_p"),
        "usage": {
            "input_tokens": 0,
            "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
            "output_tokens": 0,
            "output_tokens_details": {"reasoning_tokens": 0},
            "total_tokens": 0,
        },
    }
    if not call.stream:
        return response
    started = {**response, "status": "in_progress", "output": [], "usage": None}
    where = {"item_id": item["id"], "output_index": 0, "content_index": 0}
    events = [
        {"type": "response.created", "response": started},
        {"type": "response.in_progress", "response": started},
        {
            "type": "response.output_item.added",
            "output_index": 0,
            "item": {**item, "status": "in_progress", "content": []},
        },
        {"type": "response.content_part.added", **where, "part": {**part, "text": ""}},
        {"type": "response.output_text.delta", **where, "delta": text, "logprobs": []},
        {"type": "response.output_text.done", **where, "text": text, "logprobs": []},
        {"type": "response.content_part.done", **where, "part": part},
        {"type": "response.output_item.done", "output_index": 0, "item": item},
        {"type": "response.completed", "response": response},
    ]
    return _sse([{**e, "sequence_number": n} for n, e in enumerate(events)], named=True)


def _build_gemini(call: Call, text: str, id: str) -> dict | list | bytes:
    reply = {
        "candidates": [
            {
                "content": {"role": "model", "parts": [{"text": text}]},
                "finishReason": "STOP",
                "index": 0,
            }
        ],
        "usageMetadata": {"promptTokenCount": 0, "candidatesTokenCount": 0, "totalTokenCount": 0},
        "modelVersion": call.model,
        "responseId": id,
    }
    if call.stream == "sse":
        return _sse([reply])
    return [reply] if call.stream else reply


_BUILDERS = {
    "chat": _build_chat,
    "messages": _build_messages,
    "responses": _build_responses,
    "gemini": _build_gemini,
}


def editable(call: Call) -> bool:
    return call.api in _BUILDERS
