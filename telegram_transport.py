"""Bounded Telegram connections; rebuild stale DNS/TLS pools after a network failure.

An uncertain send is never retried here. Polling owns its read-only retry;
application outboxes keep their existing delivery policy.
"""
import asyncio
import logging

from aiohttp import ClientTimeout
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import TelegramNetworkError
from aiogram.utils.backoff import BackoffConfig

logger = logging.getLogger(__name__)


class TelegramSession(AiohttpSession):
    def __init__(self):
        super().__init__(timeout=30)
        self._connector_init.update(ttl_dns_cache=60, keepalive_timeout=15)
        self._transport_guard = asyncio.Lock()
        self._active_requests = 0
        self._reset_pending = False

    async def create_session(self):
        async with self._transport_guard:
            return await super().create_session()

    async def make_request(self, bot, method, timeout=None):
        async with self._transport_guard:
            if self._reset_pending and not self._active_requests:
                await super().close()
                self._reset_pending = False
            await super().create_session()
            self._active_requests += 1
        duration = self.timeout if timeout is None else timeout
        budget = ClientTimeout(total=duration, connect=min(10, duration), sock_connect=min(10, duration))
        try:
            return await super().make_request(bot, method, timeout=budget)
        except TelegramNetworkError:
            self._reset_pending = True
            raise
        finally:
            async with self._transport_guard:
                self._active_requests -= 1


def client_options(*, catcher=False):
    return dict(timeout=10, connection_retries=2, retry_delay=3, request_retries=2,
                auto_reconnect=True, receive_updates=not catcher)


async def poll_bot(dispatcher, bot):
    """getMe на старте тоже требует retry; его сбой не должен останавливать main."""
    attempt = 0
    try:
        while True:
            try:
                await bot.me()
                await dispatcher.start_polling(bot, handle_signals=False, close_bot_session=False,
                    polling_timeout=20,
                    backoff_config=BackoffConfig(min_delay=1, max_delay=30, factor=1.6, jitter=.2))
                return
            except TelegramNetworkError:
                delay = min(30, 2 ** min(attempt, 5))
                attempt += 1
                logger.warning("Telegram bot startup: network unavailable; retry in %s seconds", delay)
                await asyncio.sleep(delay)
    finally:
        await bot.session.close()
