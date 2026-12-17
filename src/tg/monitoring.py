import logging
from contextvars import ContextVar
from dataclasses import dataclass
from time import monotonic

from aiohttp import TraceConfig

logger = logging.getLogger(__name__)


@dataclass
class RequestStats:
    new: int = 0
    reused: int = 0
    connect_time: float = 0
    connecting_since: float | None = None


current_request = ContextVar("current_request", default=None)


def connection_trace():
    trace = TraceConfig()

    async def start(session, context, params):
        if stats := current_request.get():
            stats.new += 1
            stats.connecting_since = monotonic()

    async def connected(session, context, params):
        if stats := current_request.get():
            stats.connect_time += monotonic() - stats.connecting_since
            stats.connecting_since = None

    async def reuse(session, context, params):
        if stats := current_request.get():
            stats.reused += 1

    trace.on_connection_create_start.append(start)
    trace.on_connection_create_end.append(connected)
    trace.on_connection_reuseconn.append(reuse)
    trace.freeze()
    return trace


class NetworkStats:
    def __init__(self):
        self.started = monotonic()
        self.calls = self.new = self.reused = self.errors = 0

    def record(self, name, stats, elapsed, error):
        self.calls += 1
        self.new += stats.new
        self.reused += stats.reused
        self.errors += bool(error)
        if stats.connecting_since is not None:
            stats.connect_time += monotonic() - stats.connecting_since
        if name != "getUpdates":
            log = logger.info if stats.new else logger.debug
            if error or elapsed >= 2:
                log = logger.warning
            log("%s: %.2f с, новых %d, повторно %d, подключение %.2f с, %s",
                name, elapsed, stats.new, stats.reused, stats.connect_time,
                error or "OK")
        if monotonic() - self.started >= 3600:
            logger.info("Telegram за %.0f мин: запросов %d, ошибок %d, "
                        "попыток подключения %d, повторных использований %d",
                        (monotonic() - self.started) / 60, self.calls, self.errors,
                        self.new, self.reused)
            self.started = monotonic()
            self.calls = self.new = self.reused = self.errors = 0
