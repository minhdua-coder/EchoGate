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
    ],
)
def test_bad_config_is_rejected(data):
    with pytest.raises(ConfigError):
        parse_config(data)
