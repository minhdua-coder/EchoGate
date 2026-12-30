import argparse
import logging
import ssl
import sys
import tomllib

import uvicorn

from .app import create_app
from .config import Config, ConfigError, load_config
from .server import GateServer


def tls_context(config: Config) -> ssl.SSLContext | None:
    if config.https_port is None:
        return None
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    try:
        context.load_cert_chain(config.tls_cert, config.tls_key)
    except FileNotFoundError:
        raise ConfigError(
            f"thiếu {config.tls_cert} hoặc {config.tls_key}, hãy chạy https.bat"
            " (hoặc python -m echogate.certs) để tạo chứng chỉ"
        ) from None
    except OSError as exc:
        raise ConfigError(f"không dùng được chứng chỉ {config.tls_cert}: {exc}") from None
    return context


def main() -> None:
    parser = argparse.ArgumentParser(prog="echogate")
    parser.add_argument("-c", "--config", default="echogate.toml", help="file cấu hình TOML")
    args = parser.parse_args()
    try:
        config = load_config(args.config)
        tls = tls_context(config)
    except (OSError, tomllib.TOMLDecodeError, ConfigError) as exc:
        parser.error(f"không đọc được cấu hình {args.config}: {exc}")

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    # httpx và access log của uvicorn ghi cả query string, có thể lộ token.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    settings = uvicorn.Config(
        create_app(config),
        host=config.host,
        port=config.port,
        access_log=False,
        server_header=False,
        date_header=False,
    )
    if config.ui_url:
        logging.info("Giao diện: http://127.0.0.1:%d/_echogate/ui", config.port)
    server = GateServer(settings, config.https_port, tls)
    try:
        server.run()
    except KeyboardInterrupt:
        pass  # uvicorn đã dừng êm rồi mới báo lại Ctrl+C.
    if server.failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
