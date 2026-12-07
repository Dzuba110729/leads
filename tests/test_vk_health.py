"""VK loading failures must not become successful polls or bypass challenge pauses."""
import asyncio
import json
import sqlite3
from types import SimpleNamespace

import pytest
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

import agent_menu
import db
import vk_browser
import vk_messenger as vk
from config import CONFIG


@pytest.fixture
def health(tmp_path, monkeypatch):
    monkeypatch.setattr(CONFIG, "db_path", str(tmp_path / "health.db"))
    monkeypatch.setattr(vk, "STATUS", vk.Status())
    monkeypatch.setattr(vk_browser, "PROFILE_LOCK", vk_browser._ProfileLock())


def test_successful_navigation_to_challenge_is_denied_without_leaking_query():
    class Page:
        url = "https://vk.com/challenge.html?hash429=private-signature"

        def goto(self, target, **kwargs):
            pass

    with pytest.raises(vk_browser.AccessDenied) as exc:
        vk_browser.goto(Page(), vk.IM_URL)
    assert str(exc.value) == vk_browser.VK_CHALLENGE
    assert "private-signature" not in vk.detect_block(Page.url, "", 1)


def test_shared_catcher_pause_overrides_old_green_sales_status(health, monkeypatch):
    monkeypatch.setattr(CONFIG, "vk_sales_enabled", True)
    vk.STATUS.last_ok_at = db.now()
    with db.session() as conn:
        db.set_meta(conn, "vk_sales_health", json.dumps({"phase": "ok", "last_ok_at": vk.STATUS.last_ok_at}))
        until = vk_browser.start_pause(conn)
        saved = json.loads(db.get_meta(conn, "vk_sales_health"))
        assert saved["phase"] == "paused" and saved["last_ok_at"] == vk.STATUS.last_ok_at
        assert saved["pause_until"] == until.isoformat()
    text = agent_menu._vk_sales_line({"vk_sales": vk.STATUS, "vk_sales_enabled": True})
    assert "на паузе" in text and "✅" not in text


def test_locked_health_write_does_not_stop_poller_or_clear_pause(health, monkeypatch, caplog):
    monkeypatch.setattr(CONFIG, "vk_sales_enabled", True)
    with db.session() as conn:
        until = vk_browser.start_pause(conn)
    owner = sqlite3.connect(CONFIG.db_path)
    owner.execute("BEGIN IMMEDIATE")
    connect = db.connect

    def connect_without_wait(path=None):
        conn = connect(path)
        conn.execute("PRAGMA busy_timeout=0")
        return conn

    async def no_sleep(*args):
        pass

    async def unexpected_poll(hooks):
        pytest.fail("VK poll ran during the shared challenge pause")

    class Tick:
        async def wait(self):
            if not owner.in_transaction:
                raise asyncio.CancelledError
            owner.rollback()

        def clear(self):
            pass

    monkeypatch.setattr(db, "connect", connect_without_wait)
    monkeypatch.setattr(vk.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(vk, "_wake_event", Tick)
    monkeypatch.setattr(vk, "poll_once", unexpected_poll)
    try:
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(vk.run_forever(None))
        assert "SQLite занята" in caplog.text
        with db.session() as conn:
            assert vk_browser.pause_until(conn) == until
            saved = json.loads(db.get_meta(conn, "vk_sales_health"))
            assert saved["phase"] == "paused"
    finally:
        owner.close()


@pytest.mark.parametrize("url,blocked", [(vk.IM_URL, False),
                                        ("https://vk.com/challenge.html?hash429=secret", True)])
def test_missing_dialog_list_is_not_success_or_false_logout(monkeypatch, url, blocked):
    monkeypatch.setattr(vk_browser, "_wait_selector", lambda *a: False)
    session = vk.BrowserSession()
    session.page = SimpleNamespace(url=url, evaluate=lambda js: {"self": 0, "text": "", "captcha": False})
    try:
        with pytest.raises(vk.VkBlocked if blocked else vk.MessengerNotReady):
            session._wait_list()
    finally:
        session._pool.shutdown(wait=True)


def test_open_timeout_closes_browser_and_releases_profile(health, monkeypatch):
    events = []

    def fail_open(self, wait):
        assert vk_browser.PROFILE_LOCK.acquire("test", timeout=0)
        self._locked = True
        self._ctx = SimpleNamespace(close=lambda: events.append("context closed"))
        self._pw = SimpleNamespace(stop=lambda: events.append("playwright stopped"))
        raise PlaywrightTimeoutError("synthetic timeout")

    monkeypatch.setattr(vk.BrowserSession, "_open", fail_open)
    with pytest.raises(PlaywrightTimeoutError):
        asyncio.run(vk.open_session())
    assert events == ["context closed", "playwright stopped"]
    assert vk_browser.PROFILE_LOCK.holder is None


def test_temporary_timeout_records_failure_without_starting_challenge_pause(health, monkeypatch):
    monkeypatch.setattr(CONFIG, "vk_sales_enabled", True)
    monkeypatch.setattr(vk, "in_working_hours", lambda: True)

    async def fail_poll(hooks):
        vk.STATUS.last_poll_at = db.now()
        raise PlaywrightTimeoutError("synthetic timeout with private URL")

    async def no_sleep(*args):
        pass

    class Stop:
        async def wait(self):
            raise asyncio.CancelledError

    monkeypatch.setattr(vk, "poll_once", fail_poll)
    monkeypatch.setattr(vk.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(vk, "_wake_event", lambda: Stop())
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(vk.run_forever(None))
    with db.session() as conn:
        record = json.loads(db.get_meta(conn, "vk_sales_health"))
        assert record["phase"] == "timeout" and record["last_ok_at"] is None
        assert "private URL" not in record["error"]
        assert vk_browser.pause_until(conn) is None
    assert vk.STATUS.halted is None


def test_successful_poll_clears_previous_error_and_records_health(health, monkeypatch):
    vk.STATUS.last_error = "old timeout"
    session = SimpleNamespace(self_id=1)
    closed = []

    async def open_session():
        return session

    async def close_session(value):
        closed.append(value)

    monkeypatch.setattr(vk_browser, "session_ready", lambda: True)
    monkeypatch.setattr(vk, "open_session", open_session)
    monkeypatch.setattr(vk, "close_session", close_session)
    monkeypatch.setattr(vk, "load_whitelist", lambda *args: ({}, []))
    asyncio.run(vk.poll_once(None))
    assert vk.STATUS.last_error is None and vk.STATUS.last_ok_at
    with db.session() as conn:
        record = json.loads(db.get_meta(conn, "vk_sales_health"))
        assert record["phase"] == "ok" and record["last_ok_at"]
    assert closed == [session]


def test_system_does_not_show_green_for_failed_or_unconfirmed_poll():
    st = vk.Status(last_poll_at="2026-11-25T04:00:00+00:00", last_error="timeout")
    text = agent_menu._vk_sales_line({"vk_sales": st, "vk_sales_enabled": True})
    assert text.startswith("⚠️") and "ещё не подтверждён" in text
    st.last_error = None
    st.last_ok_at = st.last_poll_at
    assert agent_menu._vk_sales_line({"vk_sales": st, "vk_sales_enabled": True}).startswith("✅")


def test_dialog_failure_does_not_get_cleared_as_success(health, monkeypatch):
    class Session:
        self_id = 1

        async def call(self, fn):
            return fn(self)

        def read_list(self, peers):
            return [{"peer": 42, "unread": 1}]

    async def open_session():
        return Session()

    async def close_session(session):
        pass

    async def fail_dialog(*args):
        raise RuntimeError("synthetic error")

    monkeypatch.setattr(vk_browser, "session_ready", lambda: True)
    monkeypatch.setattr(vk, "open_session", open_session)
    monkeypatch.setattr(vk, "close_session", close_session)
    monkeypatch.setattr(vk, "load_whitelist", lambda *args: ({42: {}}, []))
    monkeypatch.setattr(vk, "_handle_dialog", fail_dialog)
    asyncio.run(vk.poll_once(None))
    assert vk.STATUS.last_error and vk.STATUS.last_ok_at is None
    with db.session() as conn:
        assert json.loads(db.get_meta(conn, "vk_sales_health"))["phase"] == "partial"
