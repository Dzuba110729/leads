import asyncio
from datetime import date, datetime, timezone
import json
import threading

import pytest

import analytics
import analytics_google as google
import analytics_xlsx
import catcher_db
import db
import gdocs
from config import CONFIG


@pytest.fixture
def source_db(tmp_path, monkeypatch):
    monkeypatch.setattr(CONFIG, "db_path", str(tmp_path / "analytics.db"))
    monkeypatch.setattr(google, "_sync_lock", threading.Lock())
    with db.session() as conn:
        catcher_db.migrate(conn)
        for i in range(3):
            source = catcher_db.add_source(conn, "tg", f"https://example.invalid/{i}")
            if i == 2:
                catcher_db.set_source_enabled(conn, source["id"], False)
        catcher_db.add_source(conn, "vk", "https://example.invalid/vk")


def test_reports_include_all_sources_with_zero_dialogs_and_disabled(source_db):
    with db.session() as conn:
        all_time = analytics.compute(conn, None, date(2026, 12, 2))
        month = analytics.compute(conn, date(2026, 11, 3), date(2026, 12, 2))
    for report in (all_time, month):
        assert len(report.chats) == 4
        assert report.totals["tg"].chats == 3
        assert report.totals["tg"].enabled_chats == 2
        assert report.totals["all"].enabled_chats == 3
        assert report.totals["all"].chats_with_dialogs == 0
        assert all(c.started == c.replied == c.leads == 0 for c in report.chats)
        assert sum(c.status == analytics.STATUS_OFF for c in report.chats) == 1
        assert sum(c.status == analytics.STATUS_NO_DIALOGS for c in report.chats) == 3


def test_removed_source_stays_in_history_but_not_in_connected_inventory(source_db):
    with db.session() as conn:
        sid = catcher_db.list_sources(conn)[0]["id"]
        catcher_db.remove_unavailable_source(conn, sid, "confirmed inaccessible")
        report = analytics.compute(conn, None, date(2026, 12, 2))
        assert len(catcher_db.list_sources(conn)) == 3
    assert len(report.chats) == 4
    assert report.totals["tg"].enabled_chats == 1
    assert next(c for c in report.chats if c.chat_id == sid).status == analytics.STATUS_REMOVED


def test_two_views_share_inventory_and_snapshot_is_read_only(source_db, monkeypatch):
    def no_live_migration(conn):
        assert conn.execute("PRAGMA database_list").fetchone()[2] == ""
    monkeypatch.setattr(catcher_db, "migrate", no_live_migration)
    result = google.snapshot(datetime(2026, 12, 2, 12, tzinfo=timezone.utc))
    assert len(result["tables"][google.ALL_CHATS]) == 5
    assert len(result["tables"][google.MONTH_CHATS]) == 5
    rows = result["tables"][google.SUMMARY]
    assert rows[6][2:6] == [4, 3, 0, 0]
    assert rows[9][2:6] == [4, 3, 0, 0]
    assert "03.11.2026" in rows[14][1]


def test_google_cells_keep_untrusted_formula_like_titles_as_text():
    malicious = '=HYPERLINK("https://example.invalid","title")'
    assert google.cell(google.ALL_CHATS, 1, 1, malicious) == {"userEnteredValue": {"stringValue": malicious}}
    assert google.cell(google.ALL_CHATS, 1, 11, "=IFERROR(J2/I2,0)")["userEnteredValue"]["formulaValue"].startswith("=")
    assert google.cell(google.ALL_CHATS, 1, 4, date(2026, 12, 2))["userEnteredValue"]["numberValue"] == 46358


def test_update_preserves_unmanaged_tabs_and_clears_old_tail(source_db):
    data = google.snapshot()
    book = {"sheets": [{"properties": {"title": "Мои заметки", "sheetId": 100}},
                       {"properties": {"title": google.ALL_CHATS, "sheetId": 101,
                                       "gridProperties": {"rowCount": 2000, "columnCount": 26}}}]}
    requests = google.update_requests(book, data["tables"])
    assert not any("deleteSheet" in r for r in requests)
    updates = [r["updateCells"] for r in requests if "updateCells" in r]
    assert not any(r["range"]["sheetId"] == 100 for r in updates)
    all_view = next(r for r in updates if r["range"]["sheetId"] == 101)
    assert all_view["range"]["endRowIndex"] == 2000 and len(all_view["rows"]) == 5
    assert all_view["fields"] == "userEnteredValue"
    assert all(r["repeatCell"]["range"]["endRowIndex"] > r["repeatCell"]["range"].get("startRowIndex", 0)
               for r in requests if "repeatCell" in r)


def test_retry_keeps_permanent_id_after_failed_first_write(source_db, monkeypatch):
    calls = {"create": 0, "write": 0}
    class Client:
        def find(self): return None
        def create(self): calls["create"] += 1; return "synthetic-sheet-id"
        def book(self, sid): return {"sheets": []}
        def write(self, sid, requests):
            calls["write"] += 1
            if calls["write"] == 1: raise google.SyncError("network", "synthetic offline")
        def verify(self, sid, data): pass
        def close(self): pass
    monkeypatch.setattr(google, "GoogleClient", Client)
    failed = google.sync_once()
    assert failed["phase"] == "error" and failed["spreadsheet_id"] == "synthetic-sheet-id"
    passed = google.sync_once()
    assert passed["phase"] == "ok" and passed["url"] == failed["url"]
    assert calls == {"create": 1, "write": 2}
    assert passed["sources"]["tg"]["enabled_chats"] == 2


def test_auth_failure_does_not_claim_success_or_change_existing_link(source_db, monkeypatch):
    google._save({"spreadsheet_id": "saved", "url": "https://example.invalid/saved", "last_success_at": "old"})
    def fail(): raise RuntimeError("вход в Google истёк")
    monkeypatch.setattr(google, "GoogleClient", fail)
    result = google.sync_once()
    assert result["phase"] == "error" and result["code"] == "auth"
    assert result["url"] == "https://example.invalid/saved" and result["last_success_at"] == "old"
    assert google._sync_lock.acquire(blocking=False)
    google._sync_lock.release()


def test_failed_verification_keeps_last_success(source_db, monkeypatch):
    google._save({"spreadsheet_id": "saved", "last_success_at": "old"})
    class Client:
        def book(self, sid): return {"sheets": []}
        def write(self, sid, requests): pass
        def verify(self, sid, data): raise google.SyncError("verification", "synthetic mismatch")
        def close(self): pass
    monkeypatch.setattr(google, "GoogleClient", Client)
    result = google.sync_once()
    assert result["phase"] == "error" and result["last_success_at"] == "old"


def test_google_formula_error_is_failed_verification(source_db):
    data = google.snapshot()
    actual = [row[2:8] + [0, 0] for row in data["tables"][google.SUMMARY][6:12]]
    actual[0][6] = "#REF!"
    client = object.__new__(google.GoogleClient)
    client.request = lambda *args, **kwargs: {"valueRanges": [{"values": actual}]}
    with pytest.raises(google.SyncError) as exc:
        client.verify("synthetic", data)
    assert exc.value.code == "verification"


def test_save_credentials_is_atomic_and_private(tmp_path, monkeypatch):
    path = tmp_path / "token.json"
    monkeypatch.setattr(CONFIG, "google_oauth_token_file", str(path))
    class Creds:
        def to_json(self): return json.dumps({"token": "synthetic"})
    path.write_text("old")
    gdocs.save_credentials(Creds())
    assert json.loads(path.read_text()) == {"token": "synthetic"}
    assert path.stat().st_mode & 0o777 == 0o600
    assert list(tmp_path.glob(".google-token-*")) == []


def test_xlsx_source_title_stays_literal(source_db):
    from io import BytesIO
    from openpyxl import load_workbook
    with db.session() as conn:
        conn.execute("UPDATE source_chats SET title='=1+1' WHERE id=1")
        report = analytics.compute(conn, None, date(2026, 12, 2))
    wb = load_workbook(BytesIO(analytics_xlsx.build_workbook(report)))
    assert any(c.value == "=1+1" and c.data_type == "s" for c in wb[analytics_xlsx.TAB_CHATS]["B"])


def test_worker_retries_local_failure_without_stopping_service(source_db, monkeypatch):
    calls = []
    def sync():
        calls.append(True)
        if len(calls) == 1: raise OSError("synthetic local failure")
    async def sleep(delay):
        assert delay == CONFIG.google_analytics_interval_seconds
        if len(calls) == 2: raise asyncio.CancelledError
    monkeypatch.setattr(CONFIG, "google_analytics_enabled", True)
    monkeypatch.setattr(google, "sync_once", sync)
    monkeypatch.setattr(google.asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(google.run_forever())
    assert len(calls) == 2
