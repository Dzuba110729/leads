import sqlite3
from datetime import date

import analytics
import catcher_db
import db
import analytics_xlsx
import io
from openpyxl import load_workbook


def _conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    for ddl in db.SCHEMA.values():
        conn.execute(ddl)
    for table, cols in db.ADDITIVE_COLUMNS.items():
        for col, frag in cols.items():
            try:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {frag}")
            except sqlite3.OperationalError:
                pass
    catcher_db.migrate(conn)
    return conn


def _chat(conn, platform, url, enabled=1):
    return catcher_db.add_source(conn, platform, url)["id"]


def _cand(conn, chat, ext, tg_id=None, username=None, contacted_at=None, status="contacted"):
    cur = conn.execute(
        "INSERT INTO raw_messages (source_chat_id, external_id, text, fetched_at, author_username, author_tg_id) "
        "VALUES (?,?,?,?,?,?)", (chat, ext, "t", "2026-10-01T00:00:00+00:00", username, tg_id))
    cur = conn.execute(
        "INSERT INTO catch_candidates (raw_message_id, quote, reason, opener_text, status, created_at, contacted_at) "
        "VALUES (?,?,?,?,?,?,?)", (cur.lastrowid, "q", "r", "o", status, "2026-10-01T00:00:00+00:00", contacted_at))
    return cur.lastrowid


def _lead(conn, tg_id, replied=True, contact=None):
    lid = conn.execute(
        "INSERT INTO leads (tg_id, username, first_seen_at, last_seen_at, last_in_msg_id) VALUES (?,?,?,?,?)",
        (tg_id, f"u{tg_id}", "x", "x", 5 if replied else 0)).lastrowid
    if contact:
        conn.execute(
            "INSERT INTO orders (lead_id, tariff, department, created_at, updated_at, contact, contact_at) "
            "VALUES (?,?,?,?,?,?,?)", (lid, "t", "d", "x", "x", contact, "2026-10-10T09:00:00+00:00"))
    return lid


def test_funnel_and_attribution():
    conn = _conn()
    a, b = _chat(conn, "tg", "https://t.me/a"), _chat(conn, "tg", "https://t.me/b")
    _cand(conn, a, "1", tg_id=1, contacted_at="2026-10-05T10:00:00+00:00")   # ответил + лид
    _cand(conn, a, "2", tg_id=2, contacted_at="2026-10-06T10:00:00+00:00")   # ответил
    _cand(conn, a, "3", tg_id=3, contacted_at="2026-10-06T11:00:00+00:00")   # молчит
    _cand(conn, a, "4", tg_id=3, contacted_at="2026-10-07T11:00:00+00:00")   # тот же автор — один диалог
    _cand(conn, b, "5", tg_id=1, contacted_at="2026-10-08T10:00:00+00:00")   # лид уже у чата a
    _cand(conn, b, "6", tg_id=9, status="new")                              # не начат
    _lead(conn, 1, contact="+7 900")
    _lead(conn, 2)
    _lead(conn, 3, replied=False)

    r = analytics.compute(conn, None, date(2026, 10, 20))
    by = {c.url: c for c in r.chats}
    assert (by["https://t.me/a"].started, by["https://t.me/a"].replied, by["https://t.me/a"].leads) == (3, 2, 1)
    assert by["https://t.me/a"].active_days == 2
    assert by["https://t.me/a"].last_lead == date(2026, 10, 10)
    assert (by["https://t.me/b"].started, by["https://t.me/b"].replied, by["https://t.me/b"].leads) == (1, 0, 0)
    assert r.totals["all"].started == 4 and r.totals["all"].leads == 1
    assert sum(d.started for d in r.days) == 4


def test_period_is_cohort_and_status():
    conn = _conn()
    a = _chat(conn, "tg", "https://t.me/a")
    _cand(conn, a, "1", tg_id=1, contacted_at="2026-09-01T10:00:00+00:00")
    _cand(conn, a, "2", tg_id=2, contacted_at="2026-10-18T10:00:00+00:00")
    _lead(conn, 1, contact="+7")
    r = analytics.compute(conn, date(2026, 10, 14), date(2026, 10, 20))
    c = r.chats[0]
    assert c.started == 1 and c.leads == 0 and c.status == analytics.STATUS_NO_LEADS
    assert c.first_dialog == date(2026, 9, 1)  # исторический
    r = analytics.compute(conn, None, date(2026, 11, 20))
    assert r.chats[0].status == analytics.STATUS_IDLE


def test_vk_matches_by_path():
    conn = _conn()
    a = _chat(conn, "vk", "https://vk.com/x")
    _cand(conn, a, "1", username="id77", contacted_at="2026-10-05T10:00:00+00:00")
    conn.execute("INSERT INTO leads (tg_id, first_seen_at, last_seen_at, platform, vk_id, vk_path, last_in_msg_id) "
                 "VALUES (-77,'x','x','vk',77,'id77',3)")
    r = analytics.compute(conn, None, date(2026, 10, 20), "vk")
    assert r.chats[0].replied == 1


def test_sheet_tables_have_formulas_and_consistent_rows():
    conn = _conn()
    a = _chat(conn, "tg", "https://t.me/a")
    _cand(conn, a, "1", tg_id=1, contacted_at="2026-10-05T10:00:00+00:00")
    r = analytics.compute(conn, None, date(2026, 10, 20))
    t = analytics_xlsx.build_tables(r)
    row = t[analytics_xlsx.TAB_CHATS][1]
    assert len(row) == len(analytics_xlsx.CHAT_HEADERS) == 19
    assert row[11] == "=IFERROR(J2/I2,0)" and row[17].startswith('=IF(Q2=""')
    assert t[analytics_xlsx.TAB_SUMMARY][4][0] == "Все"


def test_workbook_opens_with_four_sheets():
    conn = _conn()
    a = _chat(conn, "vk", "https://vk.com/x")
    _cand(conn, a, "1", username="id1", contacted_at="2026-10-05T10:00:00+00:00")
    r = analytics.compute(conn, None, date(2026, 10, 20))
    wb = load_workbook(io.BytesIO(analytics_xlsx.build_workbook(r)))
    assert wb.sheetnames == ["Сводка", "По чатам", "По дням", "Правила расчета"]
    ws = wb["По чатам"]
    assert ws["A2"].value == "ВК" and ws["I2"].value == 1
    assert ws["P2"].value.date() == date(2026, 10, 5)
    assert ws["L2"].value == "=IFERROR(J2/I2,0)"
