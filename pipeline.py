"""Скоринг П1, генерация касания П5, извлечение заказа, ответ о статусе, ориентир.

Балл скоринга нигде не персистится (см. `materials/Гайд по скорингу лидов.md`: "балл - фильтр
на входящем, а не картотека") - используется только в моменте обработки сообщения.
"""
from __future__ import annotations

import asyncio
import re

from dataclasses import dataclass

import catalog
import kp
import llm
from prompts import (
    REQUEST_ESSENCE_PROMPT_OG1,
    BUSINESS_CONTEXT_OG1,
    CLOSING_PROMPT_OG1,
    TRUST_REPLY_PROMPT_OG1,
    HEURISTIC_SCORE_KEYWORDS,
    ORIENTIR_TEMPLATE,
    SCORING_SYSTEM_PROMPT,
    STATUS_ANSWER_TEMPLATE,
    MANAGER_STYLE_OG1,
    TEMPLATE_A_OG1,
    WARMUP_STEP_TEXTS_OG1,
)

SCORE_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "score": {"type": "integer", "minimum": 0, "maximum": 100},
        "band": {"type": "string", "enum": ["cold", "warm_low", "warm", "hot", "very_hot"]},
        "reasoning": {"type": "string"}, "refusal": {"type": "boolean"},
        "trust_doubt": {"type": "boolean"}, "greeting": {"type": "boolean"},
    },
    "required": ["score", "band", "reasoning", "refusal", "trust_doubt", "greeting"],
}

BAND_BY_RANGE = [
    (0, 19, "cold"),
    (20, 39, "warm_low"),
    (40, 59, "warm"),
    (60, 79, "hot"),
    (80, 100, "very_hot"),
]

STATUS_MARKERS = ("статус", "мой заказ", "моя заявка", "мою заявку", "где мой", "что с моей заявкой")


@dataclass
class ScoreResult:
    score: int
    band: str
    reasoning: str
    source: str  # 'llm' | 'heuristic'
    refusal: bool = False  # лид отказался / вопрос уже решён — вежливо закрываем диалог
    trust_doubt: bool = False  # лид сомневается в лицензии/аккредитации или считает нас мошенниками
    greeting: bool = False  # лид только поздоровался — отвечаем приветствием, а не молчим


def band_for_score(score: int) -> str:
    for low, high, band in BAND_BY_RANGE:
        if low <= score <= high:
            return band
    return "cold"


# Номер телефона в свободном тексте: +7 (999) 123-45-67, 89991234567, +995 555 12 34 56 и т.п.
PHONE_RE = re.compile(r"\+?\d[\d\s()\-]{8,}\d")


def extract_phone(text: str) -> str | None:
    """Первый похожий на телефон фрагмент (10-15 цифр) или None. Даты и время сюда не попадают:
    в них меньше 10 цифр."""
    for match in PHONE_RE.finditer(text or ""):
        digits = re.sub(r"\D", "", match.group())
        if 10 <= len(digits) <= 15:
            return match.group().strip()
    return None


# Тексты в стиле менеджера (prompts.MANAGER_STYLE_OG1): коротко, «Вы» с большой буквы.
# Сначала просим телефон; не хочет звонок — предлагаем тг или почту (решение менеджера 2026-09-28).
CALL_REQUEST_TEXT = (
    "Отлично! Подскажите, пожалуйста, номер телефона и в какое время Вам удобно, "
    "чтобы специалист позвонил и обсудил всё более детально."
)
CALL_REQUEST_AGAIN_TEXT = "Подскажите, пожалуйста, номер телефона и удобное время, чтобы специалист с Вами связался."
PHONE_NUMBER_REQUEST_TEXT = "Хорошо, напишите, пожалуйста, номер телефона, по которому Вам удобно позвонить."
ALTERNATIVES_TEXT = "Хорошо, тогда можно связаться здесь, в тг, или по почте - как Вам удобнее?"
# Тот же вопрос лиду, который пишет в личку VK (vk_messenger.py): «здесь» — это ВК, а не тг.
ALTERNATIVES_TEXT_VK = "Хорошо, тогда можно связаться здесь, в ВК, или по почте - как Вам удобнее?"


def alternatives_text(platform: str = "tg") -> str:
    return ALTERNATIVES_TEXT_VK if platform == "vk" else ALTERNATIVES_TEXT
EMAIL_REQUEST_TEXT = "Хорошо, напишите, пожалуйста, адрес почты."
# Имя в профиле непонятное (ник, эмодзи, «Мама Димы») — спрашиваем перед передачей специалисту.
NAME_REQUEST_TEXT = "И подскажите, пожалуйста, как к Вам обращаться?"
GREETING_REPLY_TEXT = "Здравствуйте! Подскажите, пожалуйста, чем могу помочь? Подбираете школу для ребёнка?"
CONTACT_THANKS_TEXT = "Хорошо, передаю Ваши контакты специалисту по данному направлению, он с Вами свяжется."

EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
PHONE_REFUSAL_MARKERS = (
    "не звон", "без звон", "не хочу по телефон", "не по телефон", "не удобно говорить",
    "неудобно говорить", "не могу говорить", "не хочу давать", "не дам номер", "без номер",
    "не люблю звон", "лучше не звон", "лучше напиш", "лучше перепис", "только перепис",
    "только в перепис", "в переписке", "нет возможности звон", "нет возможности говор", "не смогу звон",
    "не смогу говор", "без звонк", "плохая связь", "связь плох", "плохо со связью", "плохой связ",
    "телефонный разговор невозможен", "разговор, к сожалению, невозможен",
    "лучше пис", "лучше в сообщ", "лучше сообщени", "лучше в тг", "лучше в телеграм", "пишите лучше",
    "удобнее пис", "удобнее перепис", "удобнее в перепис", "удобнее в сообщ", "удобнее сообщени",
)

# Мессенджеры и почта: способ связи без номера телефона.
_MESSENGER_MARKERS = ("телеграм", "telegram", "тг", "здесь", "сюда", "ватсап", "вотсап", "вацап",
                      "whatsapp", "вайбер", "viber", "max", "почт", "email", "e-mail", "вконтакт", "в вк",
                      "сообщени", "перепис", "пишите", "напишите", "в чат")

# Ответ на «когда и где удобно связаться» без номера: канал связи или время.
CONTACT_MARKERS = (
    "телеграм", "telegram", "тг", "здесь", "сюда", "в этом чате", "в личк", "сообщени", "перепис",
    "пишите", "напишите",
    "ватсап", "вотсап", "вацап", "whatsapp", "вайбер", "viber", "max", "вконтакт", "в вк",
    "звон", "номер", "почт", "email", "e-mail",
    "утр", "днём", "днем", "вечер", "обед", "после", "будн", "выходн", "завтра", "сегодня",
    "понедельник", "вторник", "сред", "четверг", "пятниц", "суббот", "воскресен", "любое время",
)
TIME_RE = re.compile(r"\b\d{1,2}[:.]\d{2}\b|\b(?:в|с|до|после)\s+\d{1,2}\b")


def _mentions(text: str, markers) -> bool:
    lowered = f" {text.lower()} "
    return any(re.search(rf"(?<![а-яa-z]){re.escape(m)}", lowered) for m in markers)


def contact_step(text: str, dialog_context: str) -> str | None:
    """Что делать с ответом лида на просьбу о контакте. dialog_context — история ДО этого ответа.
    'done' — контакт есть, передаём специалисту; 'ask_phone' / 'offer_alternatives' / 'ask_email' —
    уточняем; None — это не ответ про контакт (вопрос и т.п.), пусть отвечает бот как обычно."""
    lowered = text.lower()
    refuses_phone = any(m in lowered for m in PHONE_REFUSAL_MARKERS)
    if not refuses_phone and not looks_like_contact(text):
        return None
    if extract_phone(text) or EMAIL_RE.search(text):
        return "done"
    offered = ALTERNATIVES_TEXT in (dialog_context or "") or ALTERNATIVES_TEXT_VK in (dialog_context or "")
    # Звонить нельзя («только переписка», «пишите в сообщении») — передаём специалисту переписку
    # в этом же мессенджере, не переспрашивая номер.
    if refuses_phone:
        return "done"
    if _mentions(text, ("почт", "email", "e-mail", "мейл", "имейл")):
        return "done" if EMAIL_REQUEST_TEXT in (dialog_context or "") else "ask_email"
    if _mentions(text, _MESSENGER_MARKERS):
        return "done"
    # Только время / «звоните» без номера: один раз просим номер, потом предлагаем тг или почту.
    if PHONE_NUMBER_REQUEST_TEXT not in (dialog_context or ""):
        return "ask_phone"
    return "done" if offered else "offer_alternatives"


# Согласие на предложение бота связаться со специалистом — сразу к сбору контакта, без оглядки
# на балл: ИИ-оценка «да» бывает и 70, а человек уже согласился.
_YES_MARKERS = ("да", "давайте", "давай", "можно", "хорошо", "конечно", "ок", "окей", "ok", "удобно",
                "согласна", "согласен", "звоните", "позвоните", "пусть позвонит", "было бы здорово",
                "интересно", "не против", "го", "угу", "ага", "спасибо", "жду", "буду ждать",
                "договорились", "отлично", "пусть напишет")
_NO_MARKERS = ("нет", "не надо", "не нужно", "не сейчас", "пока не", "позже", "потом", "сам посмотр",
               "сама посмотр", "не звон", "подумаю", "не удобно", "неудобно")


def accepted_specialist_offer(dialog_before: str, text: str) -> bool:
    """Последняя реплика бота предлагала связь со специалистом, а лид коротко согласился."""
    lines = [l for l in (dialog_before or "").splitlines() if l.strip()]
    last = next((l for l in reversed(lines) if l.startswith(("бот:", "менеджер:"))), "")
    offer = last.lower()
    if "?" not in offer or not ("специалист" in offer or "позвон" in offer or "созвон" in offer):
        return False
    answer = f" {text.lower().strip()} "
    if "?" in text:
        return False
    # «Лучше писать» на «удобно, если позвонит?» — согласие, только без звонка (номер не спросим).
    if any(m in answer for m in PHONE_REFUSAL_MARKERS) and _mentions(text, _MESSENGER_MARKERS + ("писать",)):
        return True
    if any(m in answer for m in _NO_MARKERS):
        return False
    return any(re.search(rf"(?<![а-яa-z]){re.escape(m)}(?![а-яa-z])", answer) for m in _YES_MARKERS)


def manager_promised_handoff(dialog_before: str) -> bool:
    """Последним написал менеджер и сам пообещал передать контакты специалисту («я тогда передам
    ваши контакты специалисту…»). Согласие лида тогда — не повод спрашивать номер: передаём сразу."""
    lines = [l for l in (dialog_before or "").splitlines() if l.strip()]
    last = next((l for l in reversed(lines) if l.startswith(("бот:", "менеджер:"))), "")
    if not last.startswith("менеджер:"):
        return False
    said = last.lower()
    return "переда" in said and ("контакт" in said or "специалист" in said)


def prefers_text(dialog_context: str) -> bool:
    """Лид где-то в диалоге сказал, что звонить нельзя и общаться он может только перепиской."""
    said, role = [], None
    for line in (dialog_context or "").splitlines():  # многострочная реплика — продолжение предыдущей роли
        for r in ("лид", "бот", "менеджер"):
            if line.startswith(f"{r}: "):
                role = r
        if role == "лид":
            said.append(line.lower())
    return any(m in " ".join(said) for m in PHONE_REFUSAL_MARKERS)


def has_phone_or_email(text: str) -> bool:
    return bool(extract_phone(text or "") or EMAIL_RE.search(text or ""))


def chat_contact(platform: str, username: str | None) -> str:
    """Контакт для специалиста, когда лид договорился о переписке без номера."""
    where = "в ВК" if platform == "vk" else (f"в тг @{username}" if username else "в тг")
    return f"Писать здесь, {where} - так договорились с менеджером"


def sent_contact_unasked(text: str) -> bool:
    """В сообщении есть телефон или почта — лид сам оставил контакт для связи."""
    return bool(extract_phone(text) or EMAIL_RE.search(text or ""))


def looks_like_contact(text: str) -> bool:
    """Лида попросили о времени и канале связи — похоже ли сообщение на такой ответ.
    Номер телефона — всегда да. Без номера вопрос («а сколько стоит?») — нет: на него ответит бот."""
    if extract_phone(text) or EMAIL_RE.search(text or ""):
        return True
    if "?" in text:
        return False
    lowered = f" {text.lower()} "
    if TIME_RE.search(lowered):
        return True
    return any(re.search(rf"(?<![а-яa-z]){re.escape(m)}", lowered) for m in CONTACT_MARKERS)


def is_status_question(text: str) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in STATUS_MARKERS)


def _heuristic_score(text: str) -> int:
    lowered = text.lower()
    best = 0
    for phrase, score in HEURISTIC_SCORE_KEYWORDS.items():
        if phrase in lowered:
            best = max(best, score)
    return best


def score_message(text: str) -> ScoreResult:
    system_prompt = SCORING_SYSTEM_PROMPT.format(business_context=BUSINESS_CONTEXT_OG1)
    result = llm.call_json(system_prompt, text, schema=SCORE_SCHEMA)
    return _score_result(result, text)


def _score_result(result, text: str) -> ScoreResult:
    if result is not None:
        score = max(0, min(100, int(result.get("score", 0))))
        return ScoreResult(
            score=score,
            # Бэнд — только по баллу: ИИ бывает ставит 82 и «hot», и лид не доходит до эскалации.
            band=band_for_score(score),
            reasoning=str(result.get("reasoning", "")),
            source="llm",
            refusal=bool(result.get("refusal", False)),
            trust_doubt=bool(result.get("trust_doubt", False)),
            greeting=bool(result.get("greeting", False)),
        )
    score = _heuristic_score(text)
    return ScoreResult(score=score, band=band_for_score(score), reasoning="эвристика по ключевым словам", source="heuristic")


def we_replied(dialog_text: str) -> bool:
    """В диалоге уже есть ответ бота или менеджера — значит, с лидом уже поздоровались."""
    return any(line.startswith(("бот:", "менеджер:")) for line in dialog_text.split("\n"))


def already_greeted_back(dialog_text: str) -> bool:
    """Последний наш ответ — уже приветствие: на второе «здравствуйте» подряд не здороваемся снова."""
    ours = [l for l in dialog_text.split("\n") if l.startswith(("бот:", "менеджер:"))]
    return bool(ours) and ours[-1] == f"бот: {GREETING_REPLY_TEXT}"


def _touch_prompt(band: str, funnel_stage: str, dialog_text: str) -> str:
    if we_replied(dialog_text):
        greeting_rule = ("Ты продолжаешь разговор от его лица: не здоровайся и не представляйся заново, не повторяй "
                         "уже сказанное, отвечай на то, что лид сказал в ответ на слова менеджера.")
    else:
        greeting_rule = ("Лид написал нам первым, ему ещё никто не ответил: начни сообщение с «Здравствуйте!» "
                         "и сразу ответь по сути его вопроса.")
    system_prompt = (
        f"{TEMPLATE_A_OG1}\n\n{MANAGER_STYLE_OG1}\n\nЭтап воронки лида: {funnel_stage}. Бэнд готовности: {band}.\n\n"
        f"АКТУАЛЬНЫЕ ТАРИФЫ И ЦЕНЫ og1 (реальные факты; цифры - только если лид спросил о стоимости):\n"
        f"{catalog.tariff_price_summary()}\n\n"
        "Напиши одно короткое сообщение лиду (1-3 предложения) в стиле менеджера выше. "
        "Если лид спрашивает про тарифы или цену - НАЗОВИ конкретные тарифы и цену из списка выше: "
        "класс известен - цену для этого класса (со скидкой - скажи, до какого числа она действует), "
        "не известен - цену «от» (не уклоняйся к менеджеру вместо ответа). Если про стоимость не "
        "спрашивал - цены не называй. Не выдумывай цифры и условия акций, которых нет в списке выше.\n\n"
        "Реплики «менеджер» в диалоге - это живой менеджер og1, который пишет с этого же аккаунта. "
        + greeting_rule
    )
    return system_prompt


def generate_touch(band: str, funnel_stage: str, dialog_text: str) -> str | None:
    generated = llm.call_text(_touch_prompt(band, funnel_stage, dialog_text), dialog_text)
    return _touch_result(generated)


def _touch_result(generated):
    if generated:
        return generated
    return None


def generate_closing(dialog_text: str) -> str | None:
    """Короткое тёплое завершение диалога после отказа; None, если ИИ не ответил (шаблон не шлём)."""
    return llm.call_text(f"{TEMPLATE_A_OG1}\n\n{MANAGER_STYLE_OG1}\n\n{CLOSING_PROMPT_OG1}", dialog_text)


def generate_trust_reply(dialog_text: str) -> str | None:
    """Ответ на сомнение в лицензии/аккредитации; None, если ИИ не ответил (шаблон не шлём)."""
    return llm.call_text(f"{TEMPLATE_A_OG1}\n\n{MANAGER_STYLE_OG1}\n\n{TRUST_REPLY_PROMPT_OG1}", dialog_text)


def warmup_step_text(silence_days: int) -> str | None:
    """Шаг 3 ТЗ: подбирает текст следующего шага прогрева по порогу тишины."""
    if silence_days >= 7:
        return WARMUP_STEP_TEXTS_OG1[7]
    if silence_days >= 3:
        return WARMUP_STEP_TEXTS_OG1[3]
    if silence_days >= 1:
        return WARMUP_STEP_TEXTS_OG1[1]
    return None


@dataclass
class ExtractedOrder:
    tariff_name: str
    price: float | None
    department: str
    needs_estimator: bool
    summary: str


def extract_order(dialog_text: str) -> ExtractedOrder | None:
    """Шаг 4.1 ТЗ: определяет позицию заказа из диалога. Не хранит сырой текст лида —
    только короткую нейтральную сводку для CRM/оператора."""
    tariff = catalog.find_tariff(dialog_text)
    estimate = kp.estimate_from_dialog(dialog_text) if tariff and tariff.name == "Индивидуальные репетиторы" else None
    return _extract_order(tariff, estimate)


def _extract_order(tariff, estimate) -> ExtractedOrder | None:
    if tariff and tariff.name == "Индивидуальные репетиторы" and llm.thread_call_failed():
        return None
    if tariff is None:
        return ExtractedOrder(
            tariff_name="не определён",
            price=None,
            department="приёмная_комиссия",
            needs_estimator=True,
            summary="Тариф не удалось определить из диалога - требуется уточнение менеджера.",
        )

    department = catalog.route_department(tariff)
    if tariff.name == "Индивидуальные репетиторы":
        return ExtractedOrder(
            tariff_name=tariff.name,
            price=estimate.price,
            department=department,
            needs_estimator=estimate.needs_estimator,
            summary=(
                f"Репетитор: {estimate.subjects} предм., {estimate.hours_per_week} ч/нед, "
                f"{estimate.weeks} нед."
            ),
        )

    return ExtractedOrder(
        tariff_name=tariff.name,
        price=catalog.current_min_price(tariff),
        department=department,
        needs_estimator=False,
        summary=f"Тариф «{tariff.name}» ({tariff.format}).",
    )


def orientir_price(dialog_text: str) -> str | None:
    """Read-only ориентир для тёплого лида, спрашивающего цену кастома (репетитор), без заявки."""
    estimate = kp.estimate_from_dialog(dialog_text)
    if estimate is None:
        return None
    return ORIENTIR_TEMPLATE.format(price=estimate.price)


def status_answer(tariff: str, status: str) -> str:
    return STATUS_ANSWER_TEMPLATE.format(tariff=tariff, status=status)


# --- имя лида для специалиста и Megabitra ------------------------------------------

_NAME_WORD_RE = re.compile(r"[А-ЯЁA-Z][а-яёa-z]+(?:-[А-ЯЁA-Z][а-яёa-z]+)?")
# Слова, которые пишут в имени профиля или в ответе, но это не имя
_NOT_NAMES = {
    "мама", "папа", "мамочка", "бабушка", "дедушка", "семья", "родитель", "родители", "admin", "user",
    "меня", "зовут", "я", "это", "мое", "моё", "имя", "можно", "просто", "да", "нет", "ок", "хорошо",
    "спасибо", "здравствуйте", "добрый", "день", "вечер", "утро", "привет", "обращаться", "ко", "мне",
}
# «Мама Димы», «Семья Ивановых» — это не имя того, кто пишет: спрашиваем
_FAMILY_WORDS = {"мама", "папа", "мамочка", "бабушка", "дедушка", "семья", "родитель", "родители"}


def _name_words(text: str, any_case: bool = False) -> list[str]:
    words = []
    for token in re.split(r"[\s,;/|]+", text or ""):
        word = re.sub(r"^[^\wЁё]+|[^\wЁё]+$", "", token)  # эмодзи и знаки по краям
        if word.isupper() and len(word) > 1 or any_case:
            word = "-".join(part.capitalize() for part in word.split("-"))
        if _NAME_WORD_RE.fullmatch(word) and word.lower() not in _NOT_NAMES:
            words.append(word)
    return words


def clean_name(raw: str | None) -> str | None:
    """Имя из профиля → «Фамилия Имя»: первые два слова, похожие на имя. В профиле бывает вся семья
    («Шарафутдинова Марьям Шарафутдинов Ахмадгарей … (@nick)») — берём только первого человека.
    Ничего похожего на имя (ник, цифры, эмодзи) — None: имя надо спросить."""
    text = re.sub(r"\([^)]*\)|@\w+", " ", raw or "")
    if any(w.strip(".,!").lower() in _FAMILY_WORDS for w in text.split()):
        return None
    words = _name_words(text)
    return " ".join(words[:2]) or None


def name_from_reply(text: str) -> str | None:
    """Имя из ответа на «как к Вам обращаться?»: «меня зовут анна» → «Анна»."""
    if "?" in (text or ""):  # вопрос, а не имя
        return None
    first = re.split(r"[,.!;\n]", text or "", maxsplit=1)[0]
    words = _name_words(first, any_case=True)
    return " ".join(words[:2]) if words and len(first.split()) <= 5 else None


def summarize_request(dialog_text: str) -> str | None:
    """Суть запроса клиента в 2-3 предложениях — в комментарий Megabitra вместо всей переписки."""
    if not (dialog_text or "").strip():
        return None
    return llm.call_text(REQUEST_ESSENCE_PROMPT_OG1, dialog_text[-6000:], max_tokens=400)


# Async sales entry points share conversions/prompts with the legacy sync API.
# Codex inference uses its cancellable async adapter in the owning task.
async def ascore_message(text: str) -> ScoreResult:
    prompt = SCORING_SYSTEM_PROMPT.format(business_context=BUSINESS_CONTEXT_OG1)
    return _score_result(await llm.acall_json(prompt, text, schema=SCORE_SCHEMA), text)


async def agenerate_touch(band: str, funnel_stage: str, dialog_text: str) -> str | None:
    prompt = await asyncio.to_thread(_touch_prompt, band, funnel_stage, dialog_text)
    return _touch_result(await llm.acall_text(prompt, dialog_text))


async def agenerate_closing(dialog_text: str) -> str | None:
    return await llm.acall_text(f"{TEMPLATE_A_OG1}\n\n{MANAGER_STYLE_OG1}\n\n{CLOSING_PROMPT_OG1}", dialog_text)


async def agenerate_trust_reply(dialog_text: str) -> str | None:
    return await llm.acall_text(f"{TEMPLATE_A_OG1}\n\n{MANAGER_STYLE_OG1}\n\n{TRUST_REPLY_PROMPT_OG1}", dialog_text)


async def aextract_order(dialog_text: str) -> ExtractedOrder | None:
    tariff = catalog.find_tariff(dialog_text)
    estimate = await kp.aestimate_from_dialog(dialog_text) if tariff and tariff.name == "Индивидуальные репетиторы" else None
    return await asyncio.to_thread(_extract_order, tariff, estimate)
