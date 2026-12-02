import asyncio
from types import SimpleNamespace

import pytest
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import GetUpdates

import catcher_db
import catcher_tg
import db
from telegram_transport import TelegramSession, client_options, poll_bot


def test_network_failure_rebuilds_pool_without_retrying_uncertain_send(monkeypatch):
    state = {"created": 0, "closed": 0, "calls": 0, "budgets": []}
    session = TelegramSession()

    async def create(self):
        if self._session is None:
            state["created"] += 1
            self._session = object()
        return self._session

    async def close(self):
        state["closed"] += 1
        self._session = None

    async def request(self, bot, method, timeout=None):
        state["calls"] += 1
        state["budgets"].append(timeout)
        if state["calls"] == 1:
            raise TelegramNetworkError(method=method, message="lost TLS connection")
        return []

    monkeypatch.setattr(AiohttpSession, "create_session", create)
    monkeypatch.setattr(AiohttpSession, "close", close)
    monkeypatch.setattr(AiohttpSession, "make_request", request)

    async def run():
        with pytest.raises(TelegramNetworkError):
            await session.make_request(None, GetUpdates(), timeout=50)
        assert state["calls"] == 1  # no automatic resend
        assert await session.make_request(None, GetUpdates(), timeout=50) == []

    asyncio.run(run())
    assert state["created"] == 2 and state["closed"] == 1
    assert all(b.total == 50 and b.connect == 10 and b.sock_connect == 10 for b in state["budgets"])


def test_rebuild_does_not_close_another_inflight_request(monkeypatch):
    session = TelegramSession()
    closed = []

    async def create(self):
        self._session = self._session or object()
        return self._session

    async def close(self):
        closed.append(True)
        self._session = None

    monkeypatch.setattr(AiohttpSession, "create_session", create)
    monkeypatch.setattr(AiohttpSession, "close", close)

    async def run():
        entered, release = asyncio.Event(), asyncio.Event()

        async def request(self, bot, method, timeout=None):
            if bot == "running":
                entered.set()
                await release.wait()
                return "sent once"
            if bot == "failing":
                raise TelegramNetworkError(method=method, message="temporary DNS failure")
            return []

        monkeypatch.setattr(AiohttpSession, "make_request", request)
        running = asyncio.create_task(session.make_request("running", GetUpdates()))
        await entered.wait()
        with pytest.raises(TelegramNetworkError):
            await session.make_request("failing", GetUpdates())
        await session.make_request("another", GetUpdates())
        assert not closed
        release.set()
        assert await running == "sent once"
        await session.make_request("next", GetUpdates())
        assert len(closed) == 1

    asyncio.run(run())


@pytest.mark.parametrize("hang", [False, True])
def test_failed_catcher_connect_always_disconnects(monkeypatch, hang):
    class Client:
        disconnected = 0

        async def connect(self):
            if hang:
                await asyncio.Event().wait()
            raise ConnectionError("temporary network error")

        async def disconnect(self):
            self.disconnected += 1

    client = Client()
    monkeypatch.setattr(catcher_tg.CONFIG, "catcher_tg_api_id", 1)
    monkeypatch.setattr(catcher_tg.CONFIG, "catcher_tg_api_hash", "synthetic")
    monkeypatch.setattr(catcher_tg, "_build_client", lambda: client)
    monkeypatch.setattr(catcher_tg, "CONNECT_ATTEMPTS", 1)
    monkeypatch.setattr(catcher_tg, "CONNECT_TIMEOUT", .02)

    async def run():
        async with catcher_tg.open_client():
            pytest.fail("unavailable client must not be yielded")

    with pytest.raises(asyncio.TimeoutError if hang else ConnectionError):
        asyncio.run(run())
    assert client.disconnected == 1


def test_catcher_request_is_bounded(monkeypatch):
    async def resolve(*args):
        await asyncio.Event().wait()

    monkeypatch.setattr(catcher_tg, "_resolve_entity", resolve)
    monkeypatch.setattr(catcher_tg, "FETCH_TIMEOUT", .02)
    with pytest.raises(catcher_tg.SourceFetchTimeout):
        asyncio.run(catcher_tg.fetch_new_messages(None, {}, client=object()))


def test_sender_lookup_does_not_hold_sqlite_write_lock(tmp_path, monkeypatch):
    with db.session(str(tmp_path / "fetch.db")) as conn:
        catcher_db.migrate(conn)
        source = catcher_db.add_source(conn, "tg", "https://t.me/synthetic")
        conn.commit()

        class Message:
            date = None
            text = "synthetic message"
            reply_to_msg_id = None

            def __init__(self, mid, sender):
                self.id, self.sender = mid, sender

            async def get_sender(self):
                assert not conn.in_transaction
                return SimpleNamespace(id=self.id, username="synthetic", first_name="test")

        class Client:
            async def iter_messages(self, *args, **kwargs):
                yield Message(1, SimpleNamespace(id=1, username="synthetic", first_name="test"))
                yield Message(2, None)

        async def resolve(*args):
            return SimpleNamespace(id=1, username="synthetic")

        monkeypatch.setattr(catcher_tg, "_resolve_entity", resolve)
        assert asyncio.run(catcher_tg.fetch_new_messages(conn, source, client=Client())) == 2
        assert conn.execute("SELECT COUNT(*) FROM raw_messages").fetchone()[0] == 2


def test_catcher_does_not_subscribe_to_unneeded_live_updates():
    assert client_options(catcher=True)["receive_updates"] is False
    assert client_options()["receive_updates"] is True


def test_bot_startup_network_failure_retries_without_stopping_other_tasks(monkeypatch):
    state = {"me": 0, "poll": 0, "closed": 0}

    async def me():
        state["me"] += 1
        if state["me"] == 1:
            raise TelegramNetworkError(method=GetUpdates(), message="startup DNS failure")

    async def close():
        state["closed"] += 1

    async def run():
        started = asyncio.Event()

        async def start_polling(bot, **kwargs):
            state["poll"] += 1
            assert kwargs["handle_signals"] is False and kwargs["close_bot_session"] is False
            if state["poll"] == 1:
                raise TelegramNetworkError(method=GetUpdates(), message="startup connection failed")
            started.set()
            await asyncio.Event().wait()

        async def no_sleep(*args):
            pass

        monkeypatch.setattr("telegram_transport.asyncio.sleep", no_sleep)
        bot = SimpleNamespace(me=me, session=SimpleNamespace(close=close))
        dispatcher = SimpleNamespace(start_polling=start_polling)
        task = asyncio.create_task(poll_bot(dispatcher, bot))
        await asyncio.wait_for(started.wait(), 2)
        assert not task.done()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
    assert state == {"me": 3, "poll": 2, "closed": 1}
