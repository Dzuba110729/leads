"""Catcher → real adapter/validator → fake CLI transport; no model or live data."""
import json
from pathlib import Path
import re
import sqlite3
import threading

import pytest

import catcher_db
import catcher_pipeline as p
import codex_cli as c


@pytest.fixture
def transport(monkeypatch):
    monkeypatch.setattr(p.CONFIG, "catcher_llm_backend", "codex_cli")
    monkeypatch.setattr(p.CONFIG, "codex_catcher_prefilter_model", "gpt-6.2-sol")
    monkeypatch.setattr(p.CONFIG, "codex_catcher_model", "gpt-6.2-astra")
    monkeypatch.setattr(p.CONFIG, "p1_prefilter_enabled", True)
    monkeypatch.setattr(c, "_limiter", c.CallLimiter(5, 1))
    monkeypatch.setattr(p, "_llm_slots", threading.BoundedSemaphore(4))
    state = {"reply": lambda request: {"items": []}, "requests": [], "calls": []}

    original_call = c.call_json

    def call(*args, **kwargs):
        state["calls"].append(kwargs)
        return original_call(*args, **kwargs)

    monkeypatch.setattr(c, "call_json", call)

    def run(cmd, payload, cwd, env, deadline, cancel):
        if "--version" in cmd:
            return 0, f"codex-cli {c.CLI_VERSION}".encode(), b""
        if "prompt-input" in cmd:
            blocks = [{"type": "message", "role": role, "content": [{"text": text}]}
                      for role, text in [("developer", c._BOUNDARY), ("user", "tool-free-preflight")]]
            return 0, json.dumps(blocks).encode(), b""
        assert "exec" in cmd
        work = Path(cwd)
        request = {"system": (work / "standing.txt").read_text(),
                   "input": json.loads(payload)["untrusted_input"],
                   "schema": json.loads((work / "schema.json").read_text()), "cmd": cmd}
        state["requests"].append(request)
        answer = state["reply"](request)
        (work / "answer.json").write_text(json.dumps(answer, ensure_ascii=False))
        return 0, b'{"type":"turn.completed"}\n', b""

    monkeypatch.setattr(c, "_run", run)
    return state


@pytest.fixture
def source():
    with sqlite3.connect(":memory:") as conn:
        conn.row_factory = sqlite3.Row
        catcher_db.migrate(conn)
        row = catcher_db.add_source(conn, "tg", "https://t.me/synthetic_catcher_test")
        yield conn, row["id"]


def _add(conn, source_id, text, *, author="родитель", username=None):
    count = conn.execute("SELECT COUNT(*) FROM raw_messages").fetchone()[0]
    return catcher_db.insert_raw_message(conn, source_id, str(count + 1), author, text, None, None,
                                         author_username=username)


def _find(n, confidence="high", ukraine=False):
    return {"n": n, "reason": "ищет школу ребёнку", "confidence": confidence, "from_ukraine": ukraine}


def _numbered(request):
    return [(int(n), text) for n, text in re.findall(r"^\[(\d+)\] [^:]+: (.*)$", request["input"], re.M)]


def test_models_priority_formats_unwrap_and_reply_context(transport):
    messages = [{"id": 41, "author": "мама", "text": "И нам нужна школа для сына",
                 "reply_to_external_id": "parent"}]
    parent = {"parent": {"text": "Выбираем школу для 5 класса"}}
    transport["reply"] = lambda request: {"items": [1]}
    assert p.prefilter(messages, parent) == (messages, True)
    transport["reply"] = lambda request: {"items": [_find(1)]}
    assert p.run_p1_on_batch(messages, parent) == ([_find(1)], True)
    transport["reply"] = lambda request: {"items": [{"n": 1, "opener_text": "Добрый день!"}]}
    assert p.write_openers([{"id": 41, "text": messages[0]["text"], "reason": "школа сыну"}]) == {
        41: "Добрый день!"}
    assert [call["model"] for call in transport["calls"]] == [
        "gpt-6.2-sol", "gpt-6.2-astra", "gpt-6.2-astra"]
    assert all(call["priority"] == "catcher" for call in transport["calls"])
    assert [r["schema"] for r in transport["requests"]] == [p.PREFILTER_SCHEMA, p.P1_SCHEMA, p.OPENER_SCHEMA]
    for request in transport["requests"]:
        assert 'JSON-объектом с единственным полем "items"' in request["system"]
        assert "Ответь СТРОГО JSON-массивом" not in request["system"]
        assert '"items": []' in request["system"]
        assert "РОДИТЕЛЬ" in request["system"]
        assert request["schema"]["additionalProperties"] is False
    assert all("Выбираем школу для 5 класса" in r["input"] for r in transport["requests"][:2])
    assert p.describe_last_error() is None


def test_empty_results_are_successful(transport):
    messages = [{"id": 1, "text": "Синтетическое сообщение"}]
    assert p.prefilter(messages) == ([], True)
    assert p.run_p1_on_batch(messages) == ([], True)
    assert p.write_openers([{"id": 1, "text": "Школа для сына"}]) == {}
    assert not c.thread_call_failed()


@pytest.mark.parametrize("answer", [[], {}, {"items": ["1"]}, {"items": [True]}, {"items": [], "extra": 1}])
def test_invalid_prefilter_envelope_does_not_drop_messages(transport, answer):
    transport["reply"] = lambda request: answer
    messages = [{"id": 1, "text": "Ищу школу ребёнку"}]
    assert p.prefilter(messages) == (messages, False)
    assert c.last_call_error().code == "invalid_json"
    assert "invalid_json" in p.describe_last_error()


@pytest.mark.parametrize("item", [1, {"n": 1}, {**_find(1), "confidence": "low"},
                                  {**_find(1), "from_ukraine": "false"}, {**_find(1), "n": True}])
def test_invalid_p1_items_retry_once_then_fail(transport, item):
    transport["reply"] = lambda request: {"items": [item]}
    assert p.run_p1_on_batch([{"id": 1, "text": "Школа для сына"}]) == ([], False)
    assert len(transport["requests"]) == 2
    assert c.last_call_error().code == "invalid_json"


def test_schema_failure_can_recover_on_existing_p1_retry(transport):
    replies = iter([{"items": [{"n": 1}]}, {"items": [_find(1)]}])
    transport["reply"] = lambda request: next(replies)
    assert p.run_p1_on_batch([{"id": 1, "text": "Школа для сына"}]) == ([_find(1)], True)
    assert len(transport["requests"]) == 2
    assert p.describe_last_error() is None


@pytest.mark.parametrize("code", ["subscription_limit", "timeout", "auth"])
def test_runtime_errors_are_failures_without_fallback_or_immediate_retry(transport, code):
    def fail(request):
        raise c.CodexFailure(code, "Безопасная тестовая ошибка")
    transport["reply"] = fail
    assert p.run_p1_on_batch([{"id": 1, "text": "Школа для сына"}]) == ([], False)
    assert len(transport["requests"]) == 1
    assert code in p.describe_last_error()


def test_three_passes_merge_and_remap_numbers_with_author_dedup(transport, source):
    conn, source_id = source
    texts = ["Сыну 5 класс, ищу школу", "Дочери 9 класс, ищем школу", "Добрый день", "Спасибо"]
    for i, text in enumerate(texts):
        _add(conn, source_id, text, username=f"parent_{i}")
    messages = list(catcher_db.unprocessed_messages_for_source(conn, source_id))
    expected_orders = [[m["text"] for m in p._pass_order(messages, i)] for i in range(3)]

    def reply(request):
        if request["schema"] == p.PREFILTER_SCHEMA:
            return {"items": [1, 2, 3, 4]}
        if request["schema"] == p.OPENER_SCHEMA:
            return {"items": [{"n": n, "opener_text": "Добрый день!"} for n in (1, 2)]}
        numbered = _numbered(request)
        order = [text for n, text in numbered]
        # Direct pass misses daughter; reverse finds her, shuffled duplicates both.
        targets = texts[:1] if order == expected_orders[0] else texts[:2]
        return {"items": [_find(n) for n, text in numbered if text in targets]}

    transport["reply"] = reply
    assert p.process_source(conn, source_id) == 2
    actual_orders = [[text for n, text in _numbered(r)] for r in transport["requests"] if r["schema"] == p.P1_SCHEMA]
    assert sorted(actual_orders) == sorted(expected_orders)
    assert len({tuple(order) for order in actual_orders}) == 3
    assert {row["quote"] for row in conn.execute("SELECT quote FROM catch_candidates")} == set(texts[:2])
    assert not catcher_db.unprocessed_messages_for_source(conn, source_id)
    for row in conn.execute("SELECT id FROM catch_candidates"):
        catcher_db.mark_contacted(conn, row["id"])
    # The same author in another source must not produce another card even when contacted.
    other = catcher_db.add_source(conn, "tg", "https://t.me/synthetic_other_source")
    _add(conn, other["id"], texts[0], username="PARENT_0")
    assert p.process_source(conn, other["id"]) == 0
    assert conn.execute("SELECT COUNT(*) FROM catch_candidates").fetchone()[0] == 2


@pytest.mark.parametrize("failure", ["subscription_limit", "timeout", "invalid_json"])
def test_one_failed_pass_keeps_queue_and_partial_findings_for_retry(transport, source, failure):
    conn, source_id = source
    texts = ["Мама ищет школу сыну", "Папа выбирает школу дочери", "Спасибо"]
    for i, text in enumerate(texts):
        _add(conn, source_id, text, username=f"parent_{i}")
    failing = [True]

    def reply(request):
        if request["schema"] == p.PREFILTER_SCHEMA:
            return {"items": list(range(1, len(texts) + 1))}
        if request["schema"] == p.OPENER_SCHEMA:
            return {"items": []}
        numbered = _numbered(request)
        if failing[0] and numbered[0][1] == texts[-1]:
            if failure == "invalid_json":
                return {"items": [{"n": 1}]}
            raise c.CodexFailure(failure, "Тестовый отказ прохода")
        return {"items": [_find(n) for n, text in numbered if text == texts[0]]}

    transport["reply"] = reply
    assert p.process_source(conn, source_id) == 1
    assert len(catcher_db.unprocessed_messages_for_source(conn, source_id)) == len(texts)
    assert conn.execute("SELECT COUNT(*) FROM catch_candidates").fetchone()[0] == 1
    failing[0] = False
    assert p.process_source(conn, source_id) == 0
    assert not catcher_db.unprocessed_messages_for_source(conn, source_id)
    assert conn.execute("SELECT COUNT(*) FROM catch_candidates").fetchone()[0] == 1


def test_missing_openers_retry_without_reanalyzing_processed_messages(transport, source):
    conn, source_id = source
    _add(conn, source_id, "Родитель ищет школу ребёнку", username="synthetic_parent")
    opener_attempts = []

    def reply(request):
        if request["schema"] == p.PREFILTER_SCHEMA:
            return {"items": [1]}
        if request["schema"] == p.P1_SCHEMA:
            return {"items": [_find(1)]}
        opener_attempts.append(request)
        # A typed field failure cannot silently become an opener or discard the candidate.
        return {"items": [{"n": 1, "opener_text": 123}]} if len(opener_attempts) == 1 else {
            "items": [{"n": 1, "opener_text": "Добрый день!"}]}

    transport["reply"] = reply
    assert p.process_source(conn, source_id) == 1
    assert conn.execute("SELECT opener_text FROM catch_candidates").fetchone()[0] == ""
    assert not catcher_db.unprocessed_messages_for_source(conn, source_id)
    calls_before = len(transport["requests"])
    assert p.process_source(conn, source_id) == 0
    assert len(transport["requests"]) == calls_before + 1
    assert conn.execute("SELECT opener_text FROM catch_candidates").fetchone()[0] == "Добрый день!"


def test_high_only_and_geographic_filters_after_codex_unwrap(transport, source):
    conn, source_id = source
    texts = ["Школа сыну в Крыму", "Школа дочери в ДНР", "Школа сыну в ЛНР",
             "Школа ребёнку в Украине", "Шукаємо школу для доньки", "Неясный интерес"]
    for i, text in enumerate(texts):
        _add(conn, source_id, text, username=f"parent_{i}")

    def reply(request):
        if request["schema"] == p.PREFILTER_SCHEMA:
            return {"items": list(range(1, len(texts) + 1))}
        if request["schema"] == p.OPENER_SCHEMA:
            return {"items": []}
        return {"items": [_find(n, "maybe" if text == texts[-1] else "high", text == texts[3])
                          for n, text in _numbered(request)]}

    transport["reply"] = reply
    assert p.process_source(conn, source_id) == 3
    assert {r["quote"] for r in conn.execute("SELECT quote FROM catch_candidates")} == set(texts[:3])
    assert not catcher_db.unprocessed_messages_for_source(conn, source_id)


def test_codex_keeps_large_prefilter_batches_and_overlapping_three_pass_batches(transport, source):
    conn, source_id = source
    for i in range(105):
        _add(conn, source_id, f"Синтетический текст {i:03}")

    def reply(request):
        if request["schema"] == p.PREFILTER_SCHEMA:
            return {"items": [n for n, text in _numbered(request)]}
        assert request["schema"] == p.P1_SCHEMA
        return {"items": []}

    transport["reply"] = reply
    assert p.process_source(conn, source_id) == 0
    pre_batches = [r for r in transport["requests"] if r["schema"] == p.PREFILTER_SCHEMA]
    assert sorted(len(_numbered(r)) for r in pre_batches) == [5, 100]
    batches = [frozenset(text for n, text in _numbered(r))
               for r in transport["requests"] if r["schema"] == p.P1_SCHEMA]
    assert len(batches) == 12
    unique = sorted(set(batches), key=lambda batch: min(batch))
    assert len(unique) == 4
    assert all(len(batch) == 30 and batches.count(batch) == 3 for batch in unique)
    assert all(len(left & right) == 5 for left, right in zip(unique, unique[1:]))
    assert not catcher_db.unprocessed_messages_for_source(conn, source_id)
