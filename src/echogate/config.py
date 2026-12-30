"""Đọc và kiểm tra cấu hình TOML."""

import importlib.util
import math
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

# "_" ở đầu dành riêng cho các đường dẫn nội bộ như /_echogate/health.
_ROUTE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")


# upstream = "litellm" được gọi ngay trong cổng, không qua mạng. Tên miền .invalid không bao giờ có
# thật (RFC 2606), nên lỡ không được chặn lại thì cũng không gửi nhầm đi đâu.
LITELLM_URL = "http://litellm.invalid"

# File trên Blob ít khi đổi và tải lại thì chậm, nên giữ lâu hơn hẳn HTTP thường.
AZURE_BLOB_TTL = 30 * 24 * 3600.0

DEFAULT_TLS_CERT = "certs/echogate.crt"
DEFAULT_TLS_KEY = "certs/echogate.key"

DEFAULT_UI_URL = "https://minhdua-coder.github.io/EchoGate/"


class ConfigError(ValueError):
    pass


def _is_positive(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and 0 < value < math.inf


@dataclass(frozen=True)
class Route:
    name: str
    upstream: str
    connect_timeout: float = 10.0
    read_timeout: float = 300.0
    cache: bool = True
    cache_ttl: float | None = None  # None: theo [cache] ttl
    cache_methods: tuple[str, ...] | None = None  # None: GET, hoặc lời gọi sinh nội dung nếu là LLM
    llm: bool = False
    azure_blob: bool = False

    def __post_init__(self) -> None:
        if not _ROUTE_NAME.fullmatch(self.name):
            raise ConfigError(f"tên route không hợp lệ: {self.name!r}")
        if not isinstance(self.upstream, str):
            raise ConfigError(f"route {self.name}: upstream phải là chuỗi")
        if not isinstance(self.llm, bool):
            raise ConfigError(f"route {self.name}: llm phải là true hoặc false")
        if not isinstance(self.azure_blob, bool):
            raise ConfigError(f"route {self.name}: azure_blob phải là true hoặc false")
        if self.azure_blob:
            if self.llm or self.upstream == "litellm":
                raise ConfigError(f"route {self.name}: chỉ chọn một trong azure_blob và llm")
            if self.cache_methods is not None:
                raise ConfigError(f"route {self.name}: azure_blob không dùng cache_methods")
            if self.cache_ttl is None:
                object.__setattr__(self, "cache_ttl", AZURE_BLOB_TTL)
        if self.upstream == "litellm":
            if importlib.util.find_spec("litellm") is None:
                raise ConfigError(
                    f'route {self.name}: chưa cài LiteLLM, hãy chạy: pip install "litellm<2"'
                )
            object.__setattr__(self, "upstream", LITELLM_URL)
            object.__setattr__(self, "llm", True)
        url = urlsplit(self.upstream)
        if url.scheme not in ("http", "https") or not url.hostname:
            raise ConfigError(f"route {self.name}: upstream phải là URL http(s) đầy đủ")
        if url.query or url.fragment or url.username is not None:
            raise ConfigError(
                f"route {self.name}: upstream không được chứa query, fragment hay tài khoản"
            )
        for key in ("connect_timeout", "read_timeout"):
            value = getattr(self, key)
            if not _is_positive(value):
                raise ConfigError(f"route {self.name}: {key} phải là số dương")
        if not isinstance(self.cache, bool):
            raise ConfigError(f"route {self.name}: cache phải là true hoặc false")
        if self.cache_ttl is not None and not _is_positive(self.cache_ttl):
            raise ConfigError(f"route {self.name}: cache_ttl phải là số dương")
        if self.llm and self.cache_methods is not None:
            raise ConfigError(f"route {self.name}: route LLM không dùng cache_methods")
        methods = self.cache_methods
        if methods is None:
            methods = ("POST",) if self.llm else ("GET",)
        if not isinstance(methods, (list, tuple)) or not all(m in ("GET", "POST") for m in methods):
            raise ConfigError(f'route {self.name}: cache_methods chỉ nhận "GET" và "POST"')
        object.__setattr__(self, "cache_methods", tuple(methods))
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
class CacheConfig:
    enabled: bool = True
    path: str = "echogate-cache.db"
    ttl: float = 300.0
    max_entry_bytes: int = 2 * 1024 * 1024
    max_total_bytes: int = 256 * 1024 * 1024
    files_path: str = "echogate-files"  # thư mục chứa file tải từ Azure Blob
    files_max_total_bytes: int = 10 * 1024 * 1024 * 1024

    def __post_init__(self) -> None:
        if not isinstance(self.enabled, bool):
            raise ConfigError("[cache]: enabled phải là true hoặc false")
        if not isinstance(self.path, str) or not self.path:
            raise ConfigError("[cache]: path phải là đường dẫn file")
        if not isinstance(self.files_path, str) or not self.files_path:
            raise ConfigError("[cache]: files_path phải là đường dẫn thư mục")
        if not _is_positive(self.ttl):
            raise ConfigError("[cache]: ttl phải là số dương")
        for key in ("max_entry_bytes", "max_total_bytes", "files_max_total_bytes"):
            value = getattr(self, key)
            if not isinstance(value, int) or not _is_positive(value):
                raise ConfigError(f"[cache]: {key} phải là số nguyên dương")


@dataclass(frozen=True)
class Config:
    routes: dict[str, Route] = field(default_factory=dict)
    log: LogConfig = LogConfig()
    cache: CacheConfig = CacheConfig()
    host: str = "127.0.0.1"
    port: int = 8080
    https_port: int | None = None  # None: chỉ nghe HTTP
    tls_cert: str = DEFAULT_TLS_CERT
    tls_key: str = DEFAULT_TLS_KEY
    ui_url: str = DEFAULT_UI_URL  # "": chỉ dùng trang web nằm trong cổng

    def __post_init__(self) -> None:
        port = self.https_port
        if port is not None and (type(port) is not int or not 0 < port < 65536):
            raise ConfigError("[server]: https_port phải là số từ 1 tới 65535")
        if port == self.port:
            raise ConfigError("[server]: https_port phải khác port")
        for key in ("tls_cert", "tls_key"):
            if not isinstance(getattr(self, key), str) or not getattr(self, key):
                raise ConfigError(f"[server]: {key} phải là đường dẫn file")
        _check_ui_url(self.ui_url)


def _check_ui_url(value: object) -> None:
    if value == "":
        return
    url = urlsplit(value) if isinstance(value, str) else None
    # http chỉ dành cho lúc sửa giao diện ngay trên máy.
    local = url is not None and url.hostname in ("127.0.0.1", "localhost")
    if (
        url is None
        or not url.hostname
        or not (url.scheme == "https" or (url.scheme == "http" and local))
        or url.query
        or url.fragment
        or url.username is not None
    ):
        raise ConfigError('[server]: ui_url phải là địa chỉ https:// của giao diện, hoặc ""')


_ROUTE_KEYS = {
    "upstream", "connect_timeout", "read_timeout", "cache", "cache_ttl", "cache_methods", "llm",
    "azure_blob",
}  # fmt: skip


def _reject_unknown(where: str, given: dict, allowed: set[str]) -> None:
    if unknown := sorted(set(given) - allowed):
        raise ConfigError(f"{where}: khoá không được hỗ trợ: {', '.join(unknown)}")


def parse_config(data: dict) -> Config:
    _reject_unknown("cấu hình", data, {"server", "log", "cache", "routes"})
    server = data.get("server", {})
    _reject_unknown(
        "[server]", server, {"host", "port", "https_port", "tls_cert", "tls_key", "ui_url"}
    )
    log = data.get("log", {})
    _reject_unknown("[log]", log, {"enabled", "path", "max_body_bytes", "mask"})
    cache = data.get("cache", {})
    _reject_unknown(
        "[cache]",
        cache,
        {
            "enabled",
            "path",
            "ttl",
            "max_entry_bytes",
            "max_total_bytes",
            "files_path",
            "files_max_total_bytes",
        },
    )
    routes = {}
    for name, values in data.get("routes", {}).items():
        if not isinstance(values, dict) or "upstream" not in values:
            raise ConfigError(f"route {name}: thiếu upstream")
        _reject_unknown(f"route {name}", values, _ROUTE_KEYS)
        routes[name] = Route(name=name, **values)
    if not routes:
        raise ConfigError("cần ít nhất một [routes.<tên>]")
    log_config, cache_config = LogConfig(**log), CacheConfig(**cache)
    if Path(log_config.path).resolve() == Path(cache_config.path).resolve():
        raise ConfigError("[cache]: path phải khác file log")
    return Config(routes=routes, log=log_config, cache=cache_config, **server)


def load_config(path: str | Path) -> Config:
    with open(path, "rb") as file:
        return parse_config(tomllib.load(file))
