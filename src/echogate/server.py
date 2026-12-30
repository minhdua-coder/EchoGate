"""Nghe HTTP và HTTPS cùng lúc trong một tiến trình, chung log và cache."""

import asyncio
import logging
import ssl

import uvicorn

logger = logging.getLogger("echogate")


class GateServer(uvicorn.Server):
    """uvicorn chỉ nghe một địa chỉ. Lớp này mở thêm một cổng HTTPS cho cùng ứng dụng."""

    def __init__(
        self,
        config: uvicorn.Config,
        https_port: int | None = None,
        tls: ssl.SSLContext | None = None,
    ) -> None:
        super().__init__(config)
        self._https_port, self._tls = https_port, tls
        self.failed = False

    async def startup(self, sockets=None) -> None:
        await super().startup(sockets=sockets)
        if self._https_port is None or not self.started:
            return
        config = self.config

        def protocol() -> asyncio.Protocol:
            return config.http_protocol_class(
                config=config, server_state=self.server_state, app_state=self.lifespan.state
            )

        try:
            server = await asyncio.get_running_loop().create_server(
                protocol, config.host, self._https_port, ssl=self._tls, backlog=config.backlog
            )
        except OSError as exc:
            logger.error("không mở được cổng HTTPS %s: %s", self._https_port, exc)
            self.failed = self.should_exit = True
            return
        # uvicorn tự đóng mọi server trong danh sách này khi dừng.
        self.servers.append(server)
        host = f"[{config.host}]" if ":" in config.host else config.host
        logger.info("HTTPS đang chạy ở https://%s:%d", host, server.sockets[0].getsockname()[1])
