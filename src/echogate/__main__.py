import argparse
import logging
import tomllib

import uvicorn

from .app import create_app
from .config import ConfigError, load_config


def main() -> None:
    parser = argparse.ArgumentParser(prog="echogate")
    parser.add_argument("-c", "--config", default="echogate.toml", help="file cấu hình TOML")
    args = parser.parse_args()
    try:
        config = load_config(args.config)
    except (OSError, tomllib.TOMLDecodeError, ConfigError) as exc:
        parser.error(f"không đọc được cấu hình {args.config}: {exc}")

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    # httpx và access log của uvicorn ghi cả query string, có thể lộ token.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    uvicorn.run(
        create_app(config),
        host=config.host,
        port=config.port,
        access_log=False,
        server_header=False,
        date_header=False,
    )


if __name__ == "__main__":
    main()
