import os
import socket
from time import monotonic

from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.exceptions import TelegramNetworkError
from aiohttp import ClientTimeout
from aiohttp_socks import ProxyConnectionError, ProxyError, ProxyTimeoutError

from tg.monitoring import NetworkStats, RequestStats, connection_trace, current_request
from tg.transport import request, request_timeout


class BotSession(AiohttpSession):
    def __init__(self):
        options = {}
        if base := os.getenv("BOT_API_BASE"):
            options["api"] = TelegramAPIServer.from_base(base)
        super().__init__(proxy=os.getenv("BOT_PROXY") or None, **options)
        self._connector_init.update(family=socket.AF_INET, limit=3,
                                    limit_per_host=3, keepalive_timeout=300)
        self.trace = connection_trace()
        self.stats = NetworkStats()

    async def create_session(self):
        session = await super().create_session()
        if self.trace not in session.trace_configs:
            session.trace_configs.append(self.trace)
        return session

    async def make_request(self, bot, method, timeout=None):
        async def send(retry=False):
            total = request_timeout(method, retry)
            if timeout is not None:
                total = min(total, timeout)
            limits = ClientTimeout(total=total, sock_connect=5)
            return await self._send(bot, method, limits)

        return await request(method, send)

    async def _send(self, bot, method, limits):
        stats = RequestStats()
        token = current_request.set(stats)
        started = monotonic()
        error = None
        try:
            return await super().make_request(bot, method, timeout=limits)
        except (ProxyConnectionError, ProxyTimeoutError, ProxyError) as exc:
            error = type(exc).__name__
            raise TelegramNetworkError(method=method, message=error) from exc
        except Exception as exc:
            error = type(exc.__cause__ or exc).__name__
            raise
        finally:
            current_request.reset(token)
            self.stats.record(method.__api_method__, stats, monotonic() - started, error)
