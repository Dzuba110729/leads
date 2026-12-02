import asyncio
import pytest
from types import SimpleNamespace

import codex_cli as c

import alerts
import llm
import pipeline
from config import CONFIG


def test_stalled_operator_send_has_deadline_and_cancels_request(monkeypatch):
    cancelled = []
    async def send(*args):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.append(True)
    monkeypatch.setattr(CONFIG, "operator_chat", "synthetic")
    monkeypatch.setattr(alerts, "OPERATOR_SEND_TIMEOUT", .02)
    with pytest.raises(asyncio.TimeoutError):
        asyncio.run(alerts.send_to_operator_chat(SimpleNamespace(send_message=send), "synthetic"))
    assert cancelled == [True]


def test_delivery_worker_retries_without_customer_tasks(monkeypatch):
    calls = []
    async def resend():
        calls.append(True)
        if len(calls) == 1: raise ConnectionError("synthetic offline")
        return 1
    async def sleep(delay):
        assert delay == alerts.DELIVERY_RETRY_SECONDS
        if len(calls) == 2: raise asyncio.CancelledError
    monkeypatch.setattr(alerts, "resend_undelivered", resend)
    monkeypatch.setattr(alerts.asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(alerts.delivery_worker())
    assert len(calls) == 2


def _failed_call(monkeypatch, code, message):
    def failed(*args, **kwargs):
        c._error.set(c.CallError(code, message))
        return None
    monkeypatch.setattr(c, "call_text", failed)
    monkeypatch.setattr(c, "call_json", failed)


def test_subscription_failure_is_outage_but_bad_json_is_not(monkeypatch):
    _failed_call(monkeypatch, "subscription_limit", "Лимит подписки; повторите позже")
    touch, failed = alerts.run_llm_step(pipeline.generate_touch, "warm", "интерес", "лид: сколько стоит?")
    assert failed is True and touch is None
    assert "Лимит подписки" in llm.describe_last_error()
    _failed_call(monkeypatch, "invalid_json", "Некорректный JSON")
    result, failed = alerts.run_llm_step(pipeline.score_message, "лид: вопрос")
    assert result.source != "llm" and not failed
    assert llm.thread_call_failed()


def test_missing_binary_stays_configured_without_templates(monkeypatch):
    _failed_call(monkeypatch, "unavailable", "CLI недоступен")
    touch, failed = alerts.run_llm_step(pipeline.generate_touch, "warm", "интерес", "лид: привет")
    assert failed and touch is None and alerts.llm_configured()


def test_outage_alert_throttled_and_recovery_lists_missed(monkeypatch):
    sent = []

    async def fake_notify(text):
        sent.append(text)

    monkeypatch.setattr(alerts, "notify_operators", fake_notify)
    monkeypatch.setattr(alerts, "_outage", False)
    monkeypatch.setattr(alerts, "_last_alert_at", None)
    monkeypatch.setattr(alerts, "_missed", [])
    llm.restore_error(llm.StepError("subscription_limit", "Лимит подписки"))

    async def scenario():
        await alerts.report_llm_outage("@a")
        await alerts.report_llm_outage("@b")  # в течение часа повторно не шлём
        await alerts.report_llm_ok()
        await alerts.report_llm_ok()  # сбоя больше нет — молчим

    asyncio.run(scenario())
    llm.reset_thread_state()
    assert len(sent) == 2
    assert "ИИ недоступен" in sent[0] and "@a" in sent[0]
    assert "снова работает" in sent[1] and "@a, @b" in sent[1]


def _tmp_db(tmp_path, monkeypatch):
    import db

    path = str(tmp_path / "t.db")
    monkeypatch.setattr(CONFIG, "db_path", path)
    with db.session(path):
        pass
    return path


def test_missed_lead_survives_and_is_listed_once(tmp_path, monkeypatch):
    _tmp_db(tmp_path, monkeypatch)
    monkeypatch.setattr(alerts, "notify_operators", lambda text: asyncio.sleep(0))
    monkeypatch.setattr(alerts, "_outage", False)
    monkeypatch.setattr(alerts, "_last_alert_at", None)
    monkeypatch.setattr(alerts, "_missed", [])

    async def scenario():
        await alerts.report_llm_outage("@a", 1)
        await alerts.report_llm_outage("@a", 1)
        await alerts.report_llm_outage("@b", 2)

    asyncio.run(scenario())
    assert alerts.missed_leads() == [{"lead_id": 1, "who": "@a"}, {"lead_id": 2, "who": "@b"}]
    alerts.forget_missed(1)
    assert alerts.missed_leads() == [{"lead_id": 2, "who": "@b"}]


def test_undelivered_alert_is_resent_when_network_back(tmp_path, monkeypatch):
    _tmp_db(tmp_path, monkeypatch)
    online = {"up": False}
    got = []

    async def fake_send(text):
        if online["up"]:
            got.append(text)
        return online["up"]

    monkeypatch.setattr(alerts, "_send_to_operators", fake_send)

    async def scenario():
        await alerts.notify_operators("сбой 1")
        await alerts.notify_operators("сбой 2")
        assert await alerts.resend_undelivered() == 0  # сети всё ещё нет — ничего не теряем
        online["up"] = True
        assert await alerts.resend_undelivered() == 2
        assert await alerts.resend_undelivered() == 0

    asyncio.run(scenario())
    assert len(got) == 2 and "сбой 1" in got[0] and "с опозданием" in got[0]


def test_last_turn_handles_multiline_reply():
    import main

    ctx = "менеджер: Добрый день! Рассказать?\nлид: Здравствуйте.\nРасскажите пожалуйста"
    assert main.last_turn(ctx) == ("лид", "Здравствуйте.\nРасскажите пожалуйста")
    assert main.last_turn(ctx + "\nбот: Конечно")[0] == "бот"
    assert main.last_turn("") == (None, "")


def test_retry_answers_only_leads_still_waiting(tmp_path, monkeypatch):
    import db
    import main

    path = _tmp_db(tmp_path, monkeypatch)
    with db.session(path) as conn:
        waiting = db.get_or_create_lead(conn, 101, "maria", source="dm")
        db.append_dialog_context(conn, waiting["id"], "менеджер", "Добрый день! Рассказать?")
        db.append_dialog_context(conn, waiting["id"], "лид", "Расскажите пожалуйста")
        answered = db.get_or_create_lead(conn, 102, "olga", source="dm")
        db.append_dialog_context(conn, answered["id"], "лид", "А цена?")
        db.append_dialog_context(conn, answered["id"], "менеджер", "Ответил вручную")
    alerts.remember_missed(waiting["id"], "@maria")
    alerts.remember_missed(answered["id"], "@olga")

    calls = []

    async def fake_process(event, lead, text, who, saved=False):
        calls.append((lead["tg_id"], text, saved, event.platform))
        with db.session(path) as conn:
            db.append_dialog_context(conn, lead["id"], "бот", "ответ")

    monkeypatch.setattr(main, "process_lead_text", fake_process)
    assert asyncio.run(main.retry_missed_replies()) == ["@maria"]
    assert calls == [(101, "Расскажите пожалуйста", True, "tg")]
    assert alerts.missed_leads() == []


def test_sales_invalid_json_is_deferred_without_hidden_retry(monkeypatch):
    calls = []
    def failed(*args, **kwargs):
        calls.append(kwargs)
        c._error.set(c.CallError("invalid_json", "Некорректный JSON"))
        return None
    monkeypatch.setattr(c, "call_json", failed)
    assert llm.call_json("s", "u", schema=pipeline.SCORE_SCHEMA) is None
    assert len(calls) == 1 and llm.thread_call_failed()
    assert not llm.failure_is_outage()


def test_bad_json_score_defers_quietly_without_alert(monkeypatch):
    sent, missed = [], []

    async def fake_outage(who, lead_id=None):
        sent.append(who)

    monkeypatch.setattr(alerts, "report_llm_outage", fake_outage)
    monkeypatch.setattr(alerts, "remember_missed", lambda lead_id, who: missed.append((lead_id, who)))
    _failed_call(monkeypatch, "invalid_json", "Некорректный JSON")
    result, failed = alerts.run_llm_step(pipeline.score_message, "лид: сколько стоит?")
    assert result.source != "llm" and failed is False
    asyncio.run(alerts.report_llm_unanswered("@x", 5, api_failed=failed))
    assert sent == [] and missed == [(5, "@x")]

    asyncio.run(alerts.report_llm_unanswered("@y", 6, api_failed=True))
    assert sent == ["@y"]
