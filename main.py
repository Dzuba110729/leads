"""Запуск: userbot (шаги 2-3) + бот-хэндофф (bot.py) + веб-CRM (crm.py) + фон (reminders, warmup).

Один asyncio-процесс, общая SQLite-база — см. docs/project-context.md.
"""
from __future__ import annotations

import asyncio
import logging
import tempfile
from weakref import WeakValueDictionary
from datetime import datetime, timedelta, timezone

import uvicorn
from telethon import TelegramClient, events

import alerts
import contact_reminders
import bot as bot_module
import catcher_daily
import catcher_service
import db
import guard
import pipeline
import reminders
import runtime
import site_prices
import voice
from config import CONFIG
from crm import app as crm_app

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("main")


def _is_group_signal(text: str) -> bool:
    lowered = text.lower()
    return any(word in lowered for word in CONFIG.group_signal_words)


async def handle_incoming(event, source: str) -> None:
    text = (event.raw_text or "").strip()
    if not text and (source != "dm" or not event.media):
        return

    sender = await event.get_sender()
    if getattr(sender, "bot", False):
        return  # игнорируем других ботов (напр. свою же переписку userbot'а с ботом-кассиром)
    tg_id = sender.id
    username = getattr(sender, "username", None)

    if source == "group":
        if CONFIG.group_reply_mode == "off":
            return
        if not _is_group_signal(text):
            return

    who = f"@{username}" if username else f"ID {tg_id}"
    with db.session() as conn:
        lead = db.get_or_create_lead(conn, tg_id, username, source=source)
        if source == "dm":
            db.set_lead_name(conn, lead["id"], db.display_name(sender))
        if lead["blocked"]:
            return
        if not db.claim_incoming_message(conn, lead["id"], event.id):
            return  # уже обработано — догонялка после перезапуска прошла по нему повторно

    if not text:
        text = await _media_to_text(event, lead, who)
        if text is None:
            return

    await process_lead_text(event, lead, text, who)


def _platform(event) -> str:
    """'vk' — ответ уходит в личку VK через браузер (vk_messenger.VkChannel), иначе Telegram."""
    return getattr(event, "platform", None) or "tg"


async def _notify_blocked(event, text: str) -> None:
    # Раньше для ТГ слали прямо в OPERATOR_CHAT через userbot — числовой чат Telethon часто не находит
    # (нет в кэше StringSession), и уведомление терялось. notify_operators сам пробует оба пути.
    await alerts.notify_operators(text)


# One owner per lead across TG/VK incoming and retry, in this asyncio process.
# Weak values release idle locks; waiters keep a strong reference until done.
_lead_locks = WeakValueDictionary()


async def process_lead_text(event, lead, text: str, who: str, saved: bool = False) -> None:
    key = (id(asyncio.get_running_loop()), CONFIG.db_path, lead["id"])
    lock = _lead_locks.setdefault(key, asyncio.Lock())
    async with lock:
        with db.session() as conn:
            fresh = db.get_lead(conn, lead["id"])
        if fresh is None or fresh["blocked"]:
            return
        if saved:
            role, latest = last_turn(fresh["dialog_context"] or "")
            # An incoming handler or another retry may already have answered, or
            # have replaced this snapshot while this retry was waiting for ownership.
            if role != "лид" or latest != text or fresh["dialog_context"] != lead["dialog_context"]:
                return
        await _process_lead_text(event, fresh, text, who, saved)


async def _process_lead_text(event, lead, text: str, who: str, saved: bool = False) -> None:
    """Ядро шагов 2-4, не зависящее от канала: реплика лида → guard → статус/контакт → скоринг →
    касание, эскалация или молчание. `event` — событие Telethon или любой канал с тем же
    интерфейсом (`chat_id`, `async reply(text)`, `platform`), например vk_messenger.VkChannel.
    Входящее уже отмечено как обработанное (claim_incoming_message) до вызова.
    saved=True — реплика уже лежит в dialog_context (повторный ответ после сбоя ИИ)."""
    tg_id = lead["tg_id"]
    username = lead["username"]
    if saved:
        dialog_context = lead["dialog_context"] or ""
    else:
        with db.session() as conn:
            dialog_context = db.append_dialog_context(conn, lead["id"], "лид", text)
    if lead["manual_mode"]:
        return  # «Веду сам»: реплику сохранили для контекста, отвечает менеджер

    # Шаг 8: защита от инъекций - до любого другого LLM-вызова.
    # Codex вызывается асинхронно с отменой; legacy API остаётся в рабочем потоке.
    guard_result, guard_api_failed = await alerts.arun_llm_step(guard.check, text, async_fn=guard.acheck)
    if guard_result.is_injection:
        with db.session() as conn:
            db.block_lead(conn, lead["id"], guard_result.reasoning)
        logger.warning("BLOCKED lead=%s reason=%s", tg_id, guard_result.reasoning)
        if CONFIG.operator_chat and not CONFIG.dry_run:
            await _notify_blocked(event, f"⚠️ Заблокирован лид {tg_id} (@{username}): {guard_result.reasoning}")
        return

    # Сбой ИИ (кончились деньги, неверный ключ): живым людям шаблонами не отвечаем — молчим
    # и предупреждаем оператора. Ответ о статусе заявки ИИ не нужен, его даём и при сбое.
    guard_outage = guard_result.source == "fallback_pass" and alerts.llm_configured()

    # Шаг 2.2: вопрос о статусе заказа - отвечаем по факту, без скоринга
    if pipeline.is_status_question(text):
        with db.session() as conn:
            order = db.latest_order_for_lead(conn, lead["id"])
        if order is not None:
            answer = pipeline.status_answer(order["tariff"], order["status"])
        else:
            answer = "Пока не вижу активных заявок по вашему аккаунту. Если уже подавали заявку - уточните у менеджера."
        await _reply(event, answer, lead_id=lead["id"])
        return

    # Шаг 4 (og1): бот попросил номер и время для звонка — лид прислал номер.
    if await _take_contact_if_awaited(event, lead, text, who):
        return

    # Лид сам прислал телефон или почту (например, в ответ на «оставьте контакты») — сразу к специалисту.
    if not guard_outage and pipeline.sent_contact_unasked(text):
        given = pipeline.ScoreResult(score=90, band="very_hot", reasoning="сам оставил контакт", source="rule")
        with db.session() as conn:
            db.set_lead_score(conn, lead["id"], given.score)
        logger.info("CONTACT-UNASKED lead=%s: сам прислал контакт", tg_id)
        await _escalate(event, lead, dialog_context, given, who, contact_text=text)
        return

    # Лид согласился на предложение связаться со специалистом — сразу просим контакт.
    if not guard_outage and pipeline.accepted_specialist_offer(lead["dialog_context"] or "", text):
        agreed = pipeline.ScoreResult(score=85, band="very_hot", reasoning="согласился на связь со специалистом",
                                      source="rule")
        with db.session() as conn:
            db.set_lead_score(conn, lead["id"], agreed.score)
        logger.info("AGREED lead=%s: согласился на связь со специалистом", tg_id)
        # Менеджер уже пообещал передать контакты — номер не спрашиваем, передаём переписку как есть.
        promised = pipeline.manager_promised_handoff(lead["dialog_context"] or "")
        await _escalate(event, lead, dialog_context, agreed, who,
                        contact_text=pipeline.chat_contact(_platform(event), username) if promised else None,
                        promised=promised)
        return

    if guard_outage:
        await alerts.report_llm_unanswered(who, lead["id"], api_failed=guard_api_failed)
        return

    # Шаг 2.3: скоринг П1 - с учётом контекста диалога, не только последней реплики
    score_result, score_api_failed = await alerts.arun_llm_step(
        pipeline.score_message, dialog_context, async_fn=pipeline.ascore_message
    )
    if score_result.source != "llm" and alerts.llm_configured():
        await alerts.report_llm_unanswered(who, lead["id"], api_failed=score_api_failed)
        return
    if score_result.source == "llm":
        await alerts.report_llm_ok()
    logger.info(
        "SCORE lead=%s score=%s band=%s source=%s reasoning=%s",
        tg_id, score_result.score, score_result.band, score_result.source, score_result.reasoning,
    )

    with db.session() as conn:
        db.set_lead_score(conn, lead["id"], score_result.score)

    if score_result.trust_doubt:
        await _answer_trust_doubt(event, lead, dialog_context, who)
        return

    if score_result.band == "cold":
        if score_result.refusal and not lead["declined_at"]:
            await _close_politely(event, lead, dialog_context, who)
        elif score_result.greeting and not pipeline.already_greeted_back(dialog_context):
            # Лид написал первым и пока только поздоровался — здороваемся в ответ и спрашиваем, чем помочь.
            await _reply(event, pipeline.GREETING_REPLY_TEXT, lead_id=lead["id"])
            logger.info("GREETING lead=%s: ответили на приветствие", tg_id)
        return  # иначе молчим

    if score_result.band == "very_hot":
        await _escalate(event, lead, dialog_context, score_result, who)
        return

    # тёплый/горячий - касание П5. min_touch_gap_hours здесь НЕ применяется: это живой ответ
    # на входящее сообщение лида (шаг 2 методики - отвечаем на каждое сообщение по баллу), а не
    # проактивный прогрев затихших (шаг 3, daily_warmup_task) - там зазор по-прежнему действует.
    funnel_stage = "интерес"  # PLACEHOLDER: воронка не детализирована пользователем (см. og1/PLAN.md п.6)
    touch, failed = await alerts.arun_llm_step(
        pipeline.generate_touch, score_result.band, funnel_stage, dialog_context,
        async_fn=pipeline.agenerate_touch,
    )
    if failed or not touch:
        await alerts.report_llm_unanswered(who, lead["id"], api_failed=failed)
        return
    await _reply(event, touch, lead_id=lead["id"])
    with db.session() as conn:
        db.record_touch(conn, lead["id"], next_step_idx=0)


async def _close_politely(event, lead, dialog_context: str, who: str) -> None:
    """Лид отказался или вопрос уже решён: одно тёплое завершение вместо молчания, прогрев стоп."""
    closing, failed = await alerts.arun_llm_step(
        pipeline.generate_closing, dialog_context, async_fn=pipeline.agenerate_closing
    )
    if failed or not closing:
        await alerts.report_llm_unanswered(who, lead["id"], api_failed=failed)
        return
    await _reply(event, closing, lead_id=lead["id"])
    with db.session() as conn:
        db.mark_declined(conn, lead["id"])
    logger.info("DECLINED lead=%s: отказ, отправлено вежливое завершение", lead["tg_id"])


async def _answer_trust_doubt(event, lead, dialog_context: str, who: str) -> None:
    """Лид сомневается в лицензии/аккредитации или зовёт нас мошенниками: молчание выглядит как
    признание, поэтому бот спокойно отвечает (нас путают с onlineschool-1.ru) и зовёт менеджера."""
    reply, failed = await alerts.arun_llm_step(
        pipeline.generate_trust_reply, dialog_context, async_fn=pipeline.agenerate_trust_reply
    )
    if failed or not reply:
        await alerts.report_llm_unanswered(who, lead["id"], api_failed=failed)
        return
    await _reply(event, reply, lead_id=lead["id"])
    logger.info("TRUST lead=%s: сомнение в школе, отправлен ответ", lead["tg_id"])
    await alerts.notify_operators(
        f"⚠️ {who} сомневается в школе (лицензия/аккредитация, «мошенники?»). Бот ответил, "
        f"что нас могут путать с onlineschool-1.ru. Загляните в переписку — возможно, стоит подключиться самому."
    )


# Голосовые длиннее не расшифровываем: это минуты работы процессора ради одного сообщения
VOICE_MAX_SECONDS = 300


def _media_kind(event) -> str:
    if event.voice:
        return "голосовое"
    if event.video_note:
        return "видеосообщение"
    if event.sticker:
        return "стикер"
    if event.gif:
        return "GIF"
    if event.photo:
        return "фото"
    if event.video:
        return "видео"
    if event.document:
        return "файл"
    return "вложение"


async def _transcribe(event) -> str | None:
    duration = getattr(event.file, "duration", None) or 0
    if duration > VOICE_MAX_SECONDS:
        return None
    with tempfile.TemporaryDirectory() as tmp:
        path = await event.download_media(file=tmp)
        if not path:
            return None
        return await asyncio.to_thread(voice.transcribe, path)


async def _media_to_text(event, lead, who: str) -> str | None:
    """Сообщение без текста. Голосовое и кружок расшифровываем и дальше обрабатываем как текст.
    Стикер, фото, файл — бот на них не отвечает: ставим пометку в истории и зовём менеджера."""
    kind = _media_kind(event)
    if kind in ("голосовое", "видеосообщение"):
        text = await _transcribe(event)
        if text:
            logger.info("VOICE lead=%s: %s расшифровано (%s симв.)", lead["tg_id"], kind, len(text))
            return f"[{kind}] {text}"
        kind += ", не удалось расшифровать"
    await note_unanswered_media(lead, kind, who)
    return None


async def note_unanswered_media(lead, kind: str, who: str, where: str = "продающего аккаунта") -> None:
    """Вложение, на которое бот не отвечает: пометка в истории и сигнал менеджеру."""
    with db.session() as conn:
        db.append_dialog_context(conn, lead["id"], "лид", f"[{kind}]")
    logger.info("MEDIA lead=%s: %s, бот не отвечает", lead["tg_id"], kind)
    if not lead["manual_mode"]:
        await alerts.notify_operators(
            f"📎 {who} прислал(а) {kind}. Бот на такое не отвечает — посмотрите сами в переписке "
            f"{where} и ответьте, если нужно."
        )


# Автоответ продавца тоже приходит в обработчик исходящих, а его id запоминается только после
# отправки — ждём немного, прежде чем решать, кто написал: бот или менеджер.
AUTO_SENT_SETTLE_SECONDS = 2


async def handle_outgoing(event, catch_up: bool = False) -> None:
    """Сообщение, которое менеджер сам написал лиду с продающего аккаунта (с телефона или компьютера).
    Пишем его в историю диалога, чтобы ИИ знал, с чем менеджер зашёл, и продолжал разговор с этого места.
    catch_up — прогон догонялки: id автоответов прошлого запуска не известны, поэтому то, что уже
    есть в истории (ответ бота или уже записанная реплика менеджера), пропускаем по тексту."""
    text = (event.raw_text or "").strip()
    if not text or str(event.chat_id) == str(CONFIG.operator_chat):
        return
    if not catch_up:
        await asyncio.sleep(AUTO_SENT_SETTLE_SECONDS)
        if runtime.is_auto_sent(event.chat_id, event.id):
            return
    chat = await event.get_chat()
    if getattr(chat, "bot", False) or getattr(chat, "is_self", False):
        return
    with db.session() as conn:
        lead = db.ensure_lead(conn, chat.id, getattr(chat, "username", None))
        db.set_lead_name(conn, lead["id"], db.display_name(chat))
        if catch_up and text in (lead["dialog_context"] or ""):
            return
        db.append_dialog_context(conn, lead["id"], "менеджер", text)
    logger.info("MANAGER lead=%s: сообщение менеджера записано в диалог", chat.id)


async def _take_contact_if_awaited(event, lead, text: str, who: str) -> bool:
    """Лид ответил на «когда и где удобно связаться»: сохраняем в заявку, зовём менеджера, бот
    замолкает. Не похоже на такой ответ — False: сообщение идёт обычным путём (лид мог задать вопрос)."""
    with db.session() as conn:
        order = db.order_awaiting_contact(conn, lead["id"])
    if order is None:
        return False
    if order["contact_draft"]:
        # Контакт уже дал, это ответ на «как к Вам обращаться?». Имя не разобрали — не переспрашиваем,
        # передаём с именем из профиля: специалист уточнит сам.
        with db.session() as conn:
            db.set_lead_real_name(conn, lead["id"], pipeline.name_from_reply(text))
        contact = order["contact_draft"]
    else:
        # История без только что записанной реплики лида — чтобы понять, о чём бот уже спрашивал.
        history = (lead["dialog_context"] or "")
        step = pipeline.contact_step(text, history)
        if step is None:
            return False
        follow_up = {
            "ask_phone": pipeline.PHONE_NUMBER_REQUEST_TEXT,
            "offer_alternatives": pipeline.alternatives_text(_platform(event)),
            "ask_email": pipeline.EMAIL_REQUEST_TEXT,
        }.get(step)
        if follow_up:
            await _reply(event, follow_up, lead_id=lead["id"])
            return True
        if not pipeline.has_phone_or_email(text):
            # «Пишите в сообщении», «только переписка» — номер и имя не спрашиваем: специалист
            # напишет сюда же, в этот мессенджер.
            contact = f"{pipeline.chat_contact(_platform(event), lead['username'])}. Лид: «{text.strip()}»"
            await _hand_off_contact(event, lead, order, contact, who)
            return True
        with db.session() as conn:  # свежая запись: имя из профиля пишется уже после чтения lead
            unnamed = db.lead_person_name(db.get_lead(conn, lead["id"])) is None
            if unnamed:
                db.set_order_contact_draft(conn, order["id"], text)
        if unnamed:
            await _reply(event, pipeline.NAME_REQUEST_TEXT, lead_id=lead["id"])
            return True
        contact = text
    await _hand_off_contact(event, lead, order, contact, who)
    return True


async def _hand_off_contact(event, lead, order, contact: str, who: str) -> None:
    """Контакт собран: в заявку, в Megabitra и карточкой в ленту готовых лидов; бот замолкает."""
    with db.session() as conn:
        db.set_order_contact(conn, order["id"], contact)
        # Дальше разговор ведёт менеджер: бот не отвечает и не прогревает (как «Веду сам»).
        db.set_manual_mode(conn, lead["id"], True)
    logger.info("CONTACT lead=%s order=%s: контакт/время для связи получены", lead["tg_id"], order["id"])
    await _reply(event, pipeline.CONTACT_THANKS_TEXT, lead_id=lead["id"])
    # Карточка с перепиской — в ленту готовых лидов (@BOT_USERNAME). Не дошла (бот не настроен
    # или у него не нажали /start) — хотя бы коротко через ТГ-агента, чтобы лид не потерялся.
    import megabitra
    import ready_bot

    # Сначала в Megabitra — чтобы результат сразу был в карточке. Сбой там карточку не отменяет.
    if megabitra.enabled():
        with db.session() as conn:
            fresh_order, fresh_lead = db.get_order(conn, order["id"]), db.get_lead(conn, lead["id"])
        result = await megabitra.push_lead(fresh_order, fresh_lead)
        with db.session() as conn:
            db.set_megabitra_result(conn, order["id"], result.get("id") if result.get("status") == "ok" else None,
                                    megabitra.describe(result))

    if await ready_bot.send_ready_card(order["id"]) == 0:
        await alerts.notify_operators(
            f"📞 {who} ответил(а), когда и где удобно связаться — заявка №{order['id']} ({order['tariff']}).\n\n"
            f"«{contact}»\n\n"
            "Бот этому лиду больше не отвечает — свяжитесь и ведите диалог сами.\n"
            f"Карточка в @{CONFIG.bot_username} не дошла — нажмите там /start."
        )


NAME_WAIT_MINUTES = 30


async def hand_off_unnamed() -> None:
    """Лид дал контакт, но на «как к Вам обращаться?» молчит — не теряем его: через полчаса
    передаём специалисту с именем из профиля."""
    from datetime import datetime, timedelta, timezone

    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=NAME_WAIT_MINUTES)).isoformat()
    with db.session() as conn:
        waiting = [(o, db.get_lead(conn, o["lead_id"])) for o in db.orders_waiting_name(conn, cutoff)]
    for order, lead in waiting:
        logger.info("CONTACT lead=%s order=%s: имя не назвали, передаём без него", lead["tg_id"], order["id"])
        who = lead["name"] or (f"@{lead['username']}" if lead["username"] else f"ID {lead['tg_id']}")
        await _hand_off_contact(LeadChannel(lead), lead, order, order["contact_draft"], who)


async def _escalate(event, lead, dialog_text: str, score_result: pipeline.ScoreResult, who: str = "",
                    contact_text: str | None = None, promised: bool = False) -> None:
    """contact_text — лид сам сразу прислал контакт (телефон/почту): заявку заводим и сразу передаём
    специалисту, не переспрашивая номер. promised — менеджер сам пообещал передать контакты, лид
    согласился (или лид сказал «только переписка»): contact_text тогда «писать здесь», передаём без
    вопросов про номер и имя."""
    # Лид уже сказал, что звонить нельзя (только переписка), — номер не просим, передаём тг/ВК.
    if not promised and contact_text is None and pipeline.prefers_text(dialog_text):
        promised = True
        contact_text = pipeline.chat_contact(_platform(event), lead["username"]) + " - звонить нельзя, только переписка"
        logger.info("TEXT-ONLY lead=%s: только переписка, передаём без номера", lead["tg_id"])
    # Уже просили номер по открытой заявке — не плодим вторую, просто напоминаем.
    with db.session() as conn:
        pending = db.order_awaiting_contact(conn, lead["id"])
    if pending is not None and promised:
        await _hand_off_contact(event, lead, pending, contact_text, who or f"ID {lead['tg_id']}")
        return
    if pending is not None:
        await _reply(event, pipeline.CALL_REQUEST_AGAIN_TEXT, lead_id=lead["id"])
        return

    extracted, failed = await alerts.arun_llm_step(
        pipeline.extract_order, dialog_text, async_fn=pipeline.aextract_order
    )
    if failed or extracted is None:
        await alerts.report_llm_unanswered(who or f"ID {lead['tg_id']}", lead["id"], api_failed=failed)
        return
    with db.session() as conn:
        order = db.create_order(
            conn,
            lead_id=lead["id"],
            tariff=extracted.tariff_name,
            price=extracted.price,
            department=extracted.department,
            needs_estimator=extracted.needs_estimator,
            summary=extracted.summary,
        )
        db.create_handoff(conn, order["id"], lead["id"], score_result.score, extracted.summary)

    logger.info("ESCALATE lead=%s order=%s tariff=%s", lead["tg_id"], order["id"], extracted.tariff_name)
    if promised:
        await _hand_off_contact(event, lead, order, contact_text, who or f"ID {lead['tg_id']}")
        return
    if contact_text is not None:
        await _take_contact_if_awaited(event, lead, contact_text, who or f"ID {lead['tg_id']}")
        return
    # Для og1 сделку закрывает человек (договор, документы — og1/PLAN.md п.4), поэтому вместо
    # ссылки на бота-кассира просим номер и время для звонка менеджера.
    await _reply(event, pipeline.CALL_REQUEST_TEXT, lead_id=lead["id"])
    await alerts.notify_operators(
        f"🔥 Горячий лид {who or lead['tg_id']} (балл {score_result.score}) — заявка №{order['id']}: "
        f"{extracted.summary}\n\nБот спросил, когда и где удобно связаться, — пришлю ответ."
    )


async def _reply(event, text: str, lead_id: int | None = None) -> None:
    if lead_id is not None:
        with db.session() as conn:
            db.append_dialog_context(conn, lead_id, "бот", text)
    if CONFIG.dry_run:
        logger.info("[DRY_RUN] would reply: %s", text)
        return
    runtime.remember_auto_sent(event.chat_id, await event.reply(text))


# --- ответ тем, кто писал во время сбоя ИИ -------------------------------------------

MISSED_RETRY_EVERY = 300  # с
DIALOG_ROLES = ("лид", "бот", "менеджер")


def last_turn(dialog_context: str) -> tuple[str | None, str]:
    """Кто сказал последнюю реплику и её текст. Многострочная реплика в dialog_context разбита
    на строки, поэтому ищем последнюю строку с ролью и склеиваем всё после неё."""
    lines = (dialog_context or "").split("\n")
    for i in range(len(lines) - 1, -1, -1):
        for role in DIALOG_ROLES:
            prefix = f"{role}: "
            if lines[i].startswith(prefix):
                return role, "\n".join([lines[i][len(prefix):], *lines[i + 1:]]).strip()
    return None, ""


class LeadChannel:
    """Канал ответа для process_lead_text без входящего события: пишет лиду сам (ТГ или очередь VK)."""

    def __init__(self, lead) -> None:
        self.chat_id = lead["tg_id"]
        self.username = lead["username"]
        self.platform = "vk" if int(lead["tg_id"]) < 0 else "tg"

    async def reply(self, text: str):
        return await runtime.send_to_lead(runtime.userbot, self.chat_id, self.username, text)


async def retry_missed_replies() -> list[str]:
    """Отвечает тем, кто писал во время сбоя ИИ и с тех пор ответа не получил. Возвращает, кому ответил.
    Ответ уже не нужен, если последним в диалоге написал бот или менеджер, или лида ведут вручную."""
    answered = []
    for item in alerts.missed_leads():
        with db.session() as conn:
            lead = db.get_lead(conn, item["lead_id"])
        role, text = last_turn(lead["dialog_context"] if lead else "")
        if lead is None or lead["blocked"] or lead["manual_mode"] or role != "лид" or not text:
            alerts.forget_missed(item["lead_id"])
            continue
        # Снимаем до обработки: если ИИ опять упадёт, process_lead_text вернёт лида в список сам
        alerts.forget_missed(item["lead_id"])
        try:
            await process_lead_text(LeadChannel(lead), lead, text, item["who"], saved=True)
        except Exception:
            logger.exception("retry after outage failed lead=%s", lead["tg_id"])
            alerts.remember_missed(lead["id"], item["who"])
            continue
        with db.session() as conn:
            fresh = db.get_lead(conn, lead["id"])
        if last_turn(fresh["dialog_context"])[0] == "бот":
            logger.info("RETRY-AFTER-OUTAGE lead=%s: ответ отправлен", lead["tg_id"])
            answered.append(item["who"])
    return answered


async def missed_replies_task() -> None:
    """Раз в несколько минут: доотправить предупреждения, не дошедшие без связи, и ответить тем,
    кто писал во время сбоя. Без этого человек, который больше не напишет, так и остаётся без ответа."""
    while True:
        await asyncio.sleep(MISSED_RETRY_EVERY)
        try:
            if runtime.userbot is not None and runtime.userbot.is_connected():
                await hand_off_unnamed()
                await contact_reminders.run_once()
            if runtime.userbot is None or not runtime.userbot.is_connected() or not alerts.missed_leads():
                continue
            answered = await retry_missed_replies()
            if answered:
                await alerts.notify_operators(
                    f"↩️ Ответил после сбоя ИИ тем, кто писал, пока он не работал: {', '.join(answered)}."
                )
        except Exception:
            logger.exception("missed replies task failed")


def warmup_silence_days(last_touch_at: str | None) -> int | None:
    if not last_touch_at:
        return None
    last_touch = datetime.fromisoformat(last_touch_at)
    return (datetime.now(timezone.utc) - last_touch).days


async def warmup_once(userbot) -> int:
    """Шаг 3: один проход по затихшим лидам. Возвращает число отправленных касаний."""
    sent = 0
    with db.session() as conn:
        for lead in db.active_leads_for_warmup(conn):
            silence_days = warmup_silence_days(lead["last_touch_at"])
            if silence_days is None:
                continue
            text = pipeline.warmup_step_text(silence_days)
            if text is None:
                continue
            if CONFIG.dry_run or userbot is None:
                logger.info("[DRY_RUN warmup] lead=%s silence=%sd text=%s", lead["tg_id"], silence_days, text)
            else:
                try:
                    await runtime.send_to_lead(userbot, lead["tg_id"], lead["username"], text)
                except Exception:
                    logger.exception("warmup send failed lead=%s, skipping", lead["tg_id"])
                    continue
                logger.info("WARMUP lead=%s silence=%sd step=%s", lead["tg_id"], silence_days, lead["next_step_idx"] + 1)
            db.append_dialog_context(conn, lead["id"], "бот", text)
            db.record_touch(conn, lead["id"], next_step_idx=lead["next_step_idx"] + 1)
            conn.commit()
            sent += 1
    return sent


WARMUP_INTERVAL = timedelta(hours=24)


async def daily_warmup_task(userbot, check_every_seconds: int = 300) -> None:
    """Раз в сутки — проход прогрева. Цикл крутится всегда и смотрит на CONFIG.scheduler_enabled
    на каждом шаге, чтобы напоминания можно было включить из ТГ-агента без перезапуска. Время
    последнего прохода — в meta, чтобы перезапуск процесса не вызывал внеочередную рассылку."""
    if not CONFIG.scheduler_enabled:
        logger.info("scheduler disabled (SCHEDULER_ENABLED=0), warmup waits until it is enabled")
    while True:
        if CONFIG.scheduler_enabled:
            try:
                with db.session() as conn:
                    last = db.get_meta(conn, "warmup_last_run")
                due = last is None or datetime.now(timezone.utc) - datetime.fromisoformat(last) >= WARMUP_INTERVAL
                if due:
                    await warmup_once(userbot)
                    with db.session() as conn:
                        db.set_meta(conn, "warmup_last_run", db.now())
            except Exception:
                logger.exception("daily_warmup_task iteration failed")
        await asyncio.sleep(check_every_seconds)


USERBOT_ALIVE_KEY = "userbot_alive_at"
# start() может зависнуть навсегда (например, после обрыва сети или сдвига часов) — обрываем
# по таймауту и пробуем снова, не трогая остальные части процесса.
USERBOT_START_TIMEOUT = 120
USERBOT_RETRY_DELAYS = (15, 30, 60, 120, 300)
HEARTBEAT_SECONDS = 60
CATCH_UP_MAX = timedelta(days=2)


async def userbot_heartbeat() -> None:
    """Раз в минуту отмечаем, что продавец на связи: догонялка после перезапуска начнёт с этого места."""
    while True:
        with db.session() as conn:
            db.set_meta(conn, USERBOT_ALIVE_KEY, datetime.now(timezone.utc).isoformat())
        await asyncio.sleep(HEARTBEAT_SECONDS)


async def catch_up_missed(userbot, alive_at: str | None) -> int:
    """Личные сообщения, пришедшие, пока процесс был выключен (перезапуск, сбой). Telethon со
    StringSession их после старта не присылает, поэтому проходим по свежим диалогам сами.
    Дважды не отвечаем: входящие отсекает last_in_msg_id, исходящие — сверка с историей."""
    if not alive_at:
        return 0  # первый запуск с догонялкой: точки отсчёта ещё нет
    now = datetime.now(timezone.utc)
    since = max(datetime.fromisoformat(alive_at) - timedelta(seconds=2 * HEARTBEAT_SECONDS), now - CATCH_UP_MAX)
    handled = 0
    try:
        async for dialog in userbot.iter_dialogs(limit=100):
            if not dialog.is_user or dialog.date is None or dialog.date < since:
                continue  # закреплённые диалоги идут первыми, поэтому не break, а continue
            entity = dialog.entity
            if getattr(entity, "bot", False) or getattr(entity, "is_self", False):
                continue
            missed = []
            async for message in userbot.iter_messages(entity, limit=30):
                if message.date < since:
                    break
                missed.append(message)
            for message in reversed(missed):
                if getattr(message, "action", None) is not None:
                    continue  # служебные: «вступил в чат», звонки и т.п.
                if message.out:
                    await handle_outgoing(message, catch_up=True)
                else:
                    await handle_incoming(message, source="dm")
                handled += 1
    except Exception:
        logger.exception("catch-up: проход по пропущенным сообщениям упал")
    logger.info("CATCH-UP: просмотрено сообщений с %s: %s", since.isoformat(timespec="seconds"), handled)
    return handled


def build_userbot() -> TelegramClient | None:
    from telegram_transport import client_options

    if not (CONFIG.tg_api_id and CONFIG.tg_api_hash):
        return None
    if CONFIG.tg_string_session:
        from telethon.sessions import StringSession

        return TelegramClient(StringSession(CONFIG.tg_string_session), CONFIG.tg_api_id, CONFIG.tg_api_hash,
                              **client_options())
    return TelegramClient("og1_userbot", CONFIG.tg_api_id, CONFIG.tg_api_hash, **client_options())


async def backfill_lead_names(userbot) -> None:
    """Имена лидам, заведённым до появления поля name (для карточек готовых лидов)."""
    with db.session() as conn:
        leads = db.leads_without_name(conn)
    filled = 0
    for lead in leads:
        try:
            entity = await userbot.get_entity(lead["tg_id"])
        except Exception:
            continue  # нет в кэше аккаунта — имя подтянется со следующим сообщением
        with db.session() as conn:
            db.set_lead_name(conn, lead["id"], db.display_name(entity))
        filled += 1
    if leads:
        logger.info("имена лидов: заполнено %s из %s", filled, len(leads))


async def run_userbot_forever(userbot, retry_delays: tuple[int, ...] = USERBOT_RETRY_DELAYS) -> None:
    """Держит продающий аккаунт на связи. Обрыв сети больше не гасит весь процесс (ботов меню и
    CRM): переподключаемся с растущей паузой, а после восстановления догоняем пропущенные
    сообщения с момента последнего heartbeat."""
    attempt = 0
    names_filled = False
    while True:
        heartbeat = None
        connected_at = None
        try:
            await asyncio.wait_for(userbot.start(phone=CONFIG.tg_phone or None), USERBOT_START_TIMEOUT)
            connected_at = asyncio.get_running_loop().time()
            logger.info("userbot на связи")
            with db.session() as conn:
                alive_at = db.get_meta(conn, USERBOT_ALIVE_KEY)
            await catch_up_missed(userbot, alive_at)
            if not names_filled:
                await backfill_lead_names(userbot)
                names_filled = True
            heartbeat = asyncio.ensure_future(userbot_heartbeat())
            await userbot.run_until_disconnected()
            logger.warning("userbot отключился — переподключаемся")
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            logger.error("userbot не подключился за %s с", USERBOT_START_TIMEOUT)
        except Exception:
            logger.exception("userbot потерял связь")
        finally:
            if heartbeat is not None:
                heartbeat.cancel()
                await asyncio.gather(heartbeat, return_exceptions=True)
            try:
                await asyncio.wait_for(userbot.disconnect(), 10)
            except (ConnectionError, OSError, asyncio.TimeoutError):
                logger.warning("userbot: закрытие соединения после сетевого сбоя")
        if connected_at is not None and asyncio.get_running_loop().time() - connected_at >= 60:
            attempt = 0
        delay = retry_delays[min(attempt, len(retry_delays) - 1)]
        attempt += 1
        logger.info("userbot: повторное подключение через %s с", delay)
        await asyncio.sleep(delay)


async def main() -> None:
    from telegram_transport import poll_bot

    with db.session() as conn:
        catcher_service.prepare_queue(conn)

    cashier_bot = bot_module.build_bot() if CONFIG.cashier_bot_active else None
    userbot = build_userbot()

    tasks = [daily_warmup_task(userbot), reminders.run_forever(cashier_bot, userbot), missed_replies_task(),
             site_prices.refresh_task(), catcher_daily.run_forever(), catcher_service.analysis_worker(),
             catcher_service.resume_interrupted_tg_fetch(), alerts.delivery_worker()]
    import analytics_google
    tasks.append(analytics_google.run_forever())

    if userbot is not None:

        @userbot.on(events.NewMessage(incoming=True, func=lambda e: e.is_private))
        async def _on_dm(event):
            await handle_incoming(event, source="dm")

        @userbot.on(events.NewMessage(outgoing=True, func=lambda e: e.is_private))
        async def _on_outgoing_dm(event):
            await handle_outgoing(event)

        @userbot.on(events.NewMessage(incoming=True, func=lambda e: e.is_group))
        async def _on_group(event):
            await handle_incoming(event, source="group")

        runtime.userbot = userbot
        tasks.append(run_userbot_forever(userbot))
    else:
        logger.warning("TG_API_ID/TG_API_HASH не заданы — userbot не запущен")

    # @BOT_USERNAME: лента готовых лидов (+ старый бот-кассир, если его включили обратно).
    if CONFIG.bot_token:
        import ready_bot
        from aiogram import Dispatcher

        feed_bot = cashier_bot or bot_module.build_bot()
        runtime.ready_bot = feed_bot
        if cashier_bot is not None:
            from bot import router_dp as feed_dp
            runtime.cashier_bot_enabled = True
        else:
            feed_dp = Dispatcher()
        feed_dp.include_router(ready_bot.router)
        tasks.append(poll_bot(feed_dp, feed_bot))
    else:
        logger.warning("BOT_TOKEN не задан — лента готовых лидов не запущена")

    if CONFIG.agent_bot_token:
        import agent_bot

        if not CONFIG.agent_allowed_ids:
            logger.warning("AGENT_ALLOWED_IDS пуст — агент будет отвечать всем только подсказкой с их ID")
        tasks.append(poll_bot(agent_bot.agent_dp, agent_bot.build_agent_bot()))
    else:
        logger.info("AGENT_BOT_TOKEN не задан — ТГ-агент не запущен")

    # Диалоги продаж в личке VK: тот же продавец, транспорт — браузер (vk_messenger.py).
    # Цикл крутится всегда и смотрит на VK_SALES_ENABLED на каждом тике (по умолчанию выкл).
    import vk_messenger

    tasks.append(vk_messenger.run_forever(vk_messenger.Hooks(process=process_lead_text,
                                                             note_media=note_unanswered_media)))

    config = uvicorn.Config(crm_app, host=CONFIG.crm_host, port=CONFIG.crm_port, log_level="info")
    server = uvicorn.Server(config)
    tasks.append(server.serve())

    # SIGTERM гасят только uvicorn и aiogram, а run_until_disconnected ждёт вечно — поэтому
    # при завершении любой части останавливаем остальные, иначе процесс виснет и launchd
    # не может его перезапустить.
    # Фоновые циклы при SCHEDULER_ENABLED=0 завершаются сразу — это нормально; сигнал к остановке —
    # завершение CRM (uvicorn ловит SIGTERM) или падение любой задачи.
    running = [asyncio.ensure_future(t) for t in tasks]
    server_task = running[-1]
    try:
        pending = set(running)
        while pending:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            failed = [t for t in done if not t.cancelled() and t.exception()]
            for t in failed:
                logger.error("задача упала, останавливаем процесс", exc_info=t.exception())
            if failed or server_task in done:
                break
    finally:
        for t in running:
            t.cancel()
        await asyncio.gather(*running, return_exceptions=True)
        if userbot is not None:
            await userbot.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
