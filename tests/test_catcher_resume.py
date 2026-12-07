"""Saved queue recovery uses the real threadpool/pipeline/adapter with fake transport."""
import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path
import threading

import pytest

import catcher_db as cd
import catcher_pipeline as p
import catcher_service as service
import codex_cli as cli
import db


@pytest.fixture
def queue(tmp_path, monkeypatch):
    monkeypatch.setattr(service.CONFIG, "db_path", str(tmp_path / "queue.db"))
    monkeypatch.setattr(service, "_source_locks", {})
    monkeypatch.setattr(service, "_platform_locks", {})
    monkeypatch.setattr(service, "_llm_lock", None)
    monkeypatch.setattr(service, "_queue_circuit", service.QueueCircuit())
    monkeypatch.setattr(p, "_llm_slots", threading.BoundedSemaphore(4))
    monkeypatch.setattr(cli, "_limiter", cli.CallLimiter(5, 1))
    monkeypatch.setattr(p.CONFIG, "p1_prefilter_enabled", True)
    monkeypatch.setattr(p.CONFIG, "p1_passes", 3)
    with db.session() as conn:
        service.prepare_queue(conn)

    def add(platform="tg", count=1):
        with db.session() as conn:
            sid = cd.add_source(conn, platform, f"https://example.invalid/{platform}/{count}")["id"]
            for i in range(count):
                cd.insert_raw_message(conn, sid, str(i), "parent", "Ищу школу сыну в 5 класс", None, None,
                                      author_username=f"synthetic_{sid}_{i}")
        return sid
    return add


@pytest.fixture
def transport(monkeypatch):
    state = {"calls": [], "mode": "success"}

    def run(cmd, payload, cwd, env, deadline, cancel):
        if "--version" in cmd:
            return 0, f"codex-cli {cli.CLI_VERSION}".encode(), b""
        if "prompt-input" in cmd:
            return 0, json.dumps([
                {"type": "message", "role": role, "content": [{"text": text}]}
                for role, text in [("developer", cli._BOUNDARY), ("user", "tool-free-preflight")]
            ]).encode(), b""
        state["calls"].append(threading.current_thread().name)
        if state["mode"] == "limit":
            return 1, b"", b"usage limit reached"
        if state["mode"] == "network":
            return 1, b"", b"network disconnected"
        if state["mode"] == "cancel" and len(state["calls"]) > state.get("block_after", 0):
            state["started"].set()
            assert cancel.wait(2), "pipeline did not propagate cancellation to CLI"
            raise cli.CodexFailure("cancelled", "Вызов отменён")
        work = Path(cwd)
        schema = json.loads((work / "schema.json").read_text())
        item = schema["properties"]["items"]["items"]
        if item.get("type") == "integer":
            result = [1]
        elif "opener_text" in item.get("properties", {}):
            result = [{"n": 1, "opener_text": "Добрый день!"}]
        else:
            result = [{"n": 1, "reason": "ищет школу сыну", "confidence": "high", "from_ukraine": False}]
        (work / "answer.json").write_text(json.dumps({"items": result}))
        return 0, b'{"type":"turn.completed"}\n', b""
    monkeypatch.setattr(cli, "_run", run)
    return state


def _state(sid):
    with db.session() as conn:
        return dict(cd.analysis_state(conn, sid)), cd.analysis_counts(conn, sid)


def test_fetch_immediately_flows_into_real_analysis(queue, transport, monkeypatch):
    sid = queue(count=0)
    events = []

    @asynccontextmanager
    async def client(platform):
        yield None

    async def fetch(source, client=None):
        events.append("fetch")
        with db.session() as conn:
            cd.insert_raw_message(conn, sid, "new", "parent", "Ищу школу сыну", None, None)
        return 1

    monkeypatch.setattr(service, "_tg_client", client)
    monkeypatch.setattr(service, "_fetch", fetch)
    results = asyncio.run(service.run_platform("tg"))
    assert events == ["fetch"] and results[0].new_candidates == 1
    state, counts = _state(sid)
    assert state["phase"] == "finished" and counts == (0, 1, 0)
    assert len(transport["calls"]) == 5  # prefilter, all three passes, opener


def test_slow_source_does_not_stop_remaining_sources(queue, monkeypatch):
    from catcher_tg import SourceFetchTimeout
    slow, healthy = queue(count=0), queue(count=0)
    visited = []
    @asynccontextmanager
    async def client(platform): yield None
    async def fetch(source, client=None):
        visited.append(source["id"])
        if source["id"] == slow:
            raise SourceFetchTimeout("synthetic source timeout", fetched=12)
        return 0
    monkeypatch.setattr(service, "_tg_client", client)
    monkeypatch.setattr(service, "_fetch", fetch)
    result = asyncio.run(service.run_platform("tg", analyze=False))
    assert visited == [slow, healthy]
    assert result[0].error and result[1].error is None
    assert result[0].fetched == 12
    assert all(r.skipped != service.NO_CONNECTION for r in result)
    visited.clear()
    asyncio.run(service.run_platform("tg", analyze=False))
    assert visited == [healthy]


def test_inaccessible_source_cools_down_without_disabling_or_losing_work(queue, monkeypatch):
    from telethon.errors import ChannelPrivateError
    private, healthy = queue(count=0), queue(count=0)
    @asynccontextmanager
    async def client(platform): yield None
    async def fetch(source, client=None):
        if source["id"] == private: raise ChannelPrivateError(request=None)
        return 0
    monkeypatch.setattr(service, "_tg_client", client)
    monkeypatch.setattr(service, "_fetch", fetch)
    results = asyncio.run(service.run_platform("tg", analyze=False))
    assert results[0].error and results[1].error is None
    with db.session() as conn:
        row = cd.get_source(conn, private)
        assert row["enabled"] == 1 and row["last_message_id"] is None
        assert row["fetch_retry_at"] > db.now()


def test_network_retry_prioritizes_unchecked_tail(queue, monkeypatch):
    checked, untouched = queue(count=0), queue(count=0)
    with db.session() as conn: cd.mark_checked(conn, checked)
    visited = []
    @asynccontextmanager
    async def client(platform): yield None
    async def fetch(source, client=None):
        visited.append(source["id"])
        raise ConnectionError("synthetic outage")
    monkeypatch.setattr(service, "_tg_client", client)
    monkeypatch.setattr(service, "_fetch", fetch)
    results = asyncio.run(service.run_platform("tg", analyze=False))
    assert visited == [untouched]
    assert all(r.skipped == service.NO_CONNECTION for r in results)


def test_crash_restart_resumes_without_network_or_reprocessing(queue, transport, monkeypatch):
    sid = queue(count=2)
    with db.session() as conn:
        old = cd.unprocessed_messages_for_source(conn, sid)[0]["id"]
        cd.mark_messages_processed(conn, [old])
        cd.save_analysis_state(conn, sid, "analyzing")
        db.set_meta(conn, "catcher_fetch:tg", json.dumps({"phase": "fetching"}))
        service.prepare_queue(conn)
        assert cd.analysis_state(conn, sid)["phase"] == "interrupted"
        assert json.loads(db.get_meta(conn, "catcher_fetch:tg"))["phase"] == "interrupted"
        cd.set_source_enabled(conn, sid, False)  # fetch enablement is irrelevant to saved work

    async def forbidden(*args, **kwargs):
        raise AssertionError("queue recovery must not fetch/connect")

    monkeypatch.setattr(service, "_fetch", forbidden)
    monkeypatch.setattr(service, "_tg_client", forbidden)
    asyncio.run(service.resume_queue_once())
    assert _state(sid)[1] == (0, 1, 0)
    with db.session() as conn:
        assert conn.execute("SELECT raw_message_id FROM catch_candidates").fetchone()[0] != old
    calls = len(transport["calls"])
    assert asyncio.run(service.resume_queue_once()) == []
    assert len(transport["calls"]) == calls


def test_fetch_failure_does_not_report_successful_saved_analysis_as_paused(queue, transport, monkeypatch):
    sid = queue()

    @asynccontextmanager
    async def client(platform):
        yield None

    async def fetch(source, client=None):
        raise RuntimeError("synthetic fetch failure")

    monkeypatch.setattr(service, "_tg_client", client)
    monkeypatch.setattr(service, "_fetch", fetch)
    result = asyncio.run(service.run_platform("tg"))[0]
    assert result.error and result.new_candidates == 1 and result.llm_problem is None
    assert _state(sid)[0]["phase"] == "finished"


@pytest.mark.parametrize("mode,code", [("limit", "subscription_limit"), ("network", "network")])
def test_threadpool_error_persists_backoff_across_restart(queue, transport, mode, code):
    sid = queue(count=250)
    transport["mode"] = mode
    result = asyncio.run(service.resume_queue_once())[0]
    state, counts = _state(sid)
    assert counts == (250, 0, 0) and state["phase"] == "paused"
    assert f"[{code}]" in result.llm_problem and state["error"] == result.llm_problem
    assert state["attempts"] == 1 and state["retry_at"] > db.now()
    assert cli.last_call_error() is None  # error really came back from nested model threads
    assert all(name.startswith("p1") for name in transport["calls"])
    assert len(transport["calls"]) <= 4  # circuit breaker prevents a CLI storm
    with db.session() as conn:
        service.prepare_queue(conn)
    calls = len(transport["calls"])
    assert asyncio.run(service.resume_queue_once()) == []
    assert len(transport["calls"]) == calls
    with db.session() as conn:
        conn.execute("UPDATE catcher_analysis SET retry_at=?", ("2000-01-01T00:00:00+00:00",))
        pause = json.loads(db.get_meta(conn, service.QUEUE_STATE_KEY))
        pause["retry_at"] = "2000-01-01T00:00:00+00:00"
        db.set_meta(conn, service.QUEUE_STATE_KEY, json.dumps(pause))
        service.prepare_queue(conn)
    asyncio.run(service.resume_queue_once())
    assert _state(sid)[0]["attempts"] == 2


def test_global_quota_circuit_blocks_other_sources_and_survives_restart(queue, transport, monkeypatch):
    ids = [queue() for _ in range(20)]
    transport["mode"] = "limit"
    asyncio.run(service.resume_queue_once())
    calls = len(transport["calls"])
    assert 1 <= calls <= 4  # remaining sources do not each launch their own CLI attempt
    assert all(_state(sid)[1] == (1, 0, 0) for sid in ids)
    with db.session() as conn:
        persisted = json.loads(db.get_meta(conn, service.QUEUE_STATE_KEY))
    assert persisted["phase"] == "paused" and persisted["attempts"] == 1
    monkeypatch.setattr(service, "_queue_circuit", service.QueueCircuit())
    with db.session() as conn:
        service.prepare_queue(conn)
    assert service._queue_circuit.blocked()
    asyncio.run(service.resume_queue_once())
    assert len(transport["calls"]) == calls


def test_worker_and_crawl_have_one_analysis_owner(queue, transport, monkeypatch):
    sid = queue()
    entered = threading.Event()
    release = threading.Event()
    original = p.process_source
    owners = []

    def process(conn, source_id):
        owners.append(source_id)
        entered.set()
        assert release.wait(2)
        return original(conn, source_id)

    @asynccontextmanager
    async def client(platform):
        yield None

    async def fetch(source, client=None):
        return 0

    monkeypatch.setattr(service, "_fetch", fetch)
    monkeypatch.setattr(service, "_tg_client", client)
    monkeypatch.setattr(p, "process_source", process)

    async def scenario():
        worker = asyncio.create_task(service.resume_queue_once())
        assert await asyncio.to_thread(entered.wait, 2)
        crawl = asyncio.create_task(service.run_platform("tg"))
        await asyncio.sleep(.02)
        assert owners == [sid]
        release.set()
        await asyncio.gather(worker, crawl)

    asyncio.run(scenario())
    assert _state(sid)[1] == (0, 1, 0)
    assert len(transport["calls"]) == 5  # waiting owner rechecks processed; no duplicate inference


def test_vk_pause_stops_fetch_but_not_saved_analysis(queue, transport, monkeypatch):
    sid = queue("vk")
    import vk_browser
    with db.session() as conn:
        until = vk_browser.start_pause(conn)

    async def forbidden(*args, **kwargs):
        raise AssertionError("VK pause must prohibit fetch")

    monkeypatch.setattr(service, "_fetch", forbidden)
    results = asyncio.run(service.run_platform("vk"))
    assert results[0].skipped and results[0].new_candidates == 1
    assert _state(sid)[1] == (0, 1, 0)
    with db.session() as conn:
        assert vk_browser.pause_until(conn) == until


def test_vk_pause_started_between_sources_stops_running_crawl(queue, monkeypatch):
    import vk_browser

    first = queue("vk")
    with db.session() as conn:
        second = cd.add_source(conn, "vk", "https://vk.com/example_second")["id"]
    visited = []

    async def fetch(source, client):
        visited.append(source["id"])
        return 0

    async def wait_between_sources(*args):
        with db.session() as conn:
            vk_browser.start_pause(conn)

    monkeypatch.setattr(service, "_fetch", fetch)
    monkeypatch.setattr(service.asyncio, "sleep", wait_between_sources)
    results = asyncio.run(service.run_platform("vk", [first, second], analyze=False))
    assert visited == [first]
    assert results[0].skipped is None
    assert "VK на паузе" in results[1].skipped


def test_cancel_kills_model_and_releases_owner_only_after_cleanup(queue, transport):
    sid = queue(count=2)
    transport.update(mode="cancel", block_after=1, started=threading.Event())

    async def scenario():
        task = asyncio.create_task(service.resume_queue_once())
        assert await asyncio.to_thread(transport["started"].wait, 2)
        assert _state(sid)[1][0] == 1  # successful prefilter checkpoint already committed
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # gather propagates cancellation before children finish; acquire owner to await cleanup.
        async with service._source_lock(sid):
            assert _state(sid)[0]["phase"] == "interrupted"
        assert _state(sid)[1] == (1, 0, 0)
        transport["mode"] = "success"
        await service.resume_queue_once()

    asyncio.run(scenario())
    assert _state(sid)[1] == (0, 1, 0)


def test_empty_source_is_finished_even_during_global_pause(queue, transport):
    sid = queue(count=0)
    service._queue_circuit.pause("timeout", "synthetic timeout")
    result = asyncio.run(service._analyze(service.SourceRunResult(sid, "synthetic", 0, 0)))
    assert result.llm_problem is None and not transport["calls"]
    state, counts = _state(sid)
    assert state["phase"] == "finished" and state["retry_at"] is None
    assert service._queue_circuit.blocked()  # an empty queue does not prove model recovery


def test_reconcile_only_closes_empty_inactive_sources(queue):
    empty, pending = queue(count=0), queue(count=1)
    opener, active = queue("vk", count=1), queue(count=2)
    with db.session() as conn:
        for sid in (empty, pending, opener, active):
            cd.save_analysis_state(conn, sid, "paused", attempts=3,
                                   retry_at="2099-01-01T00:00:00+00:00", error="old timeout")
        mid = cd.unprocessed_messages_for_source(conn, opener)[0]["id"]
        cd.add_candidate(conn, mid, "quote", "reason", None, "")
        cd.mark_messages_processed(conn, [mid])
        conn.execute("UPDATE raw_messages SET processed=1 WHERE source_chat_id=?", (active,))
        cd.save_analysis_state(conn, active, "analyzing")
    # Worker selects neither empty nor active, so this also exercises the no-work path.
    with db.session() as conn:
        assert service.reconcile_statuses(conn) == 1
        assert cd.analysis_state(conn, empty)["phase"] == "finished"
        for sid in (pending, opener):
            assert cd.analysis_state(conn, sid)["phase"] == "paused"
        assert cd.analysis_state(conn, active)["phase"] == "analyzing"
        assert cd.queue_counts(conn) == (1, 1)
        assert service.reconcile_statuses(conn) == 0


def test_legacy_summary_updates_queue_without_inventing_fetch_success(queue):
    queue(count=0)
    with db.session() as conn:
        for key in ("catcher_fetch:tg", "catcher_fetch:vk", "catcher_daily_state"):
            db.set_meta(conn, key, json.dumps({"phase": "paused", "pending": 14315}))
        service.reconcile_statuses(conn)
        for key in ("catcher_fetch:tg", "catcher_fetch:vk", "catcher_daily_state"):
            state = json.loads(db.get_meta(conn, key))
            assert state["pending"] == 0 and state["analysis_phase"] == "finished"
            assert state["phase"] == "incomplete" and state["fetch_phase"] == "unknown"
        assert db.get_meta(conn, "catcher_daily_completed_date") is None


def test_worker_finishes_daily_retry_with_original_run_date(queue, transport):
    sid = queue()
    with db.session() as conn:
        db.set_meta(conn, "catcher_daily_state", json.dumps({
            "phase": "paused", "fetch_phase": "finished", "date": "2020-01-01",
            "source_ids": [sid], "pending": 1}))
    asyncio.run(service.resume_queue_once())
    with db.session() as conn:
        state = json.loads(db.get_meta(conn, "catcher_daily_state"))
        assert state["phase"] == "finished" and state["pending"] == 0
        assert db.get_meta(conn, "catcher_daily_completed_date") == "2020-01-01"


def test_fetch_failure_remains_visible_after_queue_finishes(queue, transport, monkeypatch):
    queue()

    @asynccontextmanager
    async def client(platform):
        yield None

    async def fetch(source, client=None):
        raise RuntimeError("synthetic fetch failure")

    monkeypatch.setattr(service, "_tg_client", client)
    monkeypatch.setattr(service, "_fetch", fetch)
    asyncio.run(service.run_platform("tg"))
    asyncio.run(service.resume_queue_once())
    with db.session() as conn:
        state = json.loads(db.get_meta(conn, "catcher_fetch:tg"))
        assert state["phase"] == "incomplete" and state["fetch_phase"] == "partial"
        assert state["analysis_phase"] == "finished" and state["fetch_errors"] == 1


def test_subset_summary_does_not_include_other_sources_work(queue):
    empty = queue(count=0)
    queue(count=1)
    with db.session() as conn:
        db.set_meta(conn, "catcher_fetch:tg", json.dumps({
            "phase": "paused", "fetch_phase": "finished", "source_ids": [empty], "pending": 7}))
        service.reconcile_statuses(conn)
        assert json.loads(db.get_meta(conn, "catcher_fetch:tg"))["phase"] == "finished"
        assert cd.queue_counts(conn)[0] == 1


def test_transient_backoff_is_capped_but_quota_backoff_is_preserved(queue):
    from datetime import datetime, timezone

    for code, maximum in [("timeout", 300), ("network", 300), ("subscription_limit", 3600)]:
        circuit = service.QueueCircuit()
        circuit.state = {"attempts": 9}
        circuit.pause(code, f"Codex CLI [{code}]")
        delay = (datetime.fromisoformat(circuit.state["retry_at"]) - datetime.now(timezone.utc)).total_seconds()
        assert maximum - 2 <= delay <= maximum


@pytest.mark.parametrize("success", [True, False])
def test_only_one_half_open_probe_runs_and_waiters_see_its_result(queue, success):
    import time

    circuit = service.QueueCircuit()
    circuit.state = {"phase": "paused", "attempts": 1, "retry_at": "2000-01-01T00:00:00+00:00",
                     "error": "old network error"}
    entered, release = threading.Event(), threading.Event()
    results = []

    def first():
        with circuit.call(threading.Event()) as reason:
            assert reason is None
            entered.set()
            assert release.wait(2)
            if success:
                circuit.success()
            else:
                circuit.pause("network", "still unavailable")

    def second():
        with circuit.call(threading.Event()) as reason:
            results.append(reason)

    a, b = threading.Thread(target=first), threading.Thread(target=second)
    a.start()
    assert entered.wait(2)
    b.start()
    time.sleep(.03)
    assert not results
    release.set()
    a.join(2); b.join(2)
    assert not a.is_alive() and not b.is_alive()
    assert results == ([None] if success else ["still unavailable"])


def test_startup_caps_old_network_pause_without_touching_vk_or_quota(queue):
    from datetime import datetime, timezone, timedelta

    queue(count=0)
    stamp = datetime.now(timezone.utc)
    with db.session() as conn:
        db.set_meta(conn, "vk_check_pause_until", "2099-01-01T00:00:00+00:00")
        for code, expected in [("network", 300), ("subscription_limit", 3600)]:
            db.set_meta(conn, service.QUEUE_STATE_KEY, json.dumps({
                "phase": "paused", "attempts": 8, "error": f"Codex CLI [{code}]",
                "updated_at": stamp.isoformat(), "retry_at": (stamp + timedelta(hours=1)).isoformat()}))
            service.prepare_queue(conn)
            state = json.loads(db.get_meta(conn, service.QUEUE_STATE_KEY))
            assert (datetime.fromisoformat(state["retry_at"]) - stamp).total_seconds() == expected
            assert db.get_meta(conn, "vk_check_pause_until") == "2099-01-01T00:00:00+00:00"


def test_local_slot_timeout_does_not_pause_all_sources(queue, transport, monkeypatch):
    from contextlib import ExitStack
    import time

    sid = queue()
    monkeypatch.setattr(cli.CONFIG, "codex_timeout_seconds", .02)
    with ExitStack() as stack:
        for _ in range(4):
            stack.enter_context(cli._slots().slot("catcher", time.monotonic() + 5, threading.Event()))
        asyncio.run(service._analyze(service.SourceRunResult(sid, "synthetic", 0, 0)))
    assert _state(sid)[0]["phase"] == "paused"
    assert not service._queue_circuit.state
    assert not transport["calls"]


def test_interrupted_tg_fetch_resumes_only_remaining_sources_and_never_vk(queue, monkeypatch):
    a, b, vk = queue(count=0), queue(count=1), queue("vk", count=1)
    with db.session() as conn:
        conn.execute("UPDATE source_chats SET last_checked_at=? WHERE id=?",
                     ("2026-01-02T01:00:00+00:00", a))
        db.set_meta(conn, "catcher_daily_last_date", "2026-01-02")
        db.set_meta(conn, "vk_check_pause_until", "2099-01-01T00:00:00+00:00")
        db.set_meta(conn, "catcher_fetch:tg", json.dumps({"phase": "fetching",
            "source_ids": [a, b, vk], "updated_at": "2026-01-02T00:00:00+00:00"}))
        service.prepare_queue(conn)
    calls = []

    async def run(platform, source_ids, *, analyze):
        assert analyze is False
        calls.append((platform, source_ids))
        return [service.SourceRunResult(sid, "synthetic", 0, 0) for sid in source_ids]

    monkeypatch.setattr(service, "run_platform", run)
    asyncio.run(service.resume_interrupted_tg_fetch())
    asyncio.run(service.resume_interrupted_tg_fetch())
    assert calls == [("tg", [b])]
    with db.session() as conn:
        assert db.get_meta(conn, "catcher_daily_last_date") == "2026-01-02"
        assert db.get_meta(conn, "vk_check_pause_until") == "2099-01-01T00:00:00+00:00"
        assert json.loads(db.get_meta(conn, service.TG_FETCH_RESUME_KEY))["phase"] == "finished"


def test_tg_fetch_resume_is_not_started_for_completed_fetch_or_analysis_only(queue):
    sid = queue(count=0)
    with db.session() as conn:
        db.set_meta(conn, "catcher_fetch:tg", json.dumps({"phase": "analyzing", "source_ids": [sid]}))
        service.prepare_queue(conn)
        assert db.get_meta(conn, service.TG_FETCH_RESUME_KEY) is None
    asyncio.run(service.resume_interrupted_tg_fetch())


def test_staged_scope_survives_shutdown_checkpoint_and_second_startup(queue):
    sid = queue(count=0)
    with db.session() as conn:
        db.set_meta(conn, "catcher_fetch:tg", json.dumps({"phase": "fetching", "source_ids": [sid],
            "updated_at": "2026-01-01T00:00:00+00:00"}))
        assert service.stage_tg_fetch_resume(conn)
        db.set_meta(conn, "catcher_fetch:tg", json.dumps({"phase": "interrupted", "source_ids": [sid],
            "started_at": "2026-01-01T01:00:00+00:00", "updated_at": "2026-01-01T01:00:00+00:00"}))
        service.prepare_queue(conn)
        state = json.loads(db.get_meta(conn, service.TG_FETCH_RESUME_KEY))
        assert state["started_at"] == "2026-01-01T00:00:00+00:00"


def test_resumed_fetch_does_not_wait_for_pipeline(queue, transport, monkeypatch):
    sid = queue(count=0)

    @asynccontextmanager
    async def client(platform):
        yield None

    async def fetch(source, client=None):
        with db.session() as conn:
            cd.insert_raw_message(conn, sid, "new", "synthetic", "Ищу школу сыну", None, None)
        return 1

    monkeypatch.setattr(service, "_tg_client", client)
    monkeypatch.setattr(service, "_fetch", fetch)
    result = asyncio.run(service.run_platform("tg", [sid], analyze=False))[0]
    assert result.unprocessed == 1 and not transport["calls"]
    asyncio.run(service.resume_queue_once())
    assert _state(sid)[1][0] == 0 and len(transport["calls"]) == 5
