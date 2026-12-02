"""Автоматический обход всех включённых чатов ловца по дням недели (CATCHER_WEEKDAYS, по умолчанию пн/ср/пт)
в CATCHER_DAILY_AT по Москве.

День обхода запоминается в meta до старта: перезапуск процесса посреди обхода или после него
не вызывает второго обхода в тот же день. Если в назначенное время процесс не работал (Mac спал),
обход начнётся при первой проверке позже в тот же день. Итог — короткой сводкой операторам.
Это дата попытки fetch, не подтверждение разбора: результат отдельно в catcher_daily_state,
а сохранённые сообщения возобновляет независимый analysis_worker, даже после рестарта.
"""
from __future__ import annotations

import asyncio
import logging
import json
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import alerts
import catcher_service
import db
from config import CONFIG

logger = logging.getLogger(__name__)

MSK = ZoneInfo("Europe/Moscow")
LAST_RUN_KEY = "catcher_daily_last_date"
CHECK_EVERY_SECONDS = 60
RETRY_AFTER_OUTAGE_MINUTES = 10


def daily_time() -> time | None:
    raw = (CONFIG.catcher_daily_at or "").strip()
    if not raw:
        return None
    try:
        hours, minutes = raw.split(":")
        return time(int(hours), int(minutes))
    except ValueError:
        logger.error("CATCHER_DAILY_AT=%r — ожидается ЧЧ:ММ, ежедневный обход выключен", raw)
        return None


def weekdays() -> set[int] | None:
    """Дни обхода (0 = пн); None — каждый день."""
    raw = (CONFIG.catcher_weekdays or "").strip()
    if not raw:
        return None
    try:
        days = {int(x) for x in raw.split(",") if x.strip()}
    except ValueError:
        logger.error("CATCHER_WEEKDAYS=%r — ожидаются номера дней 0-6 через запятую, обход каждый день", raw)
        return None
    return {d for d in days if 0 <= d <= 6} or None


def is_due(now_msk: datetime, at: time, last_date: str | None, days: set[int] | None = None) -> bool:
    if days is not None and now_msk.weekday() not in days:
        return False
    return now_msk.time() >= at and last_date != now_msk.date().isoformat()


def summary(results: list[catcher_service.SourceRunResult]) -> str:
    """Сводка без построчного списка: чатов сотни, интересны только лиды и сбои."""
    checked = [r for r in results if not r.skipped]
    errors = [r for r in checked if r.error]
    with_leads = [r for r in results if r.new_candidates]
    total_new = sum(r.new_candidates for r in results)
    unprocessed = sum(r.unprocessed for r in results)
    lines = [
        f"🌅 Обход закончен: чатов {len(checked)}, выгружено сообщений "
        f"{sum(r.fetched for r in checked)}, новых лидов {total_new}."
    ]
    for r in with_leads:
        lines.append(f"— {r.url.replace('https://', '')}: {r.new_candidates}")
    skipped = len([r for r in results if r.platform == "vk" and r.skipped])
    if skipped:
        lines.append(f"Пропущено {skipped} (VK: не чаще раза в {CONFIG.vk_crawl_min_hours} ч, "
                     f"лимит {CONFIG.vk_crawl_page_budget} страниц за обход или пауза после проверки).")
    tg_skipped = sum(1 for r in results if r.platform == "tg" and r.skipped
                     and r.skipped != catcher_service.NO_CONNECTION)
    if tg_skipped:
        lines.append(f"Пропущено Telegram-чатов: {tg_skipped} (временная пауза недоступного источника, затем повтор).")
    if errors:
        lines.append(f"\n⚠️ Ошибки в {len(errors)} чатах:")
        lines.extend(f"— {r.url.replace('https://', '')}: {r.error}" for r in errors[:10])
        if len(errors) > 10:
            lines.append(f"…и ещё {len(errors) - 10}")
    if unprocessed:
        problems = {r.llm_problem for r in results if r.unprocessed and r.llm_problem}
        lines.append(f"\nИИ не разобрал {unprocessed} сообщений"
                     + (f" ({'; '.join(sorted(problems))})" if problems else "")
                     + " — сохранены в очереди, фоновый разбор повторится автоматически с задержкой, без новой выгрузки.")
    if total_new:
        lines.append("\nКандидаты: 🎣 Ловец → 🆕 Новые кандидаты.")
    return "\n".join(lines)


def lost_connection(results: list[catcher_service.SourceRunResult]) -> int:
    return sum(1 for r in results if r.skipped == catcher_service.NO_CONNECTION)


async def run_once(after_outage: bool = False) -> bool:
    """False — связи не было, обход не состоялся и его надо повторить позже."""
    results = await catcher_service.run_sources()
    lost = lost_connection(results)
    if lost:
        if not after_outage:
            await alerts.notify_operators(
                f"📶 Слабая связь с Telegram: {lost} чатов не обошёл (ошибками не считаю). "
                f"Попробую снова через {RETRY_AFTER_OUTAGE_MINUTES} мин и напишу, когда обход пройдёт.")
        return False
    text = summary(results)
    unfinished = any(r.unprocessed or r.llm_problem or r.error for r in results)
    with db.session() as conn:
        previous = json.loads(db.get_meta(conn, "catcher_daily_state") or "{}")
        run_date = previous.get("date") or datetime.now(MSK).date().isoformat()
        fetch_phase = catcher_service.fetch_outcome(results)
        db.set_meta(conn, "catcher_daily_state", json.dumps({
            "phase": "paused" if unfinished else "finished" if fetch_phase == "finished" else "incomplete",
            "date": run_date, "fetch_phase": fetch_phase, "updated_at": db.now(),
            "source_ids": [r.source_id for r in results],
            "pending": sum(r.unprocessed for r in results)}))
        catcher_service.reconcile_statuses(conn)
    if after_outage:
        text = "✅ Связь восстановилась, обход прошёл.\n" + text
    await alerts.notify_operators(text)
    return True


async def run_forever() -> None:
    at = daily_time()
    if at is None:
        logger.info("ежедневный обход ловца выключен (CATCHER_DAILY_AT пуст)")
        return
    logger.info("обход ловца в %s МСК, дни недели (0=пн): %s", at.strftime("%H:%M"),
                sorted(weekdays()) if weekdays() else "все")
    # Первый запуск после назначенного часа — не обходим сразу же, а ждём завтрашнего утра.
    with db.session() as conn:
        now_msk = datetime.now(MSK)
        if db.get_meta(conn, LAST_RUN_KEY) is None and now_msk.time() >= at:
            db.set_meta(conn, LAST_RUN_KEY, now_msk.date().isoformat())
    retry_at: datetime | None = None
    outage = False
    while True:
        try:
            now_msk = datetime.now(MSK)
            with db.session() as conn:
                last_date = db.get_meta(conn, LAST_RUN_KEY)
            if (retry_at is None or now_msk >= retry_at) and is_due(now_msk, at, last_date, weekdays()):
                with db.session() as conn:
                    db.set_meta(conn, LAST_RUN_KEY, now_msk.date().isoformat())
                    db.set_meta(conn, "catcher_daily_state", json.dumps({
                        "phase": "running", "date": now_msk.date().isoformat(), "updated_at": db.now()}))
                logger.info("ежедневный обход ловца: старт")
                if await run_once(after_outage=outage):
                    retry_at, outage = None, False
                else:
                    # Без связи день не считается обойдённым — повторим через несколько минут
                    with db.session() as conn:
                        db.set_meta(conn, LAST_RUN_KEY, last_date or "")
                    outage = True
                    retry_at = datetime.now(MSK) + timedelta(minutes=RETRY_AFTER_OUTAGE_MINUTES)
                    with db.session() as conn:
                        db.set_meta(conn, "catcher_daily_state", json.dumps({
                            "phase": "paused", "retry_at": retry_at.isoformat(), "updated_at": db.now()}))
        except asyncio.CancelledError:
            with db.session() as conn:
                db.set_meta(conn, "catcher_daily_state", json.dumps({
                    "phase": "interrupted", "updated_at": db.now()}))
            raise
        except Exception as exc:
            logger.exception("ежедневный обход ловца упал")
            with db.session() as conn:
                db.set_meta(conn, "catcher_daily_state", json.dumps({
                    "phase": "interrupted", "error": type(exc).__name__, "updated_at": db.now()}))
            try:
                await alerts.notify_operators(f"Утренний обход прервался с ошибкой: {exc}")
            except Exception:
                logger.exception("не удалось сообщить об ошибке обхода")
        await asyncio.sleep(CHECK_EVERY_SECONDS)
