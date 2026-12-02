"""One private Google analytics workbook, refreshed in place by the running service."""
from __future__ import annotations

import asyncio
from datetime import date, datetime, timezone
import json
import logging
from pathlib import Path
import sqlite3
import threading
import uuid
from zoneinfo import ZoneInfo

import analytics
import analytics_xlsx
import db
import gdocs
from config import CONFIG

logger = logging.getLogger(__name__)
META_KEY = "analytics_google_sheet"
APP_TAG = "og1-analytics-v1"
TITLE = "og1 — аналитика источников"
SUMMARY = "Сводка"
ALL_CHATS, MONTH_CHATS = "Чаты — всё время", "Чаты — 30 дней"
ALL_DAYS, MONTH_DAYS = "Дни — всё время", "Дни — 30 дней"
RULES = "Правила расчета"
_sync_lock = threading.Lock()


class SyncError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def state() -> dict:
    with db.session() as conn:
        return json.loads(db.get_meta(conn, META_KEY) or "{}")


def _save(value: dict) -> None:
    with db.session() as conn:
        db.set_meta(conn, META_KEY, json.dumps(value, ensure_ascii=False))


def snapshot(now: datetime | None = None) -> dict:
    """Both cohorts use one SQLite snapshot. Migration never writes to the live DB here."""
    now = now or datetime.now(timezone.utc)
    source = sqlite3.connect(Path(CONFIG.db_path).resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    try:
        source.backup(conn)
        until = now.astimezone(analytics.MSK).date()
        since, _ = analytics.period_bounds(30, until)
        full, month = analytics.compute(conn, None, until), analytics.compute(conn, since, until)
        ft, mt = analytics_xlsx.build_tables(full), analytics_xlsx.build_tables(month)
    finally:
        conn.close()
        source.close()
    header = ["Период", "Платформа", "Всего источников", "Подключено", "Чатов с диалогами",
              "Начато диалогов", "Ответили", "Лидов", "Конверсия в ответ", "Конверсия в лид"]
    summary = [[TITLE], ["Обновлено (МСК)", now.astimezone(analytics.MSK).strftime("%d.%m.%Y %H:%M:%S")],
               ["Обновлено (Лос-Анджелес)", now.astimezone(ZoneInfo("America/Los_Angeles")).strftime("%d.%m.%Y %H:%M:%S")],
               ["Автообновление", f"Каждые {CONFIG.google_analytics_interval_seconds // 60} мин, пока работает служба"],
               [], header]
    for report, label in ((full, "Всё время"), (month, "Последние 30 дней")):
        for key, platform in (("all", "Все"), ("tg", "Telegram"), ("vk", "ВК")):
            t = report.totals[key]
            row = len(summary) + 1
            summary.append([label, platform, t.chats, t.enabled_chats, t.chats_with_dialogs,
                            t.started, t.replied, t.leads,
                            f"=IF(F{row}=0,0,G{row}/F{row})", f"=IF(F{row}=0,0,H{row}/F{row})"])
    summary.extend([[], ["Период за всё время", full.period_label()], ["Период за месяц", month.period_label()],
                    ["Охват", "Все сохранённые источники, включая включённые без диалогов и отключённые."],
                    ["Обновление", "Автоматические вкладки заменяются данными из базы; свои заметки ведите на отдельной вкладке."]])
    tables = {SUMMARY: summary, ALL_CHATS: ft[analytics_xlsx.TAB_CHATS],
              MONTH_CHATS: mt[analytics_xlsx.TAB_CHATS], ALL_DAYS: ft[analytics_xlsx.TAB_DAYS],
              MONTH_DAYS: mt[analytics_xlsx.TAB_DAYS], RULES: ft[analytics_xlsx.TAB_RULES]}
    fixed = f"DATE({until.year},{until.month},{until.day})"
    for title, rows in tables.items():
        for i, row in enumerate(rows):
            for j, value in enumerate(row):
                if is_formula(title, i, j, value):
                    row[j] = value.replace("TODAY()", fixed)
    return {"at": now.isoformat(), "tables": tables,
            "sources": {k: vars(t) for k, t in full.totals.items()}}


def is_formula(title: str, row: int, col: int, value) -> bool:
    if not isinstance(value, str) or not value.startswith("="):
        return False
    return ((title == SUMMARY and 6 <= row < 12 and col in (8, 9)) or
            (title in (ALL_CHATS, MONTH_CHATS) and row > 0 and col in (6, 11, 12, 13, 14, 17)))


def cell(title: str, row: int, col: int, value) -> dict:
    if value is None:
        return {}
    if is_formula(title, row, col, value):
        return {"userEnteredValue": {"formulaValue": value}}
    if isinstance(value, date):
        value = (value - date(1899, 12, 30)).days
    key = "boolValue" if isinstance(value, bool) else "numberValue" if isinstance(value, (int, float)) else "stringValue"
    return {"userEnteredValue": {key: value}}


def update_requests(book: dict, tables: dict) -> list[dict]:
    """Only owned report tabs are updated; unrelated user-created tabs are retained."""
    existing = {s["properties"]["title"]: s["properties"] for s in book.get("sheets", [])}
    next_id = max((s["sheetId"] for s in existing.values()), default=0) + 1
    requests = [{"updateSpreadsheetProperties": {"properties": {"locale": "en_US", "timeZone": "Europe/Moscow"},
                 "fields": "locale,timeZone"}}]
    for title, rows in tables.items():
        columns = max(map(len, rows), default=1)
        old = existing.get(title)
        sid = old["sheetId"] if old else next_id
        if not old:
            next_id += 1
        grid = (old or {}).get("gridProperties", {})
        nrows, ncols = max(grid.get("rowCount", 0), len(rows), 100), max(grid.get("columnCount", 0), columns, 10)
        props = {"sheetId": sid, "gridProperties": {"rowCount": nrows, "columnCount": ncols,
                 "frozenRowCount": 0 if title == SUMMARY else 1,
                 "frozenColumnCount": 2 if title in (ALL_CHATS, MONTH_CHATS) else 0, "hideGridlines": True}}
        if old:
            requests.append({"updateSheetProperties": {"properties": props, "fields": "gridProperties"}})
        else:
            requests.append({"addSheet": {"properties": {**props, "title": title}}})
        requests.append({"updateCells": {"range": {"sheetId": sid, "startRowIndex": 0, "endRowIndex": nrows,
                         "startColumnIndex": 0, "endColumnIndex": ncols},
                         "rows": [{"values": [cell(title, i, j, v) for j, v in enumerate(row)]} for i, row in enumerate(rows)],
                         "fields": "userEnteredValue"}})
        used = {"sheetId": sid, "startRowIndex": 0, "endRowIndex": len(rows), "startColumnIndex": 0, "endColumnIndex": columns}
        requests.append({"repeatCell": {"range": used, "cell": {"userEnteredFormat": {
            "textFormat": {"fontFamily": "Arial", "fontSize": 10}, "verticalAlignment": "MIDDLE", "wrapStrategy": "WRAP"}},
            "fields": "userEnteredFormat.textFormat,userEnteredFormat.verticalAlignment,userEnteredFormat.wrapStrategy"}})
        h = 5 if title == SUMMARY else 0
        requests.append({"repeatCell": {"range": {**used, "startRowIndex": h, "endRowIndex": h + 1},
                         "cell": {"userEnteredFormat": {"backgroundColor": {"red": .89, "green": .93, "blue": .98},
                         "textFormat": {"fontFamily": "Arial", "fontSize": 10, "bold": True}}},
                         "fields": "userEnteredFormat.backgroundColor,userEnteredFormat.textFormat"}})
        requests.append({"updateDimensionProperties": {"range": {"sheetId": sid, "dimension": "COLUMNS", "startIndex": 0, "endIndex": columns},
                         "properties": {"pixelSize": 150}, "fields": "pixelSize"}})
        wide = [(0, 1, 220), (1, 2, 400)] if title == SUMMARY else [(0, 1, 220), (1, 2, 850)] if title == RULES else [(1, 3 if title in (ALL_CHATS, MONTH_CHATS) else 2, 300)]
        for start, end, size in wide:
            requests.append({"updateDimensionProperties": {"range": {"sheetId": sid, "dimension": "COLUMNS", "startIndex": start, "endIndex": end},
                             "properties": {"pixelSize": size}, "fields": "pixelSize"}})
        dates = (4, 5, 15, 16) if title in (ALL_CHATS, MONTH_CHATS) else (3,) if title in (ALL_DAYS, MONTH_DAYS) else ()
        percents = (8, 9) if title == SUMMARY else (11, 12) if title in (ALL_CHATS, MONTH_CHATS) else ()
        for colno in (*dates, *percents) if len(rows) > 1 else ():
            requests.append({"repeatCell": {"range": {**used, "startRowIndex": 6 if title == SUMMARY else 1,
                             "endRowIndex": 12 if title == SUMMARY else len(rows), "startColumnIndex": colno, "endColumnIndex": colno + 1},
                             "cell": {"userEnteredFormat": {"numberFormat": {"type": "DATE" if colno in dates else "PERCENT", "pattern": "dd.mm.yyyy" if colno in dates else "0.0%"}}},
                             "fields": "userEnteredFormat.numberFormat"}})
        if title not in (SUMMARY, RULES):
            requests.append({"setBasicFilter": {"filter": {"range": used}}})
    return requests


class GoogleClient:
    def __init__(self):
        from google.auth.transport.requests import AuthorizedSession
        self.session = AuthorizedSession(gdocs.load_credentials())

    def request(self, method, url, **kwargs):
        from google.auth.exceptions import RefreshError
        from requests.exceptions import RequestException
        try:
            response = self.session.request(method, url, timeout=45, **kwargs)
        except RefreshError as exc:
            raise SyncError("auth", "Нужен повторный вход в Google через google_login.py") from exc
        except RequestException as exc:
            raise SyncError("network", "Google временно недоступен; обновление повторится") from exc
        if response.status_code >= 400:
            code = "auth" if response.status_code == 401 else "google_api"
            try:
                if any(d.get("reason") == "SERVICE_DISABLED" for d in response.json().get("error", {}).get("details", [])):
                    code = "api_disabled"
            except (ValueError, AttributeError):
                pass
            raise SyncError(code, "Нужно включить Google Sheets API в проекте OAuth" if code == "api_disabled"
                            else f"Google отклонил запрос (HTTP {response.status_code}); существующая таблица сохранена")
        return response.json()

    def find(self):
        data = self.request("GET", "https://www.googleapis.com/drive/v3/files", params={
            "q": f"trashed=false and appProperties has {{ key='og1Analytics' and value='{APP_TAG}' }}",
            "fields": "files(id)", "pageSize": 2})
        files = data.get("files", [])
        if len(files) > 1:
            raise SyncError("ambiguous", "Найдено несколько таблиц аналитики; нужна проверка ID")
        return files[0]["id"] if files else None

    def create(self):
        path = Path(CONFIG.google_analytics_template_file)
        if not path.is_file():
            raise SyncError("template", "Не подготовлен проверенный шаблон аналитики")
        boundary = "og1-" + uuid.uuid4().hex
        metadata = {"name": TITLE, "mimeType": "application/vnd.google-apps.spreadsheet", "appProperties": {"og1Analytics": APP_TAG}}
        if CONFIG.google_drive_folder_id:
            metadata["parents"] = [CONFIG.google_drive_folder_id]
        payload = (f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n".encode()
                   + json.dumps(metadata, ensure_ascii=False).encode()
                   + f"\r\n--{boundary}\r\nContent-Type: application/vnd.openxmlformats-officedocument.spreadsheetml.sheet\r\n\r\n".encode()
                   + path.read_bytes() + f"\r\n--{boundary}--\r\n".encode())
        result = self.request("POST", "https://www.googleapis.com/upload/drive/v3/files",
                              params={"uploadType": "multipart", "fields": "id"}, data=payload,
                              headers={"Content-Type": f"multipart/related; boundary={boundary}"})
        return result["id"]

    def book(self, sid):
        return self.request("GET", f"https://sheets.googleapis.com/v4/spreadsheets/{sid}",
                            params={"fields": "spreadsheetId,sheets.properties"})

    def write(self, sid, requests):
        return self.request("POST", f"https://sheets.googleapis.com/v4/spreadsheets/{sid}:batchUpdate", json={"requests": requests})

    def verify(self, sid, data):
        result = self.request("GET", f"https://sheets.googleapis.com/v4/spreadsheets/{sid}/values:batchGet",
                              params={"ranges": "'Сводка'!C7:J12", "valueRenderOption": "UNFORMATTED_VALUE"})
        actual = result.get("valueRanges", [{}])[0].get("values", [])
        expected = [row[2:8] for row in data["tables"][SUMMARY][6:12]]
        if len(actual) != 6 or any(row[:6] != wanted for row, wanted in zip(actual, expected)):
            raise SyncError("verification", "Проверка итогов Google-таблицы не прошла; будет повтор")
        for row in actual:
            started, replied, leads = row[3:6]
            if (len(row) < 8 or not all(isinstance(v, (int, float)) for v in row[6:8])
                    or abs(row[6] - (replied / started if started else 0)) > 1e-8
                    or abs(row[7] - (leads / started if started else 0)) > 1e-8):
                raise SyncError("verification", "Формулы Google-таблицы требуют проверки")

    def close(self):
        self.session.close()


def sync_once() -> dict:
    if not _sync_lock.acquire(blocking=False):
        return {"phase": "busy"}
    current, client = {}, None
    try:
        current = state()
        current.update(phase="syncing", last_attempt_at=db.now())
        _save(current)
        data = snapshot()
        client = GoogleClient()
        sid = current.get("spreadsheet_id") or client.find() or client.create()
        current.update(spreadsheet_id=sid, url=f"https://docs.google.com/spreadsheets/d/{sid}/edit")
        _save(current)  # retain the file ID even if a later write fails; never replace it on retry
        client.write(sid, update_requests(client.book(sid), data["tables"]))
        client.verify(sid, data)
        current.update(phase="ok", last_success_at=db.now(), data_at=data["at"], sources=data["sources"], error=None, code=None)
        _save(current)
        logger.info("Google analytics sync ok tg_sources=%s vk_sources=%s", data["sources"]["tg"]["chats"], data["sources"]["vk"]["chats"])
    except Exception as exc:
        code = exc.code if isinstance(exc, SyncError) else "auth" if isinstance(exc, RuntimeError) and "Google" in str(exc) else "internal"
        current.update(phase="error", code=code, error=str(exc) if isinstance(exc, SyncError) else "Обновление не завершено; данные и ссылка сохранены")
        _save(current)
        logger.warning("Google analytics sync failed code=%s", code)
    finally:
        try:
            if client is not None:
                client.close()
        finally:
            _sync_lock.release()
    return current


async def run_forever() -> None:
    if not CONFIG.google_analytics_enabled:
        return
    while True:
        try:
            await asyncio.to_thread(sync_once)
        except Exception:
            logger.warning("Google analytics worker retry after local failure")
        await asyncio.sleep(CONFIG.google_analytics_interval_seconds)
