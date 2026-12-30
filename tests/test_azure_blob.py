"""Azure giả, đếm số lượt gọi. SDK .NET thật đã được thử tay với Azurite."""

import asyncio
import json
import sqlite3
import time
from contextlib import closing, contextmanager

import httpx
import pytest

from echogate.app import create_app
from echogate.config import ConfigError, parse_config
from echogate.masking import Masker

from .conftest import serve

SAS = "sv=2024-11-04&ss=b&srt=sco&sp=rl&se=2030-01-01T00:00:00Z&spr=https&sig=CHUKYGIA%2Bx%3D"
NEW_SAS = SAS.replace("2030", "2031").replace("CHUKYGIA", "CHUKYMOI")


class FakeAzure:
    def __init__(self):
        self.blobs = {"/docs/a.bin": b"0123456789"}
        self.calls = []
        self.version = 1
        self.cut = False
        self.hold = None

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return
        data, more = b"", True
        while more:
            message = await receive()
            data += message.get("body", b"")
            more = message.get("more_body", False)
        method, path = scope["method"], scope["path"]
        headers = {n.decode(): v.decode() for n, v in scope["headers"]}
        self.calls.append((method, path, scope["query_string"].decode()))
        etag, status, body = f'"{self.version}"', 200, self.blobs.get(path, b"")
        if method == "PUT":
            self.blobs[path], status, body = data, 201, b""
            self.version += 1
        elif method == "DELETE":
            self.blobs = {p: b for p, b in self.blobs.items() if not p.startswith(path)}
            status = 202
        elif path not in self.blobs:
            status = 404
        elif headers.get("if-match", etag) != etag:
            status, body = 412, b""
        elif requested := headers.get("x-ms-range"):
            first, last = requested.removeprefix("bytes=").split("-")
            status, body = 206, body[int(first) : int(last) + 1]
        reply = [
            (b"content-length", b"%d" % len(body)),
            (b"etag", etag.encode()),
            (b"cache-control", b"no-cache"),
            (b"x-ms-client-request-id", headers.get("x-ms-client-request-id", "").encode()),
        ]
        await send({"type": "http.response.start", "status": status, "headers": reply})
        half = len(body) // 2
        await send({"type": "http.response.body", "body": body[:half], "more_body": True})
        while self.hold and not self.hold.is_set():
            await asyncio.sleep(0.01)
        if not self.cut:
            await send({"type": "http.response.body", "body": body[half:]})


@pytest.fixture
def azure():
    app = FakeAzure()
    with serve(app) as url:
        app.url = url
        yield app


@pytest.fixture
def start(azure, tmp_path):
    @contextmanager
    def run(cache=None, **route):
        config = parse_config(
            {
                "log": {"path": str(tmp_path / "log.db")},
                "cache": {
                    "path": str(tmp_path / "cache.db"),
                    "files_path": str(tmp_path / "files"),
                    **(cache or {}),
                },
                "routes": {"blob": {"upstream": azure.url, "azure_blob": True, **route}},
            }
        )
        with serve(create_app(config)) as url:
            with httpx.Client(base_url=url, timeout=5, trust_env=False) as client:
                yield client

    return run


@pytest.fixture
def gate(start):
    with start() as client:
        yield client


def get(gate, path="/docs/a.bin", sas=SAS, **headers):
    names = {name.replace("_", "-"): value for name, value in headers.items()}
    return gate.get(f"/blob{path}?{sas}", headers=names)


def state(response):
    return response.headers.get("x-echogate-cache", "bypass")


def stored(tmp_path):
    return list((tmp_path / "files").glob("*.blob"))


def test_second_download_does_not_reach_azure(gate, azure):
    first = get(gate, x_ms_client_request_id="one")
    second = get(gate, x_ms_client_request_id="two", x_ms_date="other")
    assert (state(first), state(second), len(azure.calls)) == ("miss", "hit", 1)
    assert first.content == second.content == b"0123456789"
    assert second.headers["etag"] == first.headers["etag"]
    assert second.headers["x-ms-client-request-id"] == "two"  # SDK .NET kiểm tra.


def test_sas_reaches_azure_unchanged_and_renewing_it_keeps_the_files(gate, azure):
    get(gate)
    assert azure.calls == [("GET", "/docs/a.bin", SAS)]
    assert state(get(gate, sas=NEW_SAS)) == "hit"


def test_ranges_are_stored_separately(gate, azure):
    for expected in ("miss", "hit"):
        for span, part in (("0-3", b"0123"), ("4-9", b"456789")):
            response = get(gate, x_ms_range=f"bytes={span}")
            assert (response.status_code, response.content) == (206, part)
            assert state(response) == expected
    assert len(azure.calls) == 2


def test_files_survive_a_restart(start, azure):
    with start() as gate:
        get(gate)
    with start() as gate:
        assert state(get(gate)) == "hit"


def test_leftovers_are_cleaned_but_other_files_are_not(start, tmp_path):
    folder = tmp_path / "files"
    folder.mkdir()
    (folder / ("0" * 32 + ".blob")).write_bytes(b"half")
    (folder / "cua-toi.blob").write_bytes(b"x")
    with start():
        assert [file.name for file in stored(tmp_path)] == ["cua-toi.blob"]


@pytest.mark.parametrize("path", ["/docs/a.bin", "/docs"])
@pytest.mark.parametrize("method", ["PUT", "DELETE"])
def test_writing_through_the_gate_drops_the_old_copy(gate, tmp_path, method, path):
    get(gate)
    gate.request(method, f"/blob{path}?{SAS}", content=b"new")
    assert not stored(tmp_path)
    assert state(get(gate)) == "miss"


def test_write_during_a_download_is_not_overwritten_by_the_old_copy(gate, azure, tmp_path):
    azure.hold = asyncio.Event()
    with gate.stream("GET", f"/blob/docs/a.bin?{SAS}") as response:
        parts = response.iter_raw()
        next(parts)
        done = azure.hold
        azure.hold = None
        gate.put(f"/blob/docs/a.bin?{SAS}", content=b"new")
        done.set()
        for _ in parts:
            pass
    assert not stored(tmp_path)
    assert get(gate).content == b"new"


def test_changed_file_does_not_stay_stuck_on_old_parts(gate, azure):
    etag = get(gate, x_ms_range="bytes=0-3").headers["etag"]
    azure.version += 1
    assert get(gate, x_ms_range="bytes=4-9", if_match=etag).status_code == 412
    assert state(get(gate, x_ms_range="bytes=0-3")) == "miss"


def test_only_downloads_are_stored(gate, azure):
    for query in ("comp=list&restype=container", "comp=tags"):
        for _ in range(2):
            assert state(gate.get(f"/blob/docs/a.bin?{query}&{SAS}")) == "bypass"
    assert state(gate.head(f"/blob/docs/a.bin?{SAS}")) == "bypass"
    assert [state(get(gate, "/docs/missing")) for _ in range(2)] == ["miss", "miss"]


def test_cut_download_is_not_stored(gate, azure, tmp_path):
    azure.cut = True
    with pytest.raises(httpx.RemoteProtocolError):
        get(gate)
    deadline = time.time() + 5
    while stored(tmp_path) and time.time() < deadline:
        time.sleep(0.01)
    assert not stored(tmp_path)


def test_full_store_drops_the_least_recently_used(start, azure, tmp_path):
    azure.blobs |= {"/docs/b.bin": b"b" * 10, "/docs/big.bin": b"c" * 30}
    with start({"files_max_total_bytes": 25}) as gate:
        get(gate, "/docs/a.bin"), get(gate, "/docs/b.bin"), get(gate, "/docs/a.bin")
        azure.blobs["/docs/c.bin"] = b"c" * 10
        get(gate, "/docs/c.bin")
        assert state(get(gate, "/docs/a.bin")) == "hit"
        assert state(get(gate, "/docs/b.bin")) == "miss"
        assert [state(get(gate, "/docs/big.bin")) for _ in range(2)] == ["miss", "miss"]
        assert len(stored(tmp_path)) == 2


def test_expired_file_is_downloaded_again(start, azure):
    with start(cache_ttl=0.3) as gate:
        get(gate)
        time.sleep(0.4)
        assert state(get(gate)) == "miss"


def test_missing_file_on_disk_falls_back_to_azure(gate, tmp_path):
    get(gate)
    stored(tmp_path)[0].unlink()
    assert (state(get(gate)), get(gate).content) == ("miss", b"0123456789")


def test_stats_clear_and_switch(gate, azure, tmp_path):
    get(gate)
    stats = gate.get("/_echogate/cache").json()
    assert (stats["entries"], stats["bytes"]) == (1, 10)
    assert gate.delete("/_echogate/cache").json()["deleted"] == 1
    assert not stored(tmp_path)
    gate.put("/_echogate/cache/blob", json={"enabled": False})
    assert [state(get(gate)) for _ in range(2)] == ["bypass", "bypass"]


def test_signature_never_reaches_the_log(start, tmp_path):
    link = f"https://x.blob.core.windows.net/docs/a?{SAS}"
    with start() as gate:
        get(gate)
        gate.put(f"/blob/docs/b?{SAS}", headers={"x-ms-copy-source": link}, content=link)
        for _ in range(100):
            logs = gate.get("/_echogate/logs").json()
            if "/docs/b" in json.dumps(logs):
                break
            time.sleep(0.02)
        logs = gate.get("/_echogate/logs").json()
        assert "CHUKY" not in json.dumps(logs)
    with closing(sqlite3.connect(tmp_path / "log.db")) as db:
        rows = db.execute("SELECT * FROM exchanges").fetchall()
    assert len(rows) == 2
    assert "CHUKY" not in repr(rows)
    assert "sig=***" in repr(rows)


def test_connection_string_is_masked():
    text = Masker().text(f"BlobEndpoint=https://x/;SharedAccessSignature={SAS}")
    assert "CHUKY" not in text
    text = Masker().text("AccountName=x;AccountKey=CHUKYGIA==;EndpointSuffix=y")
    assert "CHUKY" not in text


@pytest.mark.parametrize(
    "extra", [{"azure_blob": "yes"}, {"llm": True}, {"cache_methods": ["GET"]}], ids=str
)
def test_bad_route_is_rejected(extra):
    route = {"upstream": "https://x.blob.core.windows.net", "azure_blob": True, **extra}
    with pytest.raises(ConfigError):
        parse_config({"routes": {"blob": route}})
