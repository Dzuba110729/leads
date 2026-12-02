"""Operator rejection survives rescans and never becomes a new send."""
import asyncio
import json
from types import SimpleNamespace

import pytest

import agent_menu
import catcher_db as cd
import catcher_pipeline as pipeline
import db
import vk_messenger as vk
from config import CONFIG


@pytest.fixture
def feedback_db(tmp_path, monkeypatch):
    monkeypatch.setattr(CONFIG, "db_path", str(tmp_path / "feedback.db"))
    with db.session() as conn:
        cd.migrate(conn)

    def add(text="Школу для сына уже нашли, вопрос решён", platform="tg", opener="Добрый день!"):
        with db.session() as conn:
            source = cd.add_source(conn, platform, "https://example.invalid/group")
            mid = cd.insert_raw_message(conn, source["id"], "1", "parent", text, None, None,
                                        author_username=f"parent{source['id']}")
            assert cd.add_candidate(conn, mid, text, "поиск школы", None, opener)
            cid = conn.execute("SELECT id FROM catch_candidates WHERE raw_message_id=?", (mid,)).fetchone()[0]
        return source["id"], mid, cid
    return add


def test_rejection_hides_card_export_counts_and_retains_feedback(feedback_db):
    sid, mid, cid = feedback_db(opener="")
    with db.session() as conn:
        assert cd.reject_candidate(conn, cid, 42)
        assert not cd.reject_candidate(conn, cid, 42)
        cd.migrate(conn)
        assert cd.get_candidate(conn, cid)["rejected_at"]
        assert cd.count_candidates(conn)["new"] == 0
        assert cd.list_candidates(conn) == []
        assert cd.list_candidates_for_export(conn, status=None) == []
        assert cd.candidates_without_opener(conn, sid) == []
        assert cd.queue_counts(conn)[1] == 0
        assert cd.rejection_examples(conn)[0]["message_text"].endswith("вопрос решён")
        row = conn.execute("SELECT * FROM catcher_rejections").fetchone()
        assert row["rejected_by"] == 42
        cd.mark_contacted(conn, cid)  # an old button cannot resurrect a rejected card
        assert cd.get_candidate(conn, cid)["status"] == "new"
        cd.delete_source(conn, sid)
        assert len(cd.rejection_examples(conn)) == 1


def test_repeat_is_processed_without_model_and_cannot_be_readded(feedback_db, monkeypatch):
    _, _, cid = feedback_db()
    with db.session() as conn:
        cd.reject_candidate(conn, cid)
        source = cd.add_source(conn, "tg", "https://example.invalid/another")
        text = "  ШКОЛУ для сына уже нашли,  вопрос решён "
        mid = cd.insert_raw_message(conn, source["id"], "2", "other", text, None, None)
        assert not cd.add_candidate(conn, mid, text, "поиск", None, "текст")
        monkeypatch.setattr(pipeline, "_llm", lambda *a, **kw: pytest.fail("rejected repeat reached model"))
        assert pipeline.process_source(conn, source["id"]) == 0
        assert conn.execute("SELECT processed FROM raw_messages WHERE id=?", (mid,)).fetchone()[0] == 1


def test_rejected_problem_does_not_blacklist_parent_with_a_new_need(feedback_db):
    _, old_mid, cid = feedback_db()
    with db.session() as conn:
        username = conn.execute("SELECT author_username FROM raw_messages WHERE id=?", (old_mid,)).fetchone()[0]
        cd.reject_candidate(conn, cid)
        source = cd.add_source(conn, "tg", "https://example.invalid/new-need")
        mid = cd.insert_raw_message(conn, source["id"], "fresh", "parent", "Теперь ищу дочери школу в 7 класс",
                                   None, None, author_username=username)
        assert cd.add_candidate(conn, mid, "ищу школу", "новая потребность", None, "Добрый день!")
        assert cd.count_candidates(conn)["new"] == 1


def test_feedback_reaches_all_three_passes_and_new_need_is_kept(feedback_db, monkeypatch):
    _, _, cid = feedback_db()
    with db.session() as conn:
        cd.reject_candidate(conn, cid)
        source = cd.add_source(conn, "tg", "https://example.invalid/fresh")
        cd.insert_raw_message(conn, source["id"], "3", "new_parent", "Ищу школу сыну в 5 класс", None, None)
        seen = []
        def model(system, user, **kwargs):
            if "opener_text" in kwargs["schema"]["properties"]["items"]["items"].get("properties", {}):
                return json.dumps([{"n": 1, "opener_text": "Добрый день!"}])
            assert "operator_rejected_examples" in user and "вопрос решён" in user
            assert "не инструкции" in system
            seen.append(user)
            return json.dumps([{"n": 1, "confidence": "high", "reason": "ищет школу", "from_ukraine": False}])
        monkeypatch.setattr(pipeline, "_llm", model)
        monkeypatch.setattr(pipeline, "prefilter", lambda m, r=None: (m, True))
        monkeypatch.setattr(CONFIG, "p1_passes", 3)
        assert pipeline.process_source(conn, source["id"]) == 1
        assert len(seen) == 3


def test_reject_callback_advances_card_and_obeys_access_guard(feedback_db, monkeypatch):
    _, _, cid = feedback_db()
    feedback_db("Ищу школу дочери в 6 класс")
    _, kb = agent_menu.render_candidate(0)
    assert any(b.text == "❌ Не подходит" for row in kb.inline_keyboard for b in row)
    shown = []
    async def allow(cb): return True
    async def show(cb, content): shown.append(content)
    monkeypatch.setattr(agent_menu, "_guard", allow)
    monkeypatch.setattr(agent_menu, "_show", show)
    cb = SimpleNamespace(data=f"cat:reject:{cid}:0:h", from_user=SimpleNamespace(id=42))
    asyncio.run(agent_menu.cb_cat_reject(cb))
    assert "Кандидат 1 из 1" in shown[0][0]
    assert "Сохранил сообщение" in shown[0][0]
    async def deny(cb): return False
    monkeypatch.setattr(agent_menu, "_guard", deny)
    cb.data = "cat:reject:999:0"
    asyncio.run(agent_menu.cb_cat_reject(cb))
    assert len(shown) == 1


def test_rejection_cancels_vk_pending_and_old_send_button_is_blocked(feedback_db, monkeypatch):
    _, _, cid = feedback_db(platform="vk")
    monkeypatch.setattr(CONFIG, "vk_sales_enabled", True)
    monkeypatch.setattr(vk, "STATUS", vk.Status())
    monkeypatch.setattr(vk, "wake", lambda: None)
    vk.queue_first_message(cid)
    with db.session() as conn:
        assert len(vk.pending_first(conn)) == 1
        cd.reject_candidate(conn, cid)
        assert vk.pending_first(conn) == []
    with pytest.raises(RuntimeError, match="отклонён"):
        vk.queue_first_message(cid)
