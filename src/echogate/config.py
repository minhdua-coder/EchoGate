"""Đọc và kiểm tra cấu hình TOML."""

import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

# "_" ở đầu dành riêng cho các đường dẫn nội bộ như /_echogate/health.
_ROUTE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Route:
    name: str
    upstream: str
    connect_timeout: float = 10.0
    read_timeout: float = 300.0

    def __post_init__(self) -> None:
        if not _ROUTE_NAME.fullmatch(self.name):
            raise ConfigError(f"tên route không hợp lệ: {self.name!r}")
        if not isinstance(self.upstream, str):
            raise ConfigError(f"route {self.name}: upstream phải là chuỗi")
        url = urlsplit(self.upstream)
        if url.scheme not in ("http", "https") or not url.hostname:
            raise ConfigError(f"route {self.name}: upstream phải là URL http(s) đầy đủ")
        if url.query or url.fragment or url.username is not None:
            raise ConfigError(
                f"route {self.name}: upstream không được chứa query, fragment hay tài khoản"
            )
        for key in ("connect_timeout", "read_timeout"):
            value = getattr(self, key)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
                raise ConfigError(f"route {self.name}: {key} phải là số dương")
        object.__setattr__(self, "upstream", self.upstream.rstrip("/"))


@dataclass(frozen=True)
class LogConfig:
    enabled: bool = True
    path: str = "echogate.db"
    max_body_bytes: int = 256 * 1024
    mask: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.enabled, bool):
            raise ConfigError("[log]: enabled phải là true hoặc false")
        if not isinstance(self.path, str) or not self.path:
            raise ConfigError("[log]: path phải là đường dẫn file")
        size = self.max_body_bytes
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise ConfigError("[log]: max_body_bytes phải là số nguyên không âm")
        if not isinstance(self.mask, (list, tuple)) or not all(
            isinstance(name, str) and name for name in self.mask
        ):
            raise ConfigError("[log]: mask phải là danh sách tên trường")
        object.__setattr__(self, "mask", tuple(self.mask))


@dataclass(frozen=True)
class Config:
    routes: dict[str, Route] = field(default_factory=dict)
    log: LogConfig = LogConfig()
    host: str = "127.0.0.1"
    port: int = 8080


def _reject_unknown(where: str, given: dict, allowed: set[str]) -> None:
    if unknown := sorted(set(given) - allowed):
        raise ConfigError(f"{where}: khoá không được hỗ trợ: {', '.join(unknown)}")


def parse_config(data: dict) -> Config:
    _reject_unknown("cấu hình", data, {"server", "log", "routes"})
    server = data.get("server", {})
    _reject_unknown("[server]", server, {"host", "port"})
    log = data.get("log", {})
    _reject_unknown("[log]", log, {"enabled", "path", "max_body_bytes", "mask"})
    routes = {}
    for name, values in data.get("routes", {}).items():
        if not isinstance(values, dict) or "upstream" not in values:
            raise ConfigError(f"route {name}: thiếu upstream")
        _reject_unknown(f"route {name}", values, {"upstream", "connect_timeout", "read_timeout"})
        routes[name] = Route(name=name, **values)
    if not routes:
        raise ConfigError("cần ít nhất một [routes.<tên>]")
    return Config(routes=routes, log=LogConfig(**log), **server)


def load_config(path: str | Path) -> Config:
    with open(path, "rb") as file:
        return parse_config(tomllib.load(file))
