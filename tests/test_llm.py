"""Dùng SDK chính thức gọi qua cổng, để kiểm tra output đã sửa đúng dạng mà ứng dụng thật đọc."""

import base64
import json
import sqlite3
import time
from contextlib import closing, contextmanager

import anthropic
import httpx
import openai
import pytest
from google import genai

from echogate.app import create_app
from echogate.config import ConfigError, parse_config
from echogate.llm import StreamEnd, input_text, parse_call

from .conftest import serve

# Có xuống dòng, dấu nháy, tiếng Việt và ký tự ngoài BMP: phải tới ứng dụng đúng từng ký tự.
ANSWER = 'Chào "Đua"\n\n  dòng 2 \\n 🎉 </script>\n'
ASK = [{"role": "user", "content": "password: hunter2, dịch giúp"}]


def sse(*events):
    return "".join(f"data: {json.dumps(event)}\n\n" for event in events).encode()


class LLM:
    """Trả số thứ tự lượt gọi. Mỗi dạng API viết tay theo tài liệu của nhà cung cấp."""

    def __init__(self):
        self.calls = 0
        self.seen = []
        self.status = 200
        self.fail_midway = False
        self.tool = False

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return
        data, more = b"", True
        while more:
            message = await receive()
            data += message.get("body", b"")
            more = message.get("more_body", False)
        self.calls += 1
        self.seen.append((scope["path"], dict(scope["headers"]), data))
        sent = json.loads(data) if data else {}
        kind, body = b"application/json", self.reply(scope["path"], sent)
        if self.status != 200:
            body = b'{"error": {"message": "het tien", "type": "quota", "code": "x"}}'
        elif isinstance(body, bytes):
            kind = b"text/event-stream"
        else:
            body = json.dumps(body).encode()
        headers = [
            (b"content-type", kind),
            # Đúng như nhà cung cấp thật gửi; không được làm hỏng cache.
            (b"set-cookie", b"__cf_bm=x"),
            (b"cache-control", b"no-cache"),
            (b"x-ratelimit-remaining-requests", b"9"),
        ]
        await send({"type": "http.response.start", "status": self.status, "headers": headers})
        for i in range(0, len(body), 37):
            await send({"type": "http.response.body", "body": body[i : i + 37], "more_body": True})
        await send({"type": "http.response.body", "body": b""})

    def reply(self, path, sent):
        text = f"trả lời {self.calls}"
        if path.endswith("/chat/completions"):
            base = {"id": "c", "created": 1, "model": "m"}
            message = {"role": "assistant", "content": text}
            if self.tool:
                function = {"name": "f", "arguments": "{}"}
                message["tool_calls"] = [{"id": "t", "type": "function", "function": function}]
            if not sent.get("stream"):
                choice = {"index": 0, "message": message, "finish_reason": "stop"}
                return {**base, "object": "chat.completion", "choices": [choice]}
            base["object"] = "chat.completion.chunk"
            first = {**base, "choices": [{"index": 0, "delta": message, "finish_reason": None}]}
            if self.fail_midway:
                return sse(first, {"error": {"message": "quá tải", "type": "server_error"}})
            last = {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
            return sse(first, last) + b"data: [DONE]\n\n"
        if path.endswith("/messages"):
            return {
                "id": "m", "type": "message", "role": "assistant", "model": "m",
                "content": [{"type": "text", "text": text}], "stop_reason": "end_turn",
                "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1},
            }  # fmt: skip
        if path.endswith("/embeddings"):
            return {"object": "list", "data": [{"index": 0, "embedding": [self.calls]}]}
        return {"n": self.calls}


@pytest.fixture
def llm():
    app = LLM()
    with serve(app) as url:
        app.url = url
        yield app


class Gate:
    def __init__(self, url, client):
        self.url, self.http = url, client

    def last_log(self, count):
        """Id dòng log mới nhất khi đã ghi đủ `count` dòng."""
        deadline = time.monotonic() + 5
        while (latest := self.http.get("/_echogate/logs").json()["latest"]) < count:
            assert time.monotonic() < deadline
            time.sleep(0.02)
        return latest

    def details(self, id):
        return self.http.get(f"/_echogate/logs/{id}/llm")

    def edit(self, id, text=ANSWER, ttl=3600):
        return self.http.put(f"/_echogate/logs/{id}/llm", json={"text": text, "ttl": ttl})


@pytest.fixture
def start(llm, tmp_path):
    @contextmanager
    def run(cache=None, log=None, **route):
        config = parse_config(
            {
                "log": {"path": str(tmp_path / "log.db"), **(log or {})},
                "cache": {"path": str(tmp_path / "cache.db"), **(cache or {})},
                "routes": {"foundry": {"upstream": llm.url, "llm": True, **route}},
            }
        )
        with (
            serve(create_app(config)) as url,
            httpx.Client(base_url=url, timeout=30, trust_env=False) as client,
        ):
            yield Gate(url, client)

    return run


@pytest.fixture
def gate(start):
    with start() as gate:
        yield gate


def openai_client(gate, key="khoa-a", route="foundry"):
    http = httpx.Client(trust_env=False)
    url = f"{gate.url}/{route}/openai/v1"
    return openai.OpenAI(base_url=url, api_key=key, max_retries=0, http_client=http)


def chat(gate, stream=False, messages=ASK, key="khoa-a", **extra):
    client = openai_client(gate, key)
    result = client.chat.completions.create(model="m", messages=messages, stream=stream, **extra)
    if not stream:
        return result.choices[0].message.content
    return "".join(c.choices[0].delta.content or "" for c in result if c.choices)


def ask_chat(gate, stream):
    return chat(gate, stream, **({"stream_options": {"include_usage": True}} if stream else {}))


def ask_responses(gate, stream):
    client = openai_client(gate)
    if not stream:
        return client.responses.create(model="m", input="hỏi").output_text
    with client.responses.stream(model="m", input="hỏi") as events:
        texts = [e.delta for e in events if e.type == "response.output_text.delta"]
        assert events.get_final_response().output_text == "".join(texts)
    return "".join(texts)


def ask_messages(gate, stream):
    client = anthropic.AnthropicFoundry(
        base_url=f"{gate.url}/foundry/anthropic", api_key="k", max_retries=0
    )
    params = {"model": "m", "max_tokens": 9, "messages": ASK}
    if not stream:
        return client.messages.create(**params).content[0].text
    with client.messages.stream(**params) as events:
        text = "".join(events.text_stream)
        assert events.get_final_message().stop_reason == "end_turn"
    return text


def ask_gemini(gate, stream):
    options = {"base_url": f"{gate.url}/foundry"}
    # Giữ biến `client`, vì bị thu hồi là nó tự đóng kết nối.
    client = genai.Client(api_key="k", http_options=options)
    models = client.models
    if stream:
        return "".join(c.text for c in models.generate_content_stream(model="m", contents="hỏi"))
    return models.generate_content(model="m", contents="hỏi").text


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("ask", [ask_chat, ask_responses, ask_messages, ask_gemini])
def test_edited_output_reaches_every_sdk(gate, llm, ask, stream):
    # Kể cả khi lần gọi gốc hỏng (hết tiền, sai khoá), vẫn điền được output cho nó.
    llm.status = 400
    with pytest.raises(Exception, match="het tien"):
        ask(gate, stream)
    log = gate.last_log(1)
    saved = gate.edit(log).json()
    assert (saved["output"], saved["edited"], saved["source"]) == (ANSWER, True, "cache")
    assert ask(gate, stream) == ANSWER
    assert llm.calls == 1


def test_streamed_and_plain_answers_are_cached(gate, llm):
    assert chat(gate) == chat(gate) == "trả lời 1"
    assert chat(gate, stream=True) == chat(gate, stream=True) == "trả lời 2"
    assert chat(gate, messages=[{"role": "user", "content": "khác"}]) == "trả lời 3"
    assert chat(gate, key="khoa-b") == "trả lời 4"
    # SDK ngắt ngay sau [DONE], không được ghi thành lỗi.
    gate.last_log(6)
    logs = gate.http.get("/_echogate/logs").json()["items"]
    assert [log["error"] for log in logs] == [None] * 6
    assert [log["cache"] for log in logs] == ["miss", "miss", "hit", "miss", "hit", "miss"]


def test_hit_drops_headers_of_the_original_call(gate):
    url = "/foundry/openai/v1/chat/completions"
    first = gate.http.post(url, json={"model": "m", "messages": ASK})
    assert "x-ratelimit-remaining-requests" in first.headers and not first.cookies
    second = gate.http.post(url, json={"model": "m", "messages": ASK})
    assert second.headers["x-echogate-cache"] == "hit"
    assert "x-ratelimit-remaining-requests" not in second.headers


def test_broken_stream_is_not_cached(gate, llm):
    llm.fail_midway = True
    for _ in range(2):
        with pytest.raises(openai.APIError):
            chat(gate, stream=True)
    assert llm.calls == 2


def test_only_generation_calls_are_cached(gate, llm):
    for method, path, body in (
        ("GET", "models", None),
        ("GET", "responses/r1", None),
        ("POST", "files", {"a": 1}),
        ("POST", "responses", {"model": "m", "input": "x", "background": True}),
    ):
        for _ in range(2):
            gate.http.request(method, f"/foundry/openai/v1/{path}", json=body)
    assert llm.calls == 8
    for _ in range(2):
        gate.http.post("/foundry/openai/v1/embeddings", json={"model": "m", "input": "x"})
    assert llm.calls == 9
    log = gate.last_log(10)
    assert gate.details(log).json()["editable"] is False
    assert gate.edit(log).status_code == 409


def test_input_is_exact_even_when_log_is_masked_and_cut(start):
    long = "sk-abcdefghijklmnop " + "dài " * 2000
    with start(log={"max_body_bytes": 100}) as gate:
        body = json.dumps({"model": "m", "messages": [{"role": "user", "content": long}]}, indent=1)
        gate.http.post("/foundry/openai/v1/chat/completions", content=body)
        log = gate.last_log(1)
        assert "sk-abc" not in gate.http.get(f"/_echogate/logs/{log}").text
        found = gate.details(log).json()
        assert (found["input"], found["raw"]) == (long, body)
        assert found["output"] == "trả lời 1"


def test_edit_survives_refresh_and_clear_until_removed(gate, llm):
    chat(gate)
    log = gate.last_log(1)
    gate.edit(log)
    # App xin bản mới thì được bản mới, nhưng không ghi đè lên bản đã sửa.
    assert chat(gate, extra_headers={"Cache-Control": "no-cache"}) == "trả lời 2"
    assert chat(gate) == ANSWER
    assert gate.http.delete("/_echogate/cache").json() == {"deleted": 0, "edited": 1}
    assert chat(gate) == ANSWER
    assert gate.http.delete(f"/_echogate/logs/{log}/llm").json()["edited"] is False
    assert chat(gate) == "trả lời 3"
    gate.edit(log)
    assert gate.http.delete("/_echogate/cache?everything=true").json()["edited"] == 0
    assert gate.details(log).status_code == 410
    assert chat(gate) == "trả lời 4"


def test_edit_survives_restart_and_expires(start):
    with start() as gate:
        chat(gate)
        assert gate.edit(gate.last_log(1), ttl=None).json()["expires_at"] is None
    with start() as gate:
        assert chat(gate) == ANSWER
        log = gate.last_log(2)
        gate.edit(log, ttl=0.2)
        time.sleep(0.3)
        assert chat(gate) == "trả lời 2"
        assert gate.edit(log, ttl=0).status_code == 422


def test_edit_is_not_evicted(start):
    with start(cache={"max_total_bytes": 3000, "max_entry_bytes": 3000}) as gate:
        chat(gate)
        gate.edit(gate.last_log(1))
        for n in range(12):
            chat(gate, messages=[{"role": "user", "content": str(n)}])
        assert chat(gate) == ANSWER
        assert gate.edit(gate.last_log(14), "x" * 5000).status_code == 507
        assert chat(gate) == ANSWER


def test_json_answer_is_checked(gate):
    form = {"type": "json_schema", "json_schema": {"name": "a", "schema": {"type": "object"}}}
    chat(gate, response_format=form)
    log = gate.last_log(1)
    assert '"type": "object"' in gate.details(log).json()["input"]
    assert gate.edit(log, "Đây ạ: {}").status_code == 422
    assert gate.edit(log, " ").status_code == 422
    gate.edit(log, 'x\n```json\n{"a": 1}\n```'[2:])
    assert chat(gate, response_format=form) == '{"a": 1}'


def test_tool_call_output_is_flagged(gate, llm):
    llm.tool = True
    chat(gate)
    assert gate.details(gate.last_log(1)).json()["only_text"] is False


def test_nothing_is_kept_when_cache_is_off(start, tmp_path, llm):
    with start(cache={"enabled": False}) as gate:
        chat(gate)
        chat(gate, stream=True)
        assert gate.details(gate.last_log(2)).status_code == 404
        assert gate.http.get("/_echogate/logs").json()["items"][0]["error"] is None
        assert gate.http.get("/_echogate/logs/1").json()["llm"] is False
    with closing(sqlite3.connect(tmp_path / "cache.db")) as db:
        assert db.execute("SELECT count(*) FROM llm_inputs").fetchone()[0] == 0


def token(**claims):
    parts = ({"alg": "RS256"}, claims)
    encoded = [base64.urlsafe_b64encode(json.dumps(p).encode()).decode().rstrip("=") for p in parts]
    return ".".join([*encoded, f"chuky{claims.get('exp')}"])


def test_renewed_entra_token_is_the_same_caller(gate):
    who = {"iss": "https://sts.windows.net/t", "tid": "t", "aud": "https://ai.azure.com"}
    assert chat(gate, key=token(**who, oid="a", exp=1)) == "trả lời 1"
    assert chat(gate, key=token(**who, oid="a", exp=2)) == "trả lời 1"
    assert chat(gate, key=token(**who, oid="b", exp=2)) == "trả lời 2"
    assert chat(gate, key=token(aud="x", exp=1)) == "trả lời 3"
    assert chat(gate, key=token(aud="x", exp=2)) == "trả lời 4"


def test_retry_headers_do_not_split_the_cache(gate, llm):
    for n in range(2):
        headers = {"idempotency-key": str(n), "x-stainless-retry-count": str(n)}
        gate.http.post(
            "/foundry/openai/v1/chat/completions", json={"model": "m"}, headers=headers
        )
    assert llm.calls == 1
    assert llm.seen[0][1][b"accept-encoding"] == b"identity"


def test_old_files_are_upgraded(start, tmp_path):
    with closing(sqlite3.connect(tmp_path / "cache.db")) as db, db:
        db.execute(
            "CREATE TABLE entries (key TEXT PRIMARY KEY, resource TEXT NOT NULL, created_at REAL"
            " NOT NULL, expires_at REAL NOT NULL, size INTEGER NOT NULL, headers TEXT NOT NULL,"
            " body BLOB NOT NULL)"
        )
    with start() as gate:
        chat(gate)
        gate.last_log(1)
    with closing(sqlite3.connect(tmp_path / "log.db")) as db, db:
        db.execute("ALTER TABLE exchanges DROP COLUMN llm_key")
    with start() as gate:
        assert gate.http.get("/_echogate/logs/1").json()["llm"] is False
        chat(gate)
        assert gate.edit(gate.last_log(2)).status_code == 200
        assert chat(gate) == ANSWER


def test_input_text_keeps_every_turn():
    body = {
        "model": "m",
        "messages": [
            {"role": "system", "content": "Luật"},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Xem  ảnh\n"},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
                ],
            },
            {"role": "assistant", "content": None, "tool_calls": [{"id": "t1"}]},
            {"role": "tool", "content": "kết quả"},
        ],
    }
    call = parse_call("POST", "/v1/chat/completions", "", json.dumps(body).encode())
    text = input_text(call)
    assert text.startswith("### system\n\nLuật\n\n### user\n\nXem  ảnh\n\n\n[File đính kèm")
    assert "AAAA" not in text
    assert text.endswith('### assistant\n\n[gọi tool] [{"id": "t1"}]\n\n### tool\n\nkết quả')


def test_foundry_paths():
    body = b'{"model": "gpt", "stream": true}'
    for path, api in (
        ("/openai/v1/chat/completions", "chat"),
        ("/openai/deployments/gpt/chat/completions", "chat"),
        ("/models/chat/completions", "chat"),
        ("/api/projects/p/openai/v1/responses", "responses"),
        ("/anthropic/v1/messages", "messages"),
    ):
        call = parse_call("POST", path, "api-version=2024-10-21", body)
        assert (call.api, call.stream, call.model) == (api, "sse", "gpt")
    assert parse_call("POST", "/anthropic/v1/messages/batches", "", body) is None
    assert parse_call("POST", "/openai/v1/responses", "", b"[") is None


def test_stream_end_is_found_across_chunks():
    call = parse_call("POST", "/v1/chat/completions", "", b'{"stream": true}')
    data = b'data: {"t": "data: [DONE]"}\r\n\r\ndata: [DONE]\r\n\r\n'
    end = StreamEnd(call)
    assert [end.seen(data[i : i + 1]) for i in range(len(data))].index(True) == len(data) - 1


def test_llm_route_config():
    def route(**values):
        return parse_config({"routes": {"a": values}}).routes["a"]

    assert route(upstream="litellm").llm is True
    assert route(upstream="https://x.services.ai.azure.com", llm=True).cache_methods == ("POST",)
    for bad in ({"llm": 1}, {"llm": True, "cache_methods": ["POST"]}):
        with pytest.raises(ConfigError):
            route(upstream="https://x", **bad)


# ---- LiteLLM ----


@pytest.fixture
def litellm_gate(start, llm, monkeypatch):
    monkeypatch.setenv("AZURE_AI_API_BASE", f"{llm.url}/openai/v1")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    with start(upstream="litellm") as gate:
        yield gate


def test_litellm_calls_foundry(litellm_gate, llm):
    client = openai_client(litellm_gate, key="khoa-foundry")

    def ask(stream):
        params = {"model": "azure_ai/mistral-large", "messages": ASK, "stream": stream}
        result = client.chat.completions.create(**params)
        if not stream:
            return result.choices[0].message.content
        return "".join(c.choices[0].delta.content or "" for c in result if c.choices)

    assert ask(False) == ask(False) == "trả lời 1"
    assert ask(True) == ask(True) == "trả lời 2"
    path, headers, body = llm.seen[0]
    assert path == "/openai/v1/chat/completions"
    assert b"khoa-foundry" in headers.get(b"api-key", b"") + headers.get(b"authorization", b"")
    assert json.loads(body)["model"] == "mistral-large"
    litellm_gate.edit(litellm_gate.last_log(4))
    assert ask(True) == ANSWER


def test_litellm_errors_and_forbidden_params(litellm_gate, llm):
    url = "/foundry/v1/chat/completions"
    body = {"model": "azure_ai/m", "messages": ASK}
    refused = litellm_gate.http.post(url, json={**body, "api_base": "http://evil"})
    assert refused.status_code == 400 and "api_base" in refused.text
    assert litellm_gate.http.get("/foundry/v1/models").status_code == 404
    assert llm.calls == 0
    llm.status = 429
    failed = litellm_gate.http.post(url, json=body, headers={"authorization": "Bearer k"})
    assert failed.status_code == 429 and "het tien" in failed.text
