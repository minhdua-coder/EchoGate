import json
import os
import shutil
import subprocess
import time

import pytest

from echogate.config import Route
from echogate.curl import PLACEHOLDER, NoCurl, build_curl, cmd_quote

UP = Route(name="up", upstream="https://api.example.com/v1/")


def make(route=UP, original=None, **changes):
    log = {
        "id": 7, "method": "POST", "path": "/up/a", "query": "", "error": None, "cache": "miss",
        "request_headers": [["host", "127.0.0.1:8080"], ["content-type", "application/json"]],
        "request_body": '{"a": 1}', "request_body_state": "full",
        "sent_url": None, "sent_headers": None, **changes,
    }  # fmt: skip
    return build_curl(log, route, original)


@pytest.mark.parametrize(
    "text, quoted",
    [
        ("a&b|c", '"a&b|c"'),
        ("C:\\x\\", '"C:\\x\\\\"'),
        ('{"a": "x&y"}', '^"{\\^"a\\^": \\^"x^&y\\^"}^"'),
        ('\\"', '^"\\\\\\^"^"'),
        ("%PATH%", '^"^%PATH^%^"'),
    ],
)
def test_cmd_quoting(text, quoted):
    assert cmd_quote(text) == quoted


def test_points_at_the_service_with_placeholders():
    made = make(
        query="q=1&api_key=***",
        request_headers=[
            ["host", "127.0.0.1:8080"],
            ["connection", "keep-alive"],
            ["content-length", "8"],
            ["accept-encoding", "gzip, br"],
            ["authorization", "***"],
            ["api-key", "***"],
        ],
    )
    assert made["bash"]["command"].split(" \\\n  ") == [
        "curl 'https://api.example.com/v1/a?q=1&api_key=***'",
        "--compressed",
        f"-H 'authorization: Bearer {PLACEHOLDER}'",
        f"-H 'api-key: {PLACEHOLDER}'",
        "-H content-type:",
        "--data-raw '{\"a\": 1}'",
    ]
    assert made["cmd"]["command"].startswith(
        'curl "https://api.example.com/v1/a?q=1&api_key=***" ^\n'
    )
    assert any("authorization, api-key" in note for note in made["notes"])
    assert any("địa chỉ" in note for note in made["notes"])


def test_llm_uses_the_unmasked_input():
    original = '{\n\t"n": 12345678901234567890, "hỏi": "password: hunter2 🎉 %PATH%\\n"}'
    made = make(original=original, request_body='{"hỏi": "password: ***"}')
    assert original in made["bash"]["command"]
    assert not made["notes"]
    line = made["cmd"]["command"].split("^\n")[-1]
    assert (
        line.isascii()
        and "%" not in line
        and "12345678901234567890" in line
        and "hunter2 \\ud83c\\udf89" in line
    )


def test_long_or_unprintable_body_goes_to_a_file():
    body = json.dumps({"a": "x" * 9000})
    made = make(request_body=body)
    assert made["cmd"]["file"] == {"name": "echogate-7.json", "text": body}
    assert '--data-binary "@%USERPROFILE%\\Downloads\\echogate-7.json"' in made["cmd"]["command"]
    assert made["bash"]["file"] is None and body in made["bash"]["command"]
    made = make(request_body="dòng 1\ndòng 2")
    assert made["cmd"]["file"]["text"] == "dòng 1\ndòng 2"
    for state in ("truncated", "binary", "encoded"):
        made = make(request_body="nửa vời", request_body_state=state)
        assert "nửa vời" not in made["bash"]["command"] and made["cmd"]["file"] is None
        assert any("không giữ đủ body" in note for note in made["notes"])


def test_methods_and_paths():
    empty = {"request_body": None, "request_body_state": "empty", "request_headers": []}
    assert make(**empty, method="GET", path="/up")["bash"]["command"] == (
        "curl https://api.example.com/v1"
    )
    bare = Route(name="up", upstream="https://x.vn")
    assert make(bare, **empty, method="GET", path="/up")["bash"]["command"] == "curl https://x.vn/"
    assert "--head" in make(**empty, method="HEAD")["bash"]["command"]
    assert "-X POST" in make(**empty)["bash"]["command"]
    assert "-X PUT" in make(method="PUT")["bash"]["command"]
    assert "--globoff" in make(query="ids[]=1")["bash"]["command"]


def test_nothing_to_copy():
    for route, error in ((None, "unknown_route"), (UP, "invalid_path")):
        with pytest.raises(NoCurl):
            make(route, error=error)


@pytest.mark.skipif(os.name == "nt" or not shutil.which("curl"), reason="cần bash và curl")
def test_copied_command_repeats_the_request(gate, upstream):
    body = '{"x": "it\'s $HOME `id` \\\\ đ"}'
    sent = gate.post(
        "/based/tìm?q=a%20b&ids[]=1",
        content=body.encode(),
        headers={"Content-Type": "application/json", "X-Tenant": 'a"b', "Accept-Encoding": "br"},
    ).json()
    deadline = time.monotonic() + 5
    while (response := gate.get("/_echogate/logs/1/curl")).status_code == 404:
        assert time.monotonic() < deadline
        time.sleep(0.02)
    command = response.raise_for_status().json()["bash"]["command"]
    assert upstream.url in command
    run = subprocess.run(
        ["bash", "-c", command.replace("curl ", "curl -s --noproxy 127.0.0.1 ", 1)],
        capture_output=True, check=True, timeout=10,
    )  # fmt: skip
    again = json.loads(run.stdout)

    def comparable(seen):
        skip = ("accept-encoding", "connection")
        return {**seen, "headers": sorted(h for h in seen["headers"] if h[0] not in skip)}

    assert comparable(again) == comparable(sent)


def test_missing_log_and_unknown_route(gate):
    assert gate.get("/_echogate/logs/9/curl").status_code == 404
    gate.get("/nope")
    time.sleep(0.3)
    assert gate.get("/_echogate/logs/1/curl").status_code == 409
