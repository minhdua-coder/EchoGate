"""Route có upstream = "litellm": một địa chỉ kiểu OpenAI cho mọi nhà cung cấp mà LiteLLM hỗ trợ.

Được gắn vào httpx như một nơi nhận request, nên log, cache và streaming của cổng dùng y như với
dịch vụ thật.
"""

import json
import os
from collections.abc import AsyncIterator
from typing import Any

import anyio.to_thread
import httpx

# Chỉ nhận tham số của Chat Completions và vài tham số suy luận phổ biến. Các tham số riêng của
# LiteLLM như api_base sẽ cho phép người gọi gửi khoá trong biến môi trường tới nơi khác.
_PARAMS = frozenset(
    {
        "model", "messages", "stream", "stream_options", "temperature", "top_p", "n", "stop",
        "max_tokens", "max_completion_tokens", "presence_penalty", "frequency_penalty",
        "logit_bias", "user", "response_format", "seed", "tools", "tool_choice", "logprobs",
        "top_logprobs", "parallel_tool_calls", "functions", "function_call", "reasoning_effort",
        "verbosity", "modalities", "audio", "prediction", "service_tier", "web_search_options",
        "thinking", "top_k", "safety_settings", "store", "metadata", "prompt_cache_key",
        "safety_identifier",
    }
)  # fmt: skip


def _load() -> Any:
    # Mặc định LiteLLM tải bảng giá từ GitHub khi import; cổng không cần.
    os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    import litellm  # Mất vài giây, nên chỉ nạp khi có người gọi.

    return litellm


def _json(status: int, body: bytes) -> httpx.Response:
    headers = {"content-type": "application/json", "content-length": str(len(body))}
    # Dùng `stream` thay cho `content`, vì cổng đọc phản hồi theo kiểu stream.
    return httpx.Response(status, headers=headers, stream=httpx.ByteStream(body))


def _error(status: int, message: str, kind: str = "invalid_request_error") -> httpx.Response:
    error = {"message": message, "type": kind, "param": None, "code": None}
    return _json(status, json.dumps({"error": error}, ensure_ascii=False).encode())


def _failure(exc: Exception) -> tuple[int, str, str]:
    status = getattr(exc, "status_code", None)
    status = status if isinstance(status, int) and 400 <= status <= 599 else 500
    return status, str(getattr(exc, "message", exc)), type(exc).__name__


class _Events(httpx.AsyncByteStream):
    def __init__(self, chunks: Any) -> None:
        self._chunks = chunks

    async def __aiter__(self) -> AsyncIterator[bytes]:
        try:
            async for chunk in self._chunks:
                yield b"data: %s\n\n" % chunk.model_dump_json(exclude_none=True).encode()
        except Exception as exc:
            # Header đã gửi, nên báo lỗi bằng một sự kiện như OpenAI. SDK sẽ ném lỗi này ra.
            status, message, kind = _failure(exc)
            error = {"error": {"message": message, "type": kind, "code": status}}
            yield b"data: %s\n\n" % json.dumps(error).encode()
            return
        yield b"data: [DONE]\n\n"

    async def aclose(self) -> None:
        if close := getattr(self._chunks, "aclose", None):
            await close()


class LiteLLMTransport(httpx.AsyncBaseTransport):
    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.method != "POST" or not request.url.path.endswith("/chat/completions"):
            return _error(404, "Route LiteLLM chỉ hỗ trợ POST /v1/chat/completions.")
        try:
            params = json.loads(await request.aread())
        except ValueError:
            return _error(400, "Body phải là JSON.")
        if not isinstance(params, dict) or not isinstance(params.get("model"), str):
            return _error(400, "Thiếu model.")
        if unknown := sorted(set(params) - _PARAMS):
            return _error(400, f"Route LiteLLM không nhận tham số: {', '.join(unknown)}.")

        # Có khoá trong request thì dùng khoá đó, không thì LiteLLM tự đọc biến môi trường
        # của cổng (OPENAI_API_KEY, ANTHROPIC_API_KEY...).
        scheme, _, key = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() == "bearer" and key.strip():
            params["api_key"] = key.strip()
        litellm = await anyio.to_thread.run_sync(_load)
        try:
            result = await litellm.acompletion(
                **params,
                timeout=request.extensions.get("timeout", {}).get("read"),
                num_retries=0,
                max_retries=0,
            )
        except Exception as exc:
            return _error(*_failure(exc))
        if params.get("stream"):
            headers = {"content-type": "text/event-stream", "transfer-encoding": "chunked"}
            return httpx.Response(200, headers=headers, stream=_Events(result))
        return _json(200, result.model_dump_json(exclude_none=True).encode())
