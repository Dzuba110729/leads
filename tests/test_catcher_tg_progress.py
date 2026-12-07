import asyncio
import sqlite3
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

import catcher_db as cd
import catcher_tg as tg


def setup_source(tmp_path):
    path = tmp_path / "progress.sqlite3"
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    cd.migrate(conn)
    source = cd.add_source(conn, "tg", "https://t.me/example")
    conn.commit()
    return path, conn, source


def message(mid, sender=True):
    return SimpleNamespace(id=mid, text=f"message {mid}", date=datetime.now(timezone.utc),
                           sender=SimpleNamespace(id=123, username="parent") if sender else None,
                           reply_to_msg_id=None)


class Client:
    def __init__(self, stop=False):
        self.stop = stop
        self.offsets = []

    async def get_entity(self, peer):
        return SimpleNamespace(username="example")

    def iter_messages(self, entity, **kwargs):
        self.offsets.append(kwargs["offset_id"])

        async def messages():
            for mid in range(kwargs["offset_id"] + 1, 6):
                if self.stop and mid == 3:
                    await asyncio.sleep(5)
                yield message(mid)
        return messages()


def test_timeout_commits_progress_and_retry_resumes_without_duplicates(tmp_path, monkeypatch):
    path, conn, source = setup_source(tmp_path)
    monkeypatch.setattr(tg, "_cached_peer", lambda s: object())
    monkeypatch.setattr(tg, "FETCH_TIMEOUT", .03)
    with pytest.raises(tg.SourceFetchTimeout) as failure:
        asyncio.run(tg.fetch_new_messages(conn, source, Client(stop=True)))
    assert failure.value.fetched == 2
    conn.rollback()  # equivalent to the service's rollback on an exception
    with sqlite3.connect(path) as observer:
        assert observer.execute("SELECT last_message_id, last_checked_at FROM source_chats").fetchone() == ("2", None)
        assert observer.execute("SELECT count(*) FROM raw_messages").fetchone()[0] == 2
    client = Client()
    assert asyncio.run(tg.fetch_new_messages(conn, cd.get_source(conn, source["id"]), client)) == 3
    assert client.offsets == [2]
    assert conn.execute("SELECT count(*) FROM raw_messages").fetchone()[0] == 5
    assert cd.get_source(conn, source["id"])["last_message_id"] == "5"
    assert cd.get_source(conn, source["id"])["last_checked_at"] is not None
    conn.close()


def test_fetch_releases_sqlite_writer_while_telegram_waits_for_next_page(tmp_path, monkeypatch):
    path, conn, source = setup_source(tmp_path)
    monkeypatch.setattr(tg, "_cached_peer", lambda s: object())

    class PagedClient(Client):
        def iter_messages(self, entity, **kwargs):
            async def messages():
                yield message(1)
                await asyncio.sleep(0)
                # A different task writes before Telegram yields its next page.
                with sqlite3.connect(path, timeout=0) as observer:
                    observer.execute("UPDATE source_chats SET title='concurrent write'")
                yield message(2)
            return messages()

    try:
        assert asyncio.run(tg.fetch_new_messages(conn, source, PagedClient())) == 2
        saved = cd.get_source(conn, source["id"])
        assert saved["title"] == "concurrent write"
        assert saved["last_message_id"] == "2"
    finally:
        conn.close()


def test_failed_checkpoint_rolls_back_messages_and_cursor(tmp_path, monkeypatch):
    _, conn, source = setup_source(tmp_path)
    monkeypatch.setattr(tg, "_cached_peer", lambda s: object())
    update_cursor = cd.update_cursor

    def fail_checkpoint(*args, **kwargs):
        update_cursor(*args, **kwargs)
        raise sqlite3.OperationalError("synthetic checkpoint failure")

    monkeypatch.setattr(cd, "update_cursor", fail_checkpoint)
    try:
        with pytest.raises(sqlite3.OperationalError, match="checkpoint failure"):
            asyncio.run(tg.fetch_new_messages(conn, source, Client()))
        assert not conn.in_transaction
        assert cd.get_source(conn, source["id"])["last_message_id"] is None
        assert conn.execute("SELECT count(*) FROM raw_messages").fetchone()[0] == 0
    finally:
        conn.close()


def test_cancel_during_sender_lookup_keeps_cursor_before_unsaved_message(tmp_path, monkeypatch):
    _, conn, source = setup_source(tmp_path)
    monkeypatch.setattr(tg, "_cached_peer", lambda s: object())
    monkeypatch.setattr(tg, "FETCH_TIMEOUT", .03)

    class MissingSender(Client):
        def iter_messages(self, entity, **kwargs):
            async def messages():
                yield message(1)
                msg = message(2, sender=False)
                async def sender():
                    await asyncio.sleep(5)
                msg.get_sender = sender
                yield msg
            return messages()

    with pytest.raises(tg.SourceFetchTimeout):
        asyncio.run(tg.fetch_new_messages(conn, source, MissingSender()))
    conn.rollback()
    assert cd.get_source(conn, source["id"])["last_message_id"] == "1"
    assert conn.execute("SELECT count(*) FROM raw_messages").fetchone()[0] == 1
    assert asyncio.run(tg.fetch_new_messages(conn, cd.get_source(conn, source["id"]), Client())) == 4
    conn.close()


def test_remove_source_hides_it_without_losing_history_or_allowing_old_toggle(tmp_path):
    _, conn, source = setup_source(tmp_path)
    cd.insert_raw_message(conn, source["id"], "1", "parent", "hello", None, None)
    cd.remove_unavailable_source(conn, source["id"], "confirmed inaccessible")
    assert cd.get_source(conn, source["id"]) is None
    assert cd.list_sources(conn) == []
    cd.set_source_enabled(conn, source["id"], True)
    assert conn.execute("SELECT enabled FROM source_chats").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM raw_messages").fetchone()[0] == 1
    cd.migrate(conn)
    assert cd.list_sources(conn) == []
    conn.close()


def test_flood_retry_uses_saved_cursor(tmp_path, monkeypatch):
    from telethon.errors import FloodWaitError
    _, conn, source = setup_source(tmp_path)
    monkeypatch.setattr(tg, "_cached_peer", lambda s: object())
    monkeypatch.setattr(tg.CONFIG, "catcher_tg_flood_max_wait", 1)

    class FloodClient(Client):
        def iter_messages(self, entity, **kwargs):
            self.offsets.append(kwargs["offset_id"])
            first = len(self.offsets) == 1

            async def messages():
                for mid in range(kwargs["offset_id"] + 1, 6):
                    if first and mid == 3:
                        raise FloodWaitError(request=None, capture=0)
                    yield message(mid)
            return messages()

    client = FloodClient()
    assert asyncio.run(tg.fetch_new_messages(conn, source, client)) == 5
    assert client.offsets == [0, 2]
    assert conn.execute("SELECT count(*) FROM raw_messages").fetchone()[0] == 5
    assert cd.get_source(conn, source["id"])["last_message_id"] == "5"
    conn.close()
