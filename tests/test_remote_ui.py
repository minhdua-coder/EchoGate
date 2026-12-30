from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from echogate.app import create_app
from echogate.config import ConfigError, parse_config

from .conftest import serve

PAGES = "https://minhdua-coder.github.io"
TYPED = {"Sec-Fetch-Site": "none", "Sec-Fetch-Dest": "document"}


@pytest.fixture
def key(gate):
    location = gate.get("/_echogate/ui", headers=TYPED).headers["location"]
    page, fragment = location.split("#")
    values = parse_qs(fragment)
    assert page == f"{PAGES}/EchoGate/"
    assert values["gate"] == [str(gate.base_url).rstrip("/")]
    return values["key"][0]


def test_page_with_key_can_read_and_switch(gate, key):
    headers = {"Origin": PAGES, "X-EchoGate-Key": key}
    response = gate.get("/_echogate/logs", headers=headers)
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == PAGES
    assert "origin" in response.headers["vary"].lower()
    response = gate.put("/_echogate/cache", json={"enabled": False}, headers=headers)
    assert response.json()["enabled"] is False
    # Lỗi cũng phải đọc được, để giao diện báo đúng lý do.
    response = gate.get("/_echogate/logs/99", headers=headers)
    assert (response.status_code, response.headers["access-control-allow-origin"]) == (404, PAGES)


@pytest.mark.parametrize("wrong", [{}, {"X-EchoGate-Key": "x"}, {"X-EchoGate-Key": "é".encode()}])
def test_other_page_of_same_account_is_refused(gate, wrong):
    headers = {"Origin": PAGES, **wrong}
    assert gate.get("/_echogate/logs", headers=headers).status_code == 401
    response = gate.put("/_echogate/cache", json={"enabled": False}, headers=headers)
    assert response.status_code == 401
    assert gate.get("/_echogate/cache").json()["enabled"] is True


def test_other_origins_get_no_cors(gate, key):
    for origin in ("https://evil.example", f"{PAGES}.evil.example", "null", "http://" + PAGES[8:]):
        headers = {"Origin": origin, "X-EchoGate-Key": key}
        response = gate.get("/_echogate/logs", headers=headers)
        assert "access-control-allow-origin" not in response.headers
        preflight = gate.options(
            "/_echogate/cache", headers={**headers, "Access-Control-Request-Method": "PUT"}
        )
        assert "access-control-allow-origin" not in preflight.headers


def test_preflight(gate):
    response = gate.options(
        "/_echogate/cache/up",
        headers={
            "Origin": PAGES,
            "Access-Control-Request-Method": "PUT",
            "Access-Control-Request-Headers": "content-type,x-echogate-key",
        },
    )
    assert response.status_code == 204
    assert response.headers["access-control-allow-origin"] == PAGES
    assert "x-echogate-key" in response.headers["access-control-allow-headers"]


def test_forwarded_routes_are_untouched(gate):
    response = gate.get("/up/x", headers={"Origin": PAGES})
    assert response.status_code == 200
    assert "access-control-allow-origin" not in response.headers


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Dest": "document"},
        {"Sec-Fetch-Site": "same-site", "Sec-Fetch-Dest": "document"},
        {"Sec-Fetch-Site": "none", "Sec-Fetch-Dest": "iframe"},
    ],
)
def test_other_sites_cannot_obtain_the_key(gate, headers):
    response = gate.get("/_echogate/ui", headers=headers)
    assert response.headers["location"] == "/_echogate/"


def test_key_is_only_handed_out_on_loopback(gate, key):
    response = gate.get("/_echogate/ui", headers={**TYPED, "Host": "192.168.1.5:8080"})
    assert response.status_code == 403
    response = gate.get("/_echogate/ui", headers={**TYPED, "Host": "localhost:8080"})
    fragment = parse_qs(urlsplit(response.headers["location"]).fragment)
    assert fragment == {"gate": ["http://localhost:8080"], "key": [key]}
    assert response.headers["cross-origin-opener-policy"] == "same-origin"


def test_turned_off(upstream, tmp_path):
    config = parse_config(
        {
            "server": {"ui_url": ""},
            "log": {"path": str(tmp_path / "log.db")},
            "cache": {"path": str(tmp_path / "cache.db")},
            "routes": {"up": {"upstream": upstream.url}},
        }
    )
    with serve(create_app(config)) as url, httpx.Client(base_url=url, trust_env=False) as client:
        assert client.get("/_echogate/ui", headers=TYPED).status_code == 404
        response = client.get("/_echogate/cache", headers={"Origin": PAGES})
        assert "access-control-allow-origin" not in response.headers
        assert client.get("/_echogate/").status_code == 200


@pytest.mark.parametrize(
    "url", ["http://example.com/", "example.com", "https://a.b/?q=1", "https://a.b/#x", 1, "ftp://a"]
)
def test_bad_ui_url(url):
    with pytest.raises(ConfigError, match="ui_url"):
        parse_config({"server": {"ui_url": url}, "routes": {"a": {"upstream": "http://a"}}})
