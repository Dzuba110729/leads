"""Общая логика «выгрузить чат → разобрать через П1» для CRM и ТГ-агента.

Обход разделён по платформам: у Telegram своя сессия ловца, у VK свой браузерный профиль,
делить им нечего — поэтому ТГ и ВК обходятся независимо и могут идти одновременно.
Внутри платформы сначала выгружаются все чаты (у ТГ — одним подключением), потом идёт разбор ИИ:
выгрузка занимает минуты, а разбор — основное время, и пусть он не держит сессию открытой.
Разбор у обеих платформ общий: одновременно разбираются до CATCHER_PARALLEL_SOURCES чатов,
а число вызовов модели ограничено общим потолком CATCHER_LLM_WORKERS — два обхода сразу
не жгут лимит подписки Codex сильнее, чем один.

Выгрузка Telegram идёт на event loop (Telethon асинхронный), VK и прогон через LLM —
в отдельном потоке со своим sqlite-соединением, чтобы не морозить процесс.
"""
from __future__ import annotations

import asyncio
import logging
import json
import random
import threading
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import catcher_db
import catcher_pipeline
import db
from config import CONFIG

logger = logging.getLogger(__name__)

PLATFORMS = ("tg", "vk")
PLATFORM_NAMES = {"tg": "Telegram", "vk": "ВКонтакте"}
NO_CONNECTION = "нет связи с Telegram"
NETWORK_ERRORS = (ConnectionError, OSError, asyncio.TimeoutError)


@dataclass
class SourceRunResult:
    source_id: int
    url: str
    fetched: int
    new_candidates: int
    error: str | None = None
    unprocessed: int = 0  # сохранённая очередь; независимый worker повторяет с backoff
    llm_problem: str | None = None
    skipped: str | None = None  # источник сознательно не обходили (VK чаще раза в сутки)
    platform: str = "tg"


# Замки создаются лениво: asyncio.Lock нельзя заводить до запуска event loop.
_platform_locks: dict[str, asyncio.Lock] = {}
_llm_lock: asyncio.Semaphore | None = None
_source_locks: dict[int, asyncio.Lock] = {}
QUEUE_POLL_SECONDS = 30
RETRY_BASE_SECONDS = 60
RETRY_MAX_SECONDS = 3600
TRANSIENT_RETRY_MAX_SECONDS = 300
TRANSIENT_ERRORS = {"network", "timeout"}
QUEUE_STATE_KEY = "catcher_queue_state"
TG_FETCH_RESUME_KEY = "catcher_tg_fetch_resume"
GLOBAL_ERRORS = {"subscription_limit", "auth", "network", "cli", "timeout", "internal",
                 "version", "isolation", "config", "artifact", "missing", "spawn"}


class QueueCircuit:
    """Общая пауза только ловца; live limiter/ответы не затрагиваются."""
    def __init__(self):
        self.lock = threading.Lock()
        self.condition = threading.Condition(self.lock)
        self.probing = False
        self.state = {}

    def blocked(self) -> str | None:
        with self.lock:
            return self.state.get("error") if self.state.get("retry_at", "") > db.now() else None

    def pause(self, code: str, error: str):
        if code not in GLOBAL_ERRORS:
            return
        with self.lock:
            if self.state.get("retry_at", "") > db.now():
                return
            attempts = self.state.get("attempts", 0) + 1
            maximum = TRANSIENT_RETRY_MAX_SECONDS if code in TRANSIENT_ERRORS else RETRY_MAX_SECONDS
            delay = min(maximum, RETRY_BASE_SECONDS * 2 ** min(attempts - 1, 10))
            retry_at = (datetime.now(timezone.utc) + timedelta(seconds=delay)).isoformat()
            self.state = dict(phase="paused", attempts=attempts, retry_at=retry_at,
                              error=error, code=code, updated_at=db.now())
            with db.session() as conn:
                db.set_meta(conn, QUEUE_STATE_KEY, json.dumps(self.state, ensure_ascii=False))
            logger.warning("catcher queue paused retry_at=%s error=%s", retry_at, error)

    @contextmanager
    def call(self, cancel):
        """После сетевой паузы один запрос проверяет восстановление, остальные ждут."""
        probe = False
        with self.condition:
            while self.probing and not cancel.is_set():
                self.condition.wait(.05)
            reason = self.state.get("error") if self.state.get("retry_at", "") > db.now() else None
            if not reason and not cancel.is_set() and self.state.get("phase") == "paused":
                self.probing = probe = True
        try:
            yield reason
        finally:
            if probe:
                with self.condition:
                    self.probing = False
                    self.condition.notify_all()

    def success(self):
        with self.lock:
            if self.state.get("phase") == "paused" and self.state.get("retry_at", "") <= db.now():
                self.state = dict(phase="running", attempts=0, updated_at=db.now())
                with db.session() as conn:
                    db.set_meta(conn, QUEUE_STATE_KEY, json.dumps(self.state))


_queue_circuit = QueueCircuit()


def _source_lock(source_id: int) -> asyncio.Lock:
    return _source_locks.setdefault(source_id, asyncio.Lock())


def _fetch_state(platform: str, phase: str, **details):
    with db.session() as conn:
        db.set_meta(conn, f"catcher_fetch:{platform}", json.dumps(
            {"phase": phase, "updated_at": db.now(), **details}, ensure_ascii=False))
    logger.info("catcher fetch %s: %s %s", platform, phase,
                {k: v for k, v in details.items() if k != "source_ids"})


def fetch_outcome(results: list[SourceRunResult]) -> str:
    return "partial" if any(r.error or r.skipped for r in results) else "finished"


def reconcile_statuses(conn) -> int:
    """Сверить статусы с очередью, не выдавая успех разбора за успех выгрузки."""
    fixed = catcher_db.reconcile_analysis_states(conn)
    for key, platform in (("catcher_fetch:tg", "tg"), ("catcher_fetch:vk", "vk"),
                          ("catcher_daily_state", None)):
        raw = db.get_meta(conn, key)
        if not raw:
            continue
        state = json.loads(raw)
        # Текущий обход сам запишет результат. Worker не должен завершать его заранее.
        if state.get("phase") in {"fetching", "analyzing", "running"}:
            continue
        pending, openers = catcher_db.queue_counts(conn, platform, state.get("source_ids"))
        updated = dict(state, pending=pending, openers=openers,
                       analysis_phase="pending" if pending or openers else "finished")
        # У старых записей нет результата fetch. Не выдумываем его из пустой очереди.
        updated.setdefault("fetch_phase", "finished" if state.get("phase") == "finished" else "unknown")
        updated["phase"] = (("interrupted" if state.get("phase") == "interrupted" else "paused")
                            if pending or openers else
                            "finished" if updated["fetch_phase"] == "finished" else "incomplete")
        if updated != state:
            updated["updated_at"] = db.now()
            db.set_meta(conn, key, json.dumps(updated, ensure_ascii=False))
        if key == "catcher_daily_state" and updated["phase"] == "finished" and updated.get("date"):
            # Дата исходного обхода, а не дата завершения фонового retry.
            db.set_meta(conn, "catcher_daily_completed_date", updated["date"])
    return fixed


def _platform_lock(platform: str) -> asyncio.Lock:
    if platform not in _platform_locks:
        _platform_locks[platform] = asyncio.Lock()
    return _platform_locks[platform]


def _analysis_lock() -> asyncio.Semaphore:
    global _llm_lock
    if _llm_lock is None:
        _llm_lock = asyncio.Semaphore(max(1, CONFIG.catcher_parallel_sources))
    return _llm_lock


def is_running(platform: str) -> bool:
    lock = _platform_locks.get(platform)
    return bool(lock and lock.locked())


def vk_crawl_wait(last_checked_at: str | None, now: datetime | None = None) -> timedelta | None:
    """Сколько ещё ждать до следующего обхода VK-источника; None — можно обходить."""
    if not last_checked_at or CONFIG.vk_crawl_min_hours <= 0:
        return None
    try:
        last = datetime.fromisoformat(last_checked_at)
    except ValueError:
        return None
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    left = last + timedelta(hours=CONFIG.vk_crawl_min_hours) - (now or datetime.now(timezone.utc))
    return left if left > timedelta(0) else None


def _vk_skip_reason(source) -> str | None:
    wait = vk_crawl_wait(source["last_checked_at"])
    if wait is None:
        return None
    hours = int(wait.total_seconds() // 3600)
    minutes = int(wait.total_seconds() % 3600 // 60)
    return f"VK обходим не чаще раза в {CONFIG.vk_crawl_min_hours} ч, следующий через {hours} ч {minutes} мин"


def _vk_sales_halt() -> str | None:
    """Диалоги VK остановлены (капча/проверка/выход) — обход того же аккаунта только добавит запросов."""
    import vk_browser
    import vk_messenger

    with db.session() as conn:
        until = vk_browser.pause_until(conn)
    if until:
        return f"VK на паузе после проверки до {vk_browser.msk(until)} — потом обход пойдёт сам"
    if vk_messenger.STATUS.halted:
        return f"диалоги VK остановлены ({vk_messenger.STATUS.halted}) — сначала пройдите проверку и «Возобновить VK»"
    return None


def _vk_access_lost(exc: Exception) -> bool:
    """VK не пускает аккаунт (выход, проверка, капча) — следующие источники упадут так же."""
    import vk_browser

    text = str(exc).lower()
    return vk_browser.NOT_LOGGED_IN.lower() in text or "challenge" in text or "капч" in text


@asynccontextmanager
async def _tg_client(platform: str):
    """Одно подключение Telegram на весь обход вместо connect/disconnect на каждый чат."""
    if platform != "tg":
        yield None
        return
    import catcher_tg

    async with catcher_tg.open_client() as client:
        yield client


async def _fetch(source, tg_client=None) -> int:
    if source["platform"] == "tg":
        import catcher_tg

        with db.session() as conn:
            return await catcher_tg.fetch_new_messages(conn, source, client=tg_client)

    import catcher_vk

    # sqlite3-соединение нельзя передавать в другой поток — открываем своё внутри
    def _fetch_vk() -> int:
        with db.session() as thread_conn:
            fetched = catcher_vk.fetch_new_messages(thread_conn, source)
            catcher_db.mark_checked(thread_conn, source["id"])
            return fetched

    return await asyncio.to_thread(_fetch_vk)


async def _analyze(result: SourceRunResult) -> SourceRunResult:
    """Единственный владелец источника: worker и обычный обход используют тот же путь.

    Lock держится до выхода sync pipeline даже при отмене asyncio-задачи. Ошибку
    передаёт явный control из model threads, ContextVar через to_thread не читается.
    """
    async with _source_lock(result.source_id), _analysis_lock():
        return await _analyze_owned(result)


async def _analyze_owned(result: SourceRunResult) -> SourceRunResult:
    sid = result.source_id
    with db.session() as conn:
        state = catcher_db.analysis_state(conn, sid)
        before, candidates_before, openers_before = catcher_db.analysis_counts(conn, sid)
        attempts = state["attempts"] if state else 0
        if not before and not openers_before:
            catcher_db.save_analysis_state(conn, sid, "finished")
            result.unprocessed, result.llm_problem = 0, None
            return result
        pause = _queue_circuit.blocked()
        if pause:
            result.unprocessed, result.llm_problem = before, pause
            catcher_db.save_analysis_state(conn, sid, "paused", attempts=attempts,
                                          retry_at=_queue_circuit.state["retry_at"], error=pause)
            return result
        if state and state["retry_at"] and state["retry_at"] > db.now():
            result.unprocessed, result.llm_problem = before, state["error"]
            return result
        catcher_db.save_analysis_state(conn, sid, "analyzing", attempts=attempts)
    logger.info("catcher analysis start source=%s pending=%s", sid, before)
    control = catcher_pipeline.ProcessingControl(blocked=_queue_circuit.blocked, on_error=_queue_circuit.pause,
                                                call_gate=_queue_circuit.call, on_success=_queue_circuit.success)

    def progress():
        with db.session() as conn:
            catcher_db.save_analysis_state(conn, sid, "analyzing", attempts=attempts)
            pending, candidates, _ = catcher_db.analysis_counts(conn, sid)
        logger.info("catcher analysis progress source=%s pending=%s candidates=%s", sid, pending, candidates)

    control.progress = progress

    def _run_pipeline() -> int:
        with db.session() as thread_conn, catcher_pipeline.processing_control(control):
            return catcher_pipeline.process_source(thread_conn, result.source_id)

    task = asyncio.create_task(asyncio.to_thread(_run_pipeline))
    analysis_error = None
    try:
        result.new_candidates = await asyncio.shield(task)
    except asyncio.CancelledError:
        control.cancel.set()
        try:
            await task
        except Exception:
            logger.exception("pipeline shutdown source=%s", sid)
        with db.session() as conn:
            catcher_db.save_analysis_state(conn, sid, "interrupted", attempts=attempts)
        logger.info("catcher analysis interrupted source=%s; checkpoint saved", sid)
        raise
    except Exception as exc:
        logger.exception("pipeline failed for source %s", sid)
        analysis_error = f"разбор: {type(exc).__name__}"
        result.error = f"{result.error}; {analysis_error}" if result.error else analysis_error
    with db.session() as conn:
        pending, candidates, openers = catcher_db.analysis_counts(conn, sid)
        result.unprocessed = pending
        result.new_candidates = candidates - candidates_before
        unfinished = pending or openers or analysis_error or control.failed.is_set()
        if unfinished:
            attempts += 1
            maximum = TRANSIENT_RETRY_MAX_SECONDS if control.error_code in TRANSIENT_ERRORS else RETRY_MAX_SECONDS
            delay = min(maximum, RETRY_BASE_SECONDS * 2 ** min(attempts - 1, 10))
            retry_at = (datetime.now(timezone.utc) + timedelta(seconds=delay)).isoformat()
            result.llm_problem = control.error or analysis_error or "Не все проходы/заготовки завершены"
            catcher_db.save_analysis_state(conn, sid, "paused", attempts=attempts,
                                          retry_at=retry_at, error=result.llm_problem)
        else:
            catcher_db.save_analysis_state(conn, sid, "finished")
    if not unfinished:
        _queue_circuit.success()
    logger.info("catcher analysis %s source=%s pending=%s new_candidates=%s%s",
                "paused" if unfinished else "finish", sid, pending, result.new_candidates,
                f" retry_at={retry_at} error={result.llm_problem}" if unfinished else "")
    return result


async def resume_queue_once() -> list[SourceRunResult]:
    """Только SQLite → ИИ, без подключения к Telegram/VK и без проверки fetch-паузы."""
    with db.session() as conn:
        reconcile_statuses(conn)
        sources = catcher_db.analysis_sources(conn)
        due = []
        for source in sources:
            state = catcher_db.analysis_state(conn, source["id"])
            if not state or not state["retry_at"] or state["retry_at"] <= db.now():
                due.append(source)
    results = await asyncio.gather(*(_analyze(SourceRunResult(
        s["id"], s["url"], 0, 0, platform=s["platform"])) for s in due))
    with db.session() as conn:
        reconcile_statuses(conn)
    return results


async def analysis_worker() -> None:
    logger.info("catcher queue worker start; resume saved messages without fetch")
    while True:
        try:
            await resume_queue_once()
        except Exception:
            logger.exception("catcher queue worker failed; retry in %s seconds", QUEUE_POLL_SECONDS)
        await asyncio.sleep(QUEUE_POLL_SECONDS)


def stage_tg_fetch_resume(conn) -> bool:
    """Сохранить исходный scope до остановки; уже подготовленное продолжение не заменять."""
    existing = json.loads(db.get_meta(conn, TG_FETCH_RESUME_KEY) or "{}")
    if existing.get("phase") == "pending":
        return False
    state = json.loads(db.get_meta(conn, "catcher_fetch:tg") or "{}")
    interrupted_fetch = (state.get("phase") == "interrupted" and state.get("started_at")
                         and state.get("fetch_phase") not in {"finished", "partial"})
    if not state.get("source_ids") or not (state.get("phase") == "fetching" or interrupted_fetch):
        return False
    db.set_meta(conn, TG_FETCH_RESUME_KEY, json.dumps({
        "phase": "pending", "source_ids": state["source_ids"],
        "started_at": state.get("started_at", state["updated_at"]), "updated_at": db.now()}))
    return True


def prepare_queue(conn) -> None:
    """Вызывается до запуска задач: старые in-flight статусы не означают завершение."""
    catcher_db.migrate(conn)
    _queue_circuit.state = json.loads(db.get_meta(conn, QUEUE_STATE_KEY) or "{}")
    # Старые сетевые backoff до часа сокращаем по новой политике; auth/quota и VK не трогаем.
    state = _queue_circuit.state
    code = state.get("code") or next((c for c in TRANSIENT_ERRORS if f"[{c}]" in state.get("error", "")), None)
    if state.get("phase") == "paused" and code in TRANSIENT_ERRORS and state.get("updated_at"):
        capped = (datetime.fromisoformat(state["updated_at"]) + timedelta(seconds=TRANSIENT_RETRY_MAX_SECONDS)).isoformat()
        if state.get("retry_at", "") > capped:
            state.update(retry_at=capped, code=code)
            db.set_meta(conn, QUEUE_STATE_KEY, json.dumps(state, ensure_ascii=False))
    for row in conn.execute("SELECT source_id,error,updated_at,retry_at FROM catcher_analysis WHERE phase='paused'").fetchall():
        if any(f"[{c}]" in (row["error"] or "") for c in TRANSIENT_ERRORS):
            capped = (datetime.fromisoformat(row["updated_at"]) + timedelta(seconds=TRANSIENT_RETRY_MAX_SECONDS)).isoformat()
            if row["retry_at"] and row["retry_at"] > capped:
                conn.execute("UPDATE catcher_analysis SET retry_at=? WHERE source_id=?", (capped, row["source_id"]))
    conn.execute("UPDATE catcher_analysis SET phase='interrupted',updated_at=? WHERE phase='analyzing'",
                 (db.now(),))
    stage_tg_fetch_resume(conn)
    for key in ("catcher_fetch:tg", "catcher_fetch:vk", "catcher_daily_state"):
        raw = db.get_meta(conn, key)
        if not raw:
            continue
        state = json.loads(raw)
        if state.get("phase") in {"fetching", "analyzing", "running"}:
            state.update(phase="interrupted", updated_at=db.now())
            db.set_meta(conn, key, json.dumps(state, ensure_ascii=False))
    reconcile_statuses(conn)


async def resume_interrupted_tg_fetch() -> None:
    """Продолжить только прерванную выгрузку TG: уже проверенные источники не повторять."""
    while True:
        with db.session() as conn:
            state = json.loads(db.get_meta(conn, TG_FETCH_RESUME_KEY) or "{}")
            if state.get("phase") != "pending":
                return
            sources = [catcher_db.get_source(conn, sid) for sid in state["source_ids"]]
            remaining = [s["id"] for s in sources if s and s["platform"] == "tg" and s["enabled"]
                         and (not s["last_checked_at"] or s["last_checked_at"] < state["started_at"])]
        if is_running("tg"):
            await asyncio.sleep(QUEUE_POLL_SECONDS)
            continue
        logger.info("catcher TG fetch resume: remaining=%s", len(remaining))
        results = await run_platform("tg", remaining, analyze=False) if remaining else []
        retry = any(r.skipped == NO_CONNECTION for r in results)
        with db.session() as conn:
            state.update(phase="pending" if retry else "finished", remaining=len(remaining),
                         errors=sum(bool(r.error) for r in results), updated_at=db.now())
            db.set_meta(conn, TG_FETCH_RESUME_KEY, json.dumps(state))
        if not retry:
            return
        await asyncio.sleep(TRANSIENT_RETRY_MAX_SECONDS)


def _load_sources(platform: str, source_ids: list[int] | None) -> list:
    with db.session() as conn:
        catcher_db.migrate(conn)
        if source_ids is None:
            return [s for s in catcher_db.list_sources(conn) if s["enabled"] and s["platform"] == platform]
        found = [catcher_db.get_source(conn, sid) for sid in source_ids]
    return [s for s in found if s is not None and s["platform"] == platform]


async def run_platform(platform: str, source_ids: list[int] | None = None, *, analyze: bool = True) -> list[SourceRunResult]:
    """Обход одной платформы: сначала выгрузка всех чатов, потом разбор ИИ.
    None → все включённые чаты платформы; явный список — только чаты этой платформы из него."""
    async with _platform_lock(platform):
        sources = _load_sources(platform, source_ids)
        if not sources:
            return []
        scope = dict(source_ids=[s["id"] for s in sources], started_at=db.now())
        _fetch_state(platform, "fetching", sources=len(sources), **scope)
        results: list[SourceRunResult] = []
        # VK: при остановленных диалогах не начинаем, после первого «не пускает» — не продолжаем,
        # иначе обход долбит VK по разу на источник и ловит проверку hash429 на весь аккаунт.
        vk_stop = _vk_sales_halt() if platform == "vk" else None
        vk_fetched_any = False
        network_lost = False
        if platform == "tg":
            # A recurring outage must not strand the same tail of the source list forever.
            sources.sort(key=lambda s: (s["last_checked_at"] or "", s["id"]))
        if platform == "vk":
            import vk_browser

            # Давно не обходившиеся — первыми: источники, не влезшие в лимит страниц, пойдут завтра с начала
            sources.sort(key=lambda s: s["last_checked_at"] or "")
            # Считаются все загрузки страниц VK, в том числе лички за это время: VK считает их вместе
            vk_pages_at_start = vk_browser.page_loads()

        try:
            async with _tg_client(platform) as client:
                for source in sources:
                    result = SourceRunResult(source["id"], source["url"], 0, 0, platform=platform)
                    results.append(result)
                    if platform == "tg" and source["fetch_retry_at"] and source["fetch_retry_at"] > db.now():
                        result.skipped = "источник временно недоступен; повтор после " + source["fetch_retry_at"]
                        continue
                    if platform == "vk":
                        result.skipped = vk_stop or _vk_skip_reason(source)
                        if result.skipped:
                            continue
                        if vk_browser.page_loads() - vk_pages_at_start >= CONFIG.vk_crawl_page_budget:
                            result.skipped = (f"лимит {CONFIG.vk_crawl_page_budget} страниц VK за обход — "
                                              "в следующий раз пойдёт первым")
                            continue
                        if vk_fetched_any:
                            await asyncio.sleep(random.uniform(
                                CONFIG.vk_crawl_pause_min, max(CONFIG.vk_crawl_pause_min, CONFIG.vk_crawl_pause_max)))
                        # Поллер лички мог получить проверку уже после начала обхода.
                        vk_stop = _vk_sales_halt()
                        if vk_stop:
                            result.skipped = vk_stop
                            continue
                        vk_fetched_any = True
                    if network_lost:
                        result.skipped = NO_CONNECTION
                        continue
                    try:
                        result.fetched = await _fetch(source, client) or 0
                        if platform == "tg":
                            with db.session() as conn:
                                conn.execute("UPDATE source_chats SET fetch_error=NULL,fetch_retry_at=NULL WHERE id=?",
                                             (source["id"],))
                    except NETWORK_ERRORS as exc:
                        # Связь пропала посреди обхода: остальные чаты не гоним по одному в ошибку
                        logger.warning("fetch: сеть пропала на источнике %s: %s", source["id"], exc)
                        result.skipped = NO_CONNECTION
                        network_lost = True
                    except Exception as exc:
                        from catcher_tg import SourceFetchTimeout
                        from telethon.errors import ChannelPrivateError, ChatAdminRequiredError
                        if platform == "tg" and isinstance(exc, (SourceFetchTimeout, ChannelPrivateError, ChatAdminRequiredError)):
                            if isinstance(exc, SourceFetchTimeout):
                                result.fetched = exc.fetched
                            seconds = 300 if isinstance(exc, SourceFetchTimeout) else 86400
                            result.error = ("источник не ответил вовремя" if isinstance(exc, SourceFetchTimeout)
                                            else "нет доступа к чату у аккаунта ловца")
                            with db.session() as conn:
                                conn.execute("UPDATE source_chats SET fetch_error=?,fetch_retry_at=? WHERE id=?",
                                    (result.error, (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat(), source["id"]))
                            logger.warning("fetch source unavailable source=%s code=%s; continuing other sources",
                                           source["id"], type(exc).__name__)
                        else:
                            logger.exception("fetch failed for source %s", source["id"])
                            result.error = f"выгрузка: {exc}"
                        if platform == "vk" and _vk_access_lost(exc):
                            vk_stop = "обход остановлен: VK не пускает аккаунт (см. ошибку выше)"
                            if vk_browser.is_check(str(exc)):
                                with db.session() as conn:
                                    until = vk_browser.start_pause(conn)
                                vk_stop = f"обход остановлен: VK показал проверку, пауза до {vk_browser.msk(until)}"
                            logger.warning("VK: %s", vk_stop)
        except asyncio.CancelledError:
            _fetch_state(platform, "interrupted", fetch_phase="interrupted",
                         fetched=sum(r.fetched for r in results), **scope)
            raise
        except Exception as exc:
            # Не удалось даже подключиться к Telegram — это сеть, а не ошибка чатов: помечаем их
            # «нет связи», обход повторится, когда связь наладится.
            logger.exception("%s: обход не начался", platform)
            done = {r.source_id for r in results}
            network = isinstance(exc, NETWORK_ERRORS)
            for source in sources:
                if source["id"] not in done:
                    results.append(SourceRunResult(
                        source["id"], source["url"], 0, 0, platform=platform,
                        skipped=NO_CONNECTION if network else None,
                        error=None if network else f"подключение: {exc}"))

        # Разбираем и чаты с ошибкой выгрузки: там могли остаться неразобранные сообщения прошлых обходов.
        outcome = fetch_outcome(results)
        details = dict(fetched=sum(r.fetched for r in results), fetch_phase=outcome,
                       fetch_errors=sum(bool(r.error) for r in results),
                       fetch_skipped=sum(bool(r.skipped) for r in results), **scope)
        if not analyze:
            # Resume fetch не ждёт длинный pipeline: сохранённую очередь уже ведёт worker.
            with db.session() as conn:
                for result in results:
                    result.unprocessed = catcher_db.analysis_counts(conn, result.source_id)[0]
            pending = sum(r.unprocessed for r in results)
            _fetch_state(platform, "paused" if pending else "finished" if outcome == "finished" else "incomplete",
                         pending=pending, candidates=0, **details)
            return results
        _fetch_state(platform, "analyzing", **details)
        try:
            await asyncio.gather(*(_analyze(r) for r in results))
        except asyncio.CancelledError:
            _fetch_state(platform, "interrupted", **details)
            raise
        _fetch_state(platform, "paused" if any(r.unprocessed or r.llm_problem for r in results)
                     else "finished" if outcome == "finished" else "incomplete", **details,
                     pending=sum(r.unprocessed for r in results),
                     candidates=sum(r.new_candidates for r in results))
        return results


async def run_source(source_id: int) -> SourceRunResult:
    """Один чат (кнопка в CRM/меню). Ждёт, если по его платформе уже идёт обход."""
    with db.session() as conn:
        catcher_db.migrate(conn)
        source = catcher_db.get_source(conn, source_id)
    if source is None:
        raise ValueError(f"source {source_id} not found")
    results = await run_platform(source["platform"], [source_id])
    return results[0]


async def run_sources(source_ids: list[int] | None = None,
                      platforms: tuple[str, ...] = PLATFORMS) -> list[SourceRunResult]:
    """Платформы обходятся параллельно, чаты внутри платформы — по очереди."""
    per_platform = await asyncio.gather(*(run_platform(p, source_ids) for p in platforms))
    return [r for results in per_platform for r in results]
