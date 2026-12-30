from pathlib import Path

import pytest

from echogate.config import ConfigError, load_config, parse_config

OK = {"a": {"upstream": "https://example.com"}}


def test_example_config_loads():
    config = load_config(Path(__file__).parent.parent / "echogate.example.toml")
    assert config.routes["github"].upstream == "https://api.github.com"


@pytest.mark.parametrize(
    "data",
    [
        {},
        {"routes": {"a": {}}},
        {"routes": {"a": {"upstream": "example.com"}}},
        {"routes": {"a": {"upstream": "ftp://example.com"}}},
        {"routes": {"a": {"upstream": "https://u:p@example.com"}}},
        {"routes": {"a": {"upstream": "https://example.com?x=1"}}},
        {"routes": {"_echogate": {"upstream": "https://example.com"}}},
        {"routes": {"a": {"upstream": "https://example.com", "read_timeout": 0}}},
        {"routes": {"a": {"upstream": "https://example.com", "timeuot": 1}}},
        {"routes": OK, "log": {"mask": "password"}},
        {"routes": OK, "log": {"max_body_bytes": -1}},
        {"routes": OK, "log": {"pth": "x.db"}},
        {"routes": OK, "server": {"https_port": "8443"}},
        {"routes": OK, "server": {"https_port": 0}},
        {"routes": OK, "server": {"port": 8443, "https_port": 8443}},
        {"routes": OK, "server": {"https_port": 8443, "tls_key": ""}},
        {"routes": OK, "cache": {"ttl": 0}},
        {"routes": OK, "cache": {"enabled": "no"}},
        {"routes": OK, "cache": {"max_total_bytes": 1.5}},
        {"routes": OK, "cache": {"path": "./echogate.db"}},
        {"routes": {"a": {**OK["a"], "cache": "off"}}},
        {"routes": {"a": {**OK["a"], "cache_ttl": -1}}},
        {"routes": {"a": {**OK["a"], "cache_methods": "GET"}}},
        {"routes": {"a": {**OK["a"], "cache_methods": ["DELETE"]}}},
    ],
)
def test_bad_config_is_rejected(data):
    with pytest.raises(ConfigError):
        parse_config(data)
