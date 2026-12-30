"""Chạy `python -m echogate` thật với chứng chỉ do echogate.certs tạo."""

import os
import signal
import socket
import ssl
import subprocess
import sys
import time
from contextlib import contextmanager

import httpx
import pytest

from echogate.headers import response_headers


def free_port():
    with socket.create_server(("127.0.0.1", 0)) as sock:
        return sock.getsockname()[1]


def run(folder, *args):
    return subprocess.run(
        [sys.executable, "-m", *args], cwd=folder, capture_output=True, text=True, timeout=30
    )


@pytest.fixture
def ports():
    return free_port(), free_port()


@pytest.fixture
def folder(tmp_path, upstream, ports):
    (tmp_path / "echogate.toml").write_text(
        f'[server]\nport = {ports[0]}\nhttps_port = {ports[1]}\n'
        f'[routes.up]\nupstream = "{upstream.url}"\n'
    )
    return tmp_path


@pytest.fixture
def certs(folder):
    result = run(folder, "echogate.certs")
    assert result.returncode == 0, result.stderr
    return folder / "certs"


@contextmanager
def gate(folder, port):
    process = subprocess.Popen([sys.executable, "-m", "echogate"], cwd=folder)
    try:
        for _ in range(200):
            try:
                httpx.get(f"http://127.0.0.1:{port}/_echogate/health", trust_env=False)
                break
            except httpx.TransportError:
                assert process.poll() is None
                time.sleep(0.05)
        yield process
    finally:
        process.kill()
        process.wait()


def test_http_and_https_share_one_gate(folder, certs, ports, upstream):
    trust = ssl.create_default_context(cafile=certs / "echogate-ca.crt")
    trust.verify_flags |= ssl.VERIFY_X509_STRICT  # Python 3.13 trở lên bật sẵn.
    with gate(folder, ports[0]) as process:
        with httpx.Client(verify=trust, trust_env=False) as client:
            plain = client.get(f"http://127.0.0.1:{ports[0]}/up/x")
            assert plain.headers["x-echogate-cache"] == "miss"
            for host in ("127.0.0.1", "localhost"):
                base = f"https://{host}:{ports[1]}"
                assert client.get(f"{base}/up/x").headers["x-echogate-cache"] == "hit"
                assert client.get(f"{base}/_echogate/").status_code == 200
                assert client.get(f"{base}/_echogate/logs").json()["items"]
            body = b"x" * 3_000_000
            assert client.post(f"{base}/up/big", content=body).json()["body"] == body.decode()
            evil = client.get(f"{base}/_echogate/logs", headers={"Host": "evil.example"})
            assert evil.status_code == 403
            with client.stream("GET", f"{base}/up/stream") as response:
                chunks = response.iter_raw()
                assert next(chunks) == b"data: 1\n\n"  # Tới trước khi upstream gửi xong.
                upstream.release.set()
                assert b"".join(chunks) == b"data: 2\n\n"
        with pytest.raises(httpx.ConnectError):
            httpx.get(f"{base}/up/x", trust_env=False)  # Chưa tin CA thì không kết nối.
        process.send_signal(signal.SIGINT)
        assert process.wait(10) == 0


def test_certificate_is_kept_until_it_no_longer_fits(folder, certs):
    before = (certs / "echogate.crt").read_bytes()
    if os.name == "posix":
        assert (certs / "echogate.key").stat().st_mode & 0o077 == 0
    assert run(folder, "echogate.certs").returncode == 0
    assert (certs / "echogate.crt").read_bytes() == before
    assert run(folder, "echogate.certs", "192.168.1.5").returncode == 0
    assert (certs / "echogate.crt").read_bytes() != before
    assert sorted(p.name for p in certs.iterdir()) == [
        "echogate-ca.crt", "echogate.crt", "echogate.key",
    ]  # fmt: skip


def test_missing_certificate_is_explained(folder):
    result = run(folder, "echogate")
    assert result.returncode == 2
    assert "https.bat" in result.stderr


def test_busy_https_port_stops_the_gate(folder, certs, ports):
    with socket.create_server(("127.0.0.1", ports[1])):
        result = run(folder, "echogate")
    assert result.returncode == 1
    assert str(ports[1]) in result.stderr


def test_upstream_cannot_pin_the_gate_to_https():
    headers = [
        (b"Strict-Transport-Security", b"max-age=31536000"),
        (b"Alt-Svc", b'h3=":443"'),
        (b"X-Kept", b"1"),
    ]
    assert response_headers(
        headers, status=200, request_url="https://a/x", upstream="https://a", route="a"
    ) == [(b"x-kept", b"1")]
