import json
import time

import pytest

from echogate.masking import Masker

masker = Masker(["cccd"])


@pytest.mark.parametrize(
    "name",
    ["password", "newPassword", "X-Api-Key", "access_token", "id-token", "client_secret",
     "Authorization", "Proxy-Authorization", "Set-Cookie", "CCCD"],
)  # fmt: skip
def test_sensitive_names(name):
    assert masker.is_sensitive(name)


@pytest.mark.parametrize(
    "name", ["max_tokens", "total_tokens", "token_type", "author", "key", "user", "content-type"]
)
def test_ordinary_names(name):
    assert not masker.is_sensitive(name)


@pytest.mark.parametrize(
    "text, content_type",
    [
        ('{"a": [{"password": "LEAK"}], "secret": {"x": "LEAK"}, "token": 1}', "application/json"),
        ('{"arguments": "{\\"password\\": \\"LEAK\\"}"}', "application/json"),
        ('{"headers": [["cookie", "LEAK"], {"name": "X-Api-Key", "value": "LEAK"}]}',
         "application/json"),
        # Bị cắt cụt nên không parse được.
        ('{"user": "an", "password": "LEAK', "application/json"),
        ('{"password": "a\\"LEAK", "x": ', "application/json"),
        ('{"credentials": {"user": "LEAK", "x": [', "application/json"),
        ('{"password":\n  "LEAK",\n "x": ', "application/json"),
        ('{"args": "{\\"password\\": \\"a\\\\\\"LEAK\\"}", "x": ', "application/json"),
        ('data: {"token": "LEAK"}\n\ndata: [DONE]\n\n', "text/event-stream"),
        ('{"token": "LEAK"}\n{"token": "LEAK"}\n', "application/x-ndjson"),
        ("user=an&pass%77ord=LEAK&x=1", "application/x-www-form-urlencoded"),
        ("next=https%3A%2F%2Fa.vn%3Ftoken%3DLEAK", "application/x-www-form-urlencoded"),
        ('--b\r\nContent-Disposition: form-data; name="password"\r\n\r\nLE LEAK\r\n--b--',
         "multipart/form-data; boundary=b"),
        ("<a><Password>LEAK</Password></a>", "text/xml"),
        ("Authorization: Basic LEAK\nhost: x", "text/plain"),
        ("url=https://a.vn?x=1&token=LEAK", "text/plain"),
        ("postgres://an:LEAK@db/x", "text/plain"),
        ("dùng Bearer LEAK.LEAK-LEAK nhé", "text/plain"),
        ("khoá là sk-proj-LEAKLEAKLEAKLEAK", "text/plain"),
    ],
)  # fmt: skip
def test_body_is_masked(text, content_type):
    masked = masker.body(text, content_type)
    assert "LEAK" not in masked
    assert "***" in masked


def test_harmless_json_is_kept():
    data = {"model": "m", "max_tokens": 5, "has_password": True, "messages": ["Xin chào: bạn"]}
    assert json.loads(masker.body(json.dumps(data), "application/json")) == data


@pytest.mark.parametrize(
    "unit", ["a", "a=", "a:b ", '"a":', "\\", '\\"', "<a", "://a:", "eyJ", 'name="a"\n', "[", " ",
             '{"password":"', "-----BEGIN PRIVATE KEY-----", "sk-", "\t=", "1"]
)  # fmt: skip
def test_hostile_text_is_not_slow(unit):
    text = unit * (256 * 1024 // len(unit))
    started = time.perf_counter()
    masker.body(text, "multipart/form-data")
    assert time.perf_counter() - started < 3
