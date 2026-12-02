from datetime import datetime, time

import catcher_daily
import catcher_service
from catcher_daily import MSK


def test_due_once_a_day_after_time():
    at = time(6, 0)
    assert not catcher_daily.is_due(datetime(2026, 10, 22, 5, 59, tzinfo=MSK), at, "2026-10-21")
    assert catcher_daily.is_due(datetime(2026, 10, 22, 6, 0, tzinfo=MSK), at, "2026-10-21")
    assert catcher_daily.is_due(datetime(2026, 10, 22, 9, 30, tzinfo=MSK), at, None)  # Mac спал в 6:00
    assert not catcher_daily.is_due(datetime(2026, 10, 22, 9, 30, tzinfo=MSK), at, "2026-10-22")


def test_daily_time_parsing(monkeypatch):
    monkeypatch.setattr(catcher_daily.CONFIG, "catcher_daily_at", "06:00")
    assert catcher_daily.daily_time() == time(6, 0)
    monkeypatch.setattr(catcher_daily.CONFIG, "catcher_daily_at", "")
    assert catcher_daily.daily_time() is None
    monkeypatch.setattr(catcher_daily.CONFIG, "catcher_daily_at", "шесть")
    assert catcher_daily.daily_time() is None


def test_summary_lists_only_chats_with_leads_and_errors():
    R = catcher_service.SourceRunResult
    text = catcher_daily.summary([
        R(1, "https://t.me/a", 10, 2),
        R(2, "https://t.me/b", 5, 0),
        R(3, "https://t.me/c", 0, 0, error="выгрузка: FloodWait"),
        R(4, "https://vk.com/d", 0, 0, skipped="рано", platform="vk"),
    ])
    assert "чатов 3" in text and "новых лидов 2" in text
    assert "t.me/a: 2" in text and "t.me/b" not in text
    assert "t.me/c: выгрузка: FloodWait" in text and "Пропущено 1" in text


def test_is_due_only_on_selected_weekdays():
    at = time(6, 0)
    days = {0, 2, 4}
    assert catcher_daily.is_due(datetime(2026, 11, 2, 6, 0, tzinfo=MSK), at, None, days)       # пн
    assert not catcher_daily.is_due(datetime(2026, 11, 3, 6, 0, tzinfo=MSK), at, None, days)   # вт
    assert catcher_daily.is_due(datetime(2026, 11, 4, 9, 0, tzinfo=MSK), at, "2026-11-02", days)  # ср
    assert not catcher_daily.is_due(datetime(2026, 11, 7, 9, 0, tzinfo=MSK), at, None, days)   # сб


def test_no_connection_is_one_alert_and_retry(monkeypatch):
    import asyncio

    R = catcher_service.SourceRunResult
    sent = []

    async def fake_run_sources():
        return [R(1, "https://t.me/a", 0, 0, skipped=catcher_service.NO_CONNECTION),
                R(2, "https://t.me/b", 0, 0, skipped=catcher_service.NO_CONNECTION)]

    async def fake_notify(text):
        sent.append(text)

    monkeypatch.setattr(catcher_service, "run_sources", fake_run_sources)
    monkeypatch.setattr(catcher_daily.alerts, "notify_operators", fake_notify)
    assert asyncio.run(catcher_daily.run_once()) is False
    assert len(sent) == 1 and "Слабая связь" in sent[0] and "Ошибки" not in sent[0]
    assert asyncio.run(catcher_daily.run_once(after_outage=True)) is False
    assert len(sent) == 1  # повторный неудачный заход не засыпает операторов
