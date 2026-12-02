"""Меню ТГ-агента: постоянные кнопки разделов внизу чата + инлайн-кнопки внутри разделов.

Разделы: Сводка, Лиды, Ловец, Заявки, Аналитика, Система, Помощь. Всё, что не нажатие кнопки, уходит
в свободный диалог с моделью (agent_bot.chat_router). Действия, которые что-то меняют
(смена статуса заявки, боевой режим, напоминания), всегда идут через подтверждение.
"""
from __future__ import annotations

import asyncio
import html
import logging
import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from aiogram import Bot, F, Router
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BotCommand,
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)

import analytics
import analytics_xlsx
import catcher_db
import db
import llm
import gdocs
import runtime
import vk_browser
import vk_messenger
from config import CONFIG, save_env_value

logger = logging.getLogger(__name__)

router = Router(name="agent_menu")

BTN_SUMMARY = "📊 Сводка"
BTN_LEADS = "🔥 Лиды"
BTN_CATCHER = "🎣 Ловец"
BTN_ORDERS = "📋 Заявки"
BTN_ANALYTICS = "📈 Аналитика"
BTN_SYSTEM = "⚙️ Система"
BTN_HELP = "❓ Помощь"
MENU_BUTTONS = {BTN_SUMMARY, BTN_LEADS, BTN_CATCHER, BTN_ORDERS, BTN_ANALYTICS, BTN_SYSTEM, BTN_HELP}

LIST_LIMIT = 10
DIALOG_LINES_IN_CARD = 8
DIALOG_LINE_MAX = 300

BOT_COMMANDS = [
    BotCommand(command="menu", description="Показать меню"),
    BotCommand(command="summary", description="Сводка за сегодня"),
    BotCommand(command="analytics", description="Аналитика по чатам"),
    BotCommand(command="new", description="Начать разговор заново"),
    BotCommand(command="help", description="Что умеет бот"),
]


def main_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_SUMMARY), KeyboardButton(text=BTN_LEADS)],
            [KeyboardButton(text=BTN_CATCHER), KeyboardButton(text=BTN_ORDERS)],
            [KeyboardButton(text=BTN_ANALYTICS), KeyboardButton(text=BTN_SYSTEM), KeyboardButton(text=BTN_HELP)],
        ],
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder="Выберите раздел или напишите вопрос",
    )


def allowed(user_id: int | None) -> bool:
    return user_id is not None and user_id in CONFIG.agent_allowed_ids


def _kb(*rows: list[InlineKeyboardButton]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[r for r in rows if r])


def _btn(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


def _url_btn(text: str, url: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, url=url)


def _e(value) -> str:
    return html.escape(str(value if value is not None else ""), quote=False)


def _fmt_dt(value: str | None) -> str:
    if not value:
        return "—"
    try:
        return datetime.fromisoformat(value).astimezone().strftime("%d.%m %H:%M")
    except ValueError:
        return value


def _fmt_posted(value: str | None) -> str:
    """Когда автор написал сообщение в чате: ISO-дата (TG, VK через браузер) или unix-время строкой (VK API)."""
    if not value:
        return "дата неизвестна"
    try:
        posted = datetime.fromtimestamp(int(value), timezone.utc) if value.isdigit() else datetime.fromisoformat(value)
    except ValueError:
        return value
    if posted.tzinfo is None:  # старые строки VK без пояса — время московское, как на стене
        posted = posted.replace(tzinfo=ZoneInfo(vk_browser.VK_TIMEZONE))
    days = (datetime.now(timezone.utc) - posted).days
    ago = "сегодня" if days == 0 else "вчера" if days == 1 else f"{days} дн. назад"
    return f"{posted.astimezone().strftime('%d.%m.%Y %H:%M')} ({ago})"


def _today_start_utc() -> str:
    local_midnight = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
    return local_midnight.astimezone(timezone.utc).isoformat()


def _score_badge(score: int | None) -> str:
    if score is None:
        return "—"
    if score >= db.HOT_SCORE:
        return f"🔥 {score}"
    if score >= 50:
        return f"🟠 {score}"
    if score >= 20:
        return f"🟡 {score}"
    return f"⚪ {score}"


def _lead_name(lead) -> str:
    if db.is_vk_lead(lead):
        return f"VK · {lead['name'] or lead['vk_path'] or lead['vk_id']}"
    return f"@{lead['username']}" if lead["username"] else f"ID {lead['tg_id']}"


def _status_label(status: str) -> str:
    return db.STATUS_LABELS.get(status, status)


def _price(price) -> str:
    return f"{price:,.0f} ₽".replace(",", " ") if price else "по запросу"


# --- Сводка -----------------------------------------------------------------------------

def summary_data() -> dict:
    since = _today_start_utc()
    with db.session() as conn:
        catcher_db.migrate(conn)
        one = lambda sql, *p: conn.execute(sql, p).fetchone()[0] or 0  # noqa: E731
        data = {
            "new_leads": one("SELECT COUNT(*) FROM leads WHERE first_seen_at >= ?", since),
            "active_leads": one("SELECT COUNT(*) FROM leads WHERE last_seen_at >= ?", since),
            "hot_today": one(
                "SELECT COUNT(*) FROM leads WHERE last_score >= ? AND last_score_at >= ?", db.HOT_SCORE, since
            ),
            "new_orders": one("SELECT COUNT(*) FROM orders WHERE created_at >= ?", since),
            "blocked": one("SELECT COUNT(*) FROM leads WHERE blocked = 1"),
            "candidates_today": one("SELECT COUNT(*) FROM catch_candidates WHERE created_at >= ?", since),
            "candidates_new": catcher_db.count_candidates(conn)["new"],
            "open_orders": {
                r["status"]: r["n"]
                for r in conn.execute("SELECT status, COUNT(*) n FROM orders WHERE closed = 0 GROUP BY status")
            },
        }
    return data


def render_summary() -> tuple[str, InlineKeyboardMarkup]:
    d = summary_data()
    orders = ", ".join(f"{_status_label(s)} — {n}" for s, n in d["open_orders"].items()) or "нет"
    text = (
        f"<b>📊 Сводка за сегодня</b> ({datetime.now().strftime('%d.%m')})\n\n"
        f"<b>Продажи</b>\n"
        f"• Новых людей написало: {d['new_leads']}\n"
        f"• Диалогов сегодня: {d['active_leads']}\n"
        f"• Горячих (80+): {d['hot_today']}\n"
        f"• Новых заявок: {d['new_orders']}\n"
        f"• Открытые заявки: {_e(orders)}\n\n"
        f"<b>Ловец лидов</b>\n"
        f"• Найдено сегодня: {d['candidates_today']}\n"
        f"• Ждут, чтобы вы написали: {d['candidates_new']}\n"
    )
    if d["blocked"]:
        text += f"\n⛔ Заблокировано защитой: {d['blocked']}"
    kb = _kb(
        [_btn("🔥 Горячие", "leads:hot"), _btn("🆕 Кандидаты", "cat:cand:0")],
        [_btn("📋 Заявки", "menu:orders"), _btn("🔄 Обновить", "menu:summary")],
    )
    return text, kb


# --- Лиды -------------------------------------------------------------------------------

def render_leads_menu() -> tuple[str, InlineKeyboardMarkup]:
    text = (
        "<b>🔥 Лиды</b> — люди, которые пишут продающему аккаунту.\n\n"
        "Балл 0–100 — насколько человек готов к покупке: 🔥 80+ горячий (бот передаёт менеджеру), "
        "🟠 50–79, 🟡 20–49 бот прогревает, ⚪ до 20 бот молчит."
    )
    kb = _kb(
        [_btn("🔥 Горячие (80+)", "leads:hot")],
        [_btn("💬 Последние диалоги", "leads:recent")],
        [_btn("⛔ Заблокированные", "leads:blocked")],
    )
    return text, kb


def render_leads_list(kind: str) -> tuple[str, InlineKeyboardMarkup]:
    with db.session() as conn:
        if kind == "hot":
            rows, title, empty = db.list_hot_leads(conn, LIST_LIMIT), "🔥 Горячие лиды", "Горячих лидов пока нет."
        elif kind == "blocked":
            rows, title, empty = (
                db.list_blocked_leads(conn)[:LIST_LIMIT], "⛔ Заблокированные",
                "Заблокированных нет — защита ни на кого не срабатывала.",
            )
        else:
            rows, title, empty = db.list_recent_leads(conn, LIST_LIMIT), "💬 Последние диалоги", "Пока никто не писал."
    if not rows:
        return f"<b>{title}</b>\n\n{empty}", _kb([_btn("« Лиды", "menu:leads")])
    text = f"<b>{title}</b>\nНажмите на человека, чтобы открыть карточку."
    buttons = [
        [_btn(f"{_lead_name(l)} · {_score_badge(l['last_score'])} · {_fmt_dt(l['last_seen_at'])}", f"lead:{l['id']}")]
        for l in rows
    ]
    buttons.append([_btn("« Лиды", "menu:leads")])
    return text, InlineKeyboardMarkup(inline_keyboard=buttons)


def lead_details(lead_id: int) -> dict | None:
    with db.session() as conn:
        lead = db.get_lead(conn, lead_id)
        if lead is None:
            return None
        order = db.latest_order_for_lead(conn, lead_id)
    lines = [l for l in (lead["dialog_context"] or "").split("\n") if l][-DIALOG_LINES_IN_CARD:]
    return {"lead": lead, "order": order, "dialog": lines}


def render_lead_card(lead_id: int, note: str = "") -> tuple[str, InlineKeyboardMarkup]:
    info = lead_details(lead_id)
    if info is None:
        return "Лид не найден.", _kb([_btn("« Лиды", "menu:leads")])
    lead, order = info["lead"], info["order"]
    source = "группа" if lead["source"] == "group" else ("личка VK" if db.is_vk_lead(lead) else "личка")
    parts = [
        f"<b>{_e(_lead_name(lead))}</b>",
        f"Балл: {_score_badge(lead['last_score'])} (оценён {_fmt_dt(lead['last_score_at'])})",
        f"Откуда: {source} · шаг прогрева: {lead['next_step_idx']}/3",
        f"Первый контакт: {_fmt_dt(lead['first_seen_at'])} · последнее сообщение: {_fmt_dt(lead['last_seen_at'])}",
    ]
    if db.is_vk_lead(lead):
        parts.append(f"Профиль VK: {_e(db.vk_profile_url(lead))}")
    elif not lead["username"]:
        parts.append(f"Telegram-ID: <code>{lead['tg_id']}</code> (у человека нет username — найдите его в чатах аккаунта)")
    if order is not None:
        closed = " (закрыта)" if order["closed"] else ""
        parts.append(f"Заявка #{order['id']}: {_e(order['tariff'])}, {_status_label(order['status'])}{closed}")
    if lead["blocked"]:
        parts.append(f"⛔ Заблокирован: {_e(lead['block_reason'] or 'без причины')}")
    if lead["manual_mode"]:
        parts.append("🙋 Диалог ведёте вы — бот этому человеку не отвечает и не прогревает")
    if info["dialog"]:
        parts.append("\n<b>Последние сообщения</b>")
        for line in info["dialog"]:
            short = line if len(line) <= DIALOG_LINE_MAX else line[:DIALOG_LINE_MAX] + "…"
            parts.append(f"— {_e(short)}")
    if note:
        parts.insert(0, note + "\n")
    rows = []
    if db.is_vk_lead(lead):
        rows.append([_url_btn("✉️ Открыть диалог в VK", f"https://vk.com/im/convo/{lead['vk_id']}")])
    elif lead["username"]:
        rows.append([_url_btn("✉️ Открыть в Telegram", f"https://t.me/{lead['username']}")])
    if order is not None:
        rows.append([_btn(f"📋 Заявка #{order['id']}", f"ord:{order['id']}")])
    if lead["blocked"]:
        rows.append([_btn("🔓 Разблокировать", f"lead_unblock:{lead['id']}")])
    if lead["manual_mode"]:
        rows.append([_btn("🤖 Вернуть диалог боту", f"lead_manual:{lead['id']}:off")])
    else:
        rows.append([_btn("🙋 Веду сам (бот молчит)", f"lead_manual:{lead['id']}:on")])
    rows.append([_btn("« Лиды", "menu:leads")])
    return "\n".join(parts), InlineKeyboardMarkup(inline_keyboard=rows)


# --- Ловец ------------------------------------------------------------------------------

# Чаты, от которых ждём ссылку после нажатия «➕ Добавить чат» (живёт до перезапуска — этого хватает)
_awaiting_source: set[int] = set()


# vk.ru — новый домен VK (vk.com туда перенаправляет); www. срезается раньше
VK_PREFIXES = ("vk.com/", "m.vk.com/", "vk.ru/", "m.vk.ru/")


def _vk_chat_link(rest: str) -> str | None:
    """Беседа VK: im/convo/2000000001 или старый вид im?sel=c1 → https://vk.com/im/convo/<peer_id>.
    Личные диалоги (peer_id меньше 2e9) не берём — ловец читает только групповые беседы."""
    m = re.match(r"im/convo/(\d+)", rest)
    if m:
        peer = int(m.group(1))
    else:
        m = re.match(r"im/?\?(?:.*&)?sel=c(\d+)", rest)
        if not m:
            return None
        peer = vk_browser.CHAT_PEER_BASE + int(m.group(1))
    return vk_browser.chat_url(peer) if peer > vk_browser.CHAT_PEER_BASE else None


def parse_source_link(text: str) -> tuple[str, str] | None:
    """Ссылка/упоминание группы → (платформа, нормализованная ссылка на сам чат) или None.
    Ссылку на сообщение (t.me/chat/123) сводим к чату; приглашения (t.me/+..., joinchat,
    vk.me/join/...) не поддерживаем — по ним служебный аккаунт не прочитает чат, пока в него не
    вступит. Беседа VK — ссылка vk.com/im/convo/<peer_id> из браузера ловца, где он уже участник."""
    raw = text.strip().split()[0].strip(",;()<>\"'«»") if text.strip() else ""
    if raw.startswith("@") and len(raw) > 1:
        return "tg", f"https://t.me/{raw[1:]}"
    link = raw.removeprefix("https://").removeprefix("http://").removeprefix("www.")
    for prefix in ("t.me/", "telegram.me/"):
        if link.startswith(prefix):
            name = link[len(prefix):].split("/")[0].split("?")[0]
            if not name or name.startswith("+") or name in ("joinchat", "c", "s"):
                return None
            return "tg", f"https://t.me/{name}"
    for prefix in VK_PREFIXES:
        if link.startswith(prefix):
            rest = link[len(prefix):]
            if rest == "im" or rest.startswith(("im/", "im?")):
                chat = _vk_chat_link(rest)
                return ("vk", chat) if chat else None
            name = rest.split("/")[0].split("?")[0].split("#")[0]
            # Ссылка на пост (vk.com/wall-123_45) → само сообщество club123
            wall = re.fullmatch(r"wall-(\d+)_\d+", name)
            if wall:
                name = f"club{wall.group(1)}"
            return ("vk", f"https://vk.com/{name}") if name else None
    return None


def _looks_like_link(token: str) -> bool:
    return token.startswith("@") or any(m in token for m in ("t.me/", "telegram.me/", "vk.com/", "vk.ru/", "vk.me/", "http"))


def add_sources_from_text(text: str) -> dict[str, list[str]]:
    """Все ссылки из сообщения (через пробел, запятую или с новой строки) → добавлены / уже были /
    не распознаны. Обычные слова между ссылками («Чат родителей: ...», нумерация) пропускаем."""
    result: dict[str, list[str]] = {"added": [], "duplicates": [], "invalid": []}
    tokens = [t for t in re.split(r"[\s,;]+", text) if t]
    with db.session() as conn:
        catcher_db.migrate(conn)
        known = {s["url"].rstrip("/").lower() for s in catcher_db.list_sources(conn)}
        for token in tokens:
            if not _looks_like_link(token):
                continue
            parsed = parse_source_link(token)
            if parsed is None:
                result["invalid"].append(token)
                continue
            platform, url = parsed
            if url.lower() in known:
                result["duplicates"].append(url)
                continue
            catcher_db.add_source(conn, platform, url)
            known.add(url.lower())
            result["added"].append(url)
    return result


def describe_added(result: dict[str, list[str]]) -> str:
    parts = []
    if result["added"]:
        parts.append(f"✅ Добавлено чатов: {len(result['added'])}")
    if result["duplicates"]:
        parts.append("Уже были подключены: " + ", ".join(result["duplicates"]))
    if result["invalid"]:
        parts.append(
            "Не получилось добавить: " + ", ".join(result["invalid"])
            + "\n(нужна ссылка на открытую группу вида https://t.me/название или сообщество VK "
            "вида https://vk.com/название; ссылки-приглашения t.me/+... не подходят)"
        )
        if any("vk.me/join" in t or "/im" in t for t in result["invalid"]):
            parts.append(
                "Беседа VK: ссылка-приглашение vk.me/join/… не подходит. Сначала вступите в беседу "
                "аккаунтом ловца в его браузере (.venv/bin/python vk_browser_login.py), откройте беседу "
                "и пришлите адрес из строки браузера вида https://vk.com/im/convo/2000000001. "
                "Список бесед аккаунта со ссылками: .venv/bin/python vk_browser.py chats"
            )
    return "\n".join(parts) or "Не нашёл в сообщении ни одной ссылки на чат."


def add_source_from_text(text: str) -> tuple[bool, str]:
    result = add_sources_from_text(text)
    return bool(result["added"]), describe_added(result)


def render_catcher_menu() -> tuple[str, InlineKeyboardMarkup]:
    import catcher_service

    with db.session() as conn:
        catcher_db.migrate(conn)
        counts = catcher_db.count_candidates(conn)
        sources = [s for s in catcher_db.list_sources(conn) if s["enabled"]]
    tg = sum(1 for s in sources if s["platform"] == "tg")
    vk = len(sources) - tg
    running = [catcher_service.PLATFORM_NAMES[p] for p in catcher_service.PLATFORMS if catcher_service.is_running(p)]
    text = (
        "<b>🎣 Ловец лидов</b>\n\n"
        f"Подключено чатов: {len(sources)} (Telegram {tg}, ВКонтакте {vk})\n"
        f"Кандидатов, кому ещё не писали: {counts['new']}"
        + (f"\n⏳ Сейчас идёт обход: {', '.join(running)}" if running else "")
        + "\n\nTelegram и ВКонтакте обходятся отдельно и могут идти одновременно."
        + "\nДобавить чат или поставить на паузу — кнопка «📚 Чаты»."
    )
    kb = _kb(
        [_btn("📄 Обойти всё и прислать документ", "cat:rundoc")],
        [_btn("▶️ Обойти Telegram", "cat:runtg"), _btn("▶️ Обойти ВК", "cat:runvk")],
        [_btn("▶️ Обойти всё", "cat:runall"), _btn("🎯 Обойти один", "cat:pick")],
        [_btn(f"🎯 Кандидаты ({counts['new']})", "cat:cand:0")],
        [_btn("📄 Собрать документ", "cat:doc"), _btn("📚 Чаты", "cat:sources")],
    )
    return text, kb


# Чатов бывает сотня: всё сразу не влезает ни в сообщение (4096 символов), ни в клавиатуру (100 кнопок).
SOURCES_PAGE_SIZE = 15


def _page_nav(prefix: str, page: int, pages: int) -> list:
    nav = []
    if page > 0:
        nav.append(_btn("⏮ Назад", f"{prefix}:p:{page - 1}"))
    if pages > 1:
        nav.append(_btn(f"{page + 1} / {pages}", f"{prefix}:p:{page}"))
    if page < pages - 1:
        nav.append(_btn("Дальше ⏭", f"{prefix}:p:{page + 1}"))
    return nav


def _source_short(source) -> str:
    label = catcher_db.source_label(source)
    return label.replace("https://", "")


def render_sources(pick: bool, page: int = 0) -> tuple[str, InlineKeyboardMarkup]:
    with db.session() as conn:
        catcher_db.migrate(conn)
        sources = catcher_db.list_sources(conn)
        if pick:
            sources = [s for s in sources if s["enabled"]]
        stats = {s["id"]: catcher_db.source_stats(conn, s["id"]) for s in sources}
    if not sources:
        return (
            "Чатов пока нет. Нажмите «➕ Добавить чат» и пришлите ссылку на открытую группу.",
            _kb([_btn("➕ Добавить чат", "cat:add")], [_btn("« Ловец", "menu:catcher")]),
        )
    pages = (len(sources) + SOURCES_PAGE_SIZE - 1) // SOURCES_PAGE_SIZE
    page = max(0, min(page, pages - 1))
    first = page * SOURCES_PAGE_SIZE
    chunk = list(enumerate(sources, 1))[first:first + SOURCES_PAGE_SIZE]
    if pick:
        rows = [
            [_btn(f"{n}. {'TG' if s['platform'] == 'tg' else 'VK'} · {_source_short(s)[:40]}", f"cat:run:{s['id']}")]
            for n, s in chunk
        ]
        nav = _page_nav("cat:pick", page, pages)
        if nav:
            rows.append(nav)
        rows.append([_btn("« Ловец", "menu:catcher")])
        return f"<b>🎯 Какой чат обойти?</b> (всего {len(sources)})", InlineKeyboardMarkup(inline_keyboard=rows)
    enabled = sum(1 for s in sources if s["enabled"])
    lines = [f"<b>📚 Подключённые чаты</b> — всего {len(sources)}, включено {enabled}\n"]
    rows = []
    for n, s in chunk:
        st = stats[s["id"]]
        state = "✅" if s["enabled"] else "⏸"
        title = catcher_db.source_label(s)
        title = "" if title == s["url"] else title
        lines.append(
            f"{n}. {state} {_e(title + ' — ' if title else '')}{_e(s['url'])}\n"
            f"    сообщений: {st['total'] or 0}, проверен: {_fmt_dt(s['last_checked_at'])}"
        )
        rows.append([_btn(
            f"{n}. {'⏸ На паузу' if s['enabled'] else '▶️ Включить'}",
            f"cat:toggle:{s['id']}:{page}",
        )])
    nav = _page_nav("cat:sources", page, pages)
    if nav:
        rows.append(nav)
    rows.append([_btn("➕ Добавить чат", "cat:add")])
    rows.append([_btn("« Ловец", "menu:catcher")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


def render_candidate(offset: int, note: str = "", only_high: bool = False) -> tuple[str, InlineKeyboardMarkup]:
    """Карточка одного нового кандидата. Показываются только точные (см. catcher_db.VISIBLE_SQL);
    only_high оставлен ради старых кнопок с суффиксом :h в уже отправленных сообщениях."""
    mode = ":h" if only_high else ""
    with db.session() as conn:
        catcher_db.migrate(conn)
        counts = catcher_db.count_candidates(conn)
        total = counts["new"]
        offset = max(0, min(offset, max(total - 1, 0)))
        rows = catcher_db.list_candidates(
            conn, status="new", limit=1, offset=offset
        )
    if not rows:
        empty = "Новых кандидатов нет — все разобраны. Запустите обход чатов, чтобы найти ещё."
        kb = _kb([_btn("▶️ Обойти все чаты", "cat:runall")], [_btn("« Ловец", "menu:catcher")])
        return (note + "\n\n" if note else "") + empty, kb
    c = rows[0]
    author = catcher_db.author_label(c)
    text = (
        (note + "\n\n" if note else "")
        + f"<b>Кандидат {offset + 1} из {total}</b>\n"
        f"<b>{_e(author)}</b>\n\n"
        f"<b>Когда написал:</b> {_fmt_posted(c['posted_at'])}\n"
        f"<b>Что написал:</b> «{_e(c['quote'])}»\n\n"
        f"<b>Почему это лид:</b> {_e(c['reason'])}\n\n"
        f"<b>Вариант первого сообщения</b> (нажмите, чтобы скопировать):\n<code>{_e(c['opener_text'])}</code>"
    )
    vk = c["source_platform"] == "vk"
    links = []
    if c["message_url"]:
        if vk and vk_browser.is_chat_url(c["message_url"]):
            label = "💬 Беседа VK"
        else:
            label = "💬 Комментарий в VK" if vk else "💬 Сообщение в чате"
        links.append(_url_btn(label, c["message_url"]))
    # tg://user не открывается кнопкой у всех, поэтому в личку — только по http-ссылке
    lead_link = catcher_db.author_link(c)
    if lead_link and lead_link.startswith("http"):
        links.append(_url_btn("👤 Написать в личку", lead_link))
    nav = [_btn("✅ Написал", f"cat:done:{c['id']}:{offset}{mode}")]
    # VK: бот сам отправит заготовку из вашего аккаунта (vk_messenger.queue_first_message)
    if vk and CONFIG.vk_sales_enabled and vk_messenger.first_target(c["author_username"]) and c["opener_text"]:
        nav.insert(0, _btn("🤖 Написать в ВК", f"cat:vksend:{c['id']}:{offset}{mode}"))
    if offset + 1 < total:
        nav.append(_btn("⏭ Дальше", f"cat:cand:{offset + 1}{mode}"))
    back = []
    if offset > 0:
        back.append(_btn("⏮ Назад", f"cat:cand:{offset - 1}{mode}"))
    back.append(_btn("« Ловец", "menu:catcher"))
    return text, _kb(links, nav,
                     [_btn("❌ Не подходит", f"cat:reject:{c['id']}:{offset}{mode}")], back)


def render_doc_menu() -> tuple[str, InlineKeyboardMarkup]:
    if not gdocs.available():
        return (
            "Google Docs не подключён — см. инструкцию docs/google-docs-setup.md в папке проекта.",
            _kb([_btn("« Ловец", "menu:catcher")]),
        )
    return "<b>📄 Какой документ собрать?</b>", _kb(
        [_btn("Кому ещё не писали", "cat:mkdoc:new:0")],
        [_btn("Все за 7 дней", "cat:mkdoc:all:7"), _btn("Все за 30 дней", "cat:mkdoc:all:30")],
        [_btn("« Ловец", "menu:catcher")],
    )


# --- Аналитика --------------------------------------------------------------------------

ANALYTICS_PERIODS = [(7, "7 дней"), (30, "30 дней"), (0, "Всё время")]
ANALYTICS_PLATFORMS = [("all", "Все"), ("tg", "ТГ"), ("vk", "ВК")]


def _pct(x: float) -> str:
    return f"{x * 100:.0f}%"


def analytics_report(days: int, plat: str) -> analytics.Report:
    since, until = analytics.period_bounds(days or None)
    with db.session() as conn:
        return analytics.compute(conn, since, until, None if plat == "all" else plat)


def render_analytics(days: int = 30, plat: str = "all", note: str = "") -> tuple[str, InlineKeyboardMarkup]:
    r = analytics_report(days, plat)
    t = r.totals["all"]
    lines = ["<b>📈 Аналитика по чатам</b>", f"{_e(r.period_label())}\n"]
    lines += [f"Чатов подключено: {t.enabled_chats} (всего в списке: {t.chats})",
              f"Чатов с диалогами за период: {t.chats_with_dialogs}"]
    if t.started == 0:
        lines.append("За этот период диалогов не начато.")
    else:
        lines += [
            f"Начато диалогов: {t.started}",
            f"Ответили: {t.replied} ({_pct(t.reply_rate)})",
            f"Лидов (заказ с контактом): {t.leads} ({_pct(t.lead_rate)})",
        ]
        if plat == "all":
            for key, label in (("tg", "ТГ"), ("vk", "ВК")):
                x = r.totals[key]
                lines.append(f"· {label}: {x.started} → {x.replied} → {x.leads}")
        best = [c for c in r.chats if c.leads][:5]
        if best:
            lines.append("\n<b>🏆 Больше всего лидов</b>")
            lines += [f"{c.leads} из {c.started} · {_e(catcher_db.source_label({'title': c.title, 'url': c.url}))}" for c in best]
        dead = sorted((c for c in r.chats if c.leads == 0 and c.started >= 3), key=lambda c: -c.started)[:5]
        if dead:
            lines.append("\n<b>💤 Много диалогов, лидов нет</b>")
            lines += [f"{c.started} диал., ответили {c.replied} · {_e(catcher_db.source_label({'title': c.title, 'url': c.url}))}" for c in dead]
    if note:
        lines.append(f"\n{note}")

    def mark(active: bool, text: str) -> str:
        return f"✓ {text}" if active else text

    rows = [
        [_btn(mark(d == days, name), f"an:v:{d}:{plat}") for d, name in ANALYTICS_PERIODS],
        [_btn(mark(p == plat, name), f"an:v:{days}:{p}") for p, name in ANALYTICS_PLATFORMS],
    ]
    rows.append([_btn("📥 Скачать таблицу", f"an:xls:{days}:{plat}")])
    import analytics_google
    google = analytics_google.state()
    if google.get("url"):
        rows.append([_url_btn("🌐 Аналитика в Google — всё время и месяц", google["url"])])
        if google.get("last_success_at"):
            lines.append(f"\nGoogle-таблица обновлена: {_fmt_dt(google['last_success_at'])}")
        if google.get("phase") == "error":
            lines.append("⚠️ Последнее обновление Google не завершилось; сохранена предыдущая версия.")
    return "\n".join(lines), _kb(*rows)


# --- Заявки -----------------------------------------------------------------------------

def render_orders_menu() -> tuple[str, InlineKeyboardMarkup]:
    with db.session() as conn:
        counts = {
            r["status"]: r["n"]
            for r in conn.execute("SELECT status, COUNT(*) n FROM orders WHERE closed = 0 GROUP BY status")
        }
    total = sum(counts.values())
    text = f"<b>📋 Заявки</b>\n\nОткрытых заявок: {total}. Выберите этап:"
    rows = [
        [_btn(f"{_status_label(s)} ({counts.get(s, 0)})", f"ord:list:{i}")]
        for i, s in enumerate(db.ORDER_STATUSES) if s != "зачислен"
    ]
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def render_orders_list(status_idx: int) -> tuple[str, InlineKeyboardMarkup]:
    status = db.ORDER_STATUSES[status_idx]
    with db.session() as conn:
        rows = db.list_open_orders_by_status(conn, status, LIST_LIMIT)
    if not rows:
        return f"<b>{_status_label(status)}</b>\n\nНа этом этапе заявок нет.", _kb([_btn("« Заявки", "menu:orders")])
    buttons = [
        [_btn(
            f"#{o['id']} · {'@' + o['lead_username'] if o['lead_username'] else 'ID ' + str(o['lead_tg_id'])} · {o['tariff'][:25]}",
            f"ord:{o['id']}",
        )]
        for o in rows
    ]
    buttons.append([_btn("« Заявки", "menu:orders")])
    return f"<b>{_status_label(status)}</b> — нажмите на заявку:", InlineKeyboardMarkup(inline_keyboard=buttons)


def render_order_card(order_id: int, note: str = "") -> tuple[str, InlineKeyboardMarkup]:
    with db.session() as conn:
        o = db.get_order_with_lead(conn, order_id)
    if o is None:
        return "Заявка не найдена.", _kb([_btn("« Заявки", "menu:orders")])
    who = f"@{o['lead_username']}" if o["lead_username"] else f"ID {o['lead_tg_id']}"
    parts = [
        f"<b>Заявка #{o['id']}</b>",
        f"Кто: {_e(who)}",
        f"Тариф: {_e(o['tariff'])}",
        f"Стоимость: {_price(o['price'])}",
        f"Этап: <b>{_status_label(o['status'])}</b>" + (" (закрыта)" if o["closed"] else ""),
        f"Создана: {_fmt_dt(o['created_at'])} · обновлена: {_fmt_dt(o['updated_at'])}",
    ]
    if o["needs_estimator"]:
        parts.append("⚠️ Цену нужно поставить вручную")
    if o["summary"]:
        parts.append(f"\n<b>Суть:</b> {_e(o['summary'])}")
    if note:
        parts.insert(0, note + "\n")
    rows = []
    nxt = db.next_status(o["status"])
    if nxt and not o["closed"]:
        rows.append([_btn(f"➡️ Перевести в «{_status_label(nxt)}»", f"ord:adv:{o['id']}")])
    if o["lead_username"]:
        rows.append([_url_btn("✉️ Написать в Telegram", f"https://t.me/{o['lead_username']}")])
    rows.append([_btn("👤 Карточка лида", f"lead:{o['lead_id']}"), _btn("« Заявки", "menu:orders")])
    return "\n".join(parts), InlineKeyboardMarkup(inline_keyboard=rows)


def render_order_confirm(order_id: int) -> tuple[str, InlineKeyboardMarkup]:
    with db.session() as conn:
        o = db.get_order(conn, order_id)
    if o is None or db.next_status(o["status"]) is None:
        return render_order_card(order_id)
    nxt = _status_label(db.next_status(o["status"]))
    notify = "Лиду придёт уведомление о новом статусе." if not CONFIG.dry_run else "Тестовый режим — лиду ничего не уйдёт."
    return (
        f"Перевести заявку #{order_id} из «{_status_label(o['status'])}» в «{nxt}»?\n{notify}",
        _kb([_btn("✅ Да, перевести", f"ord:advok:{order_id}"), _btn("Отмена", f"ord:{order_id}")]),
    )


# --- Система ----------------------------------------------------------------------------

def system_status() -> dict:
    userbot = runtime.userbot
    uptime = datetime.now(timezone.utc) - runtime.started_at
    return {
        "userbot_connected": bool(userbot is not None and userbot.is_connected()),
        "userbot_configured": bool(CONFIG.tg_api_id and CONFIG.tg_api_hash),
        "cashier_bot": runtime.cashier_bot_enabled,
        "llm": CONFIG.llm_backend == "codex_cli",
        "llm_provider": "Codex CLI · подписка" if CONFIG.llm_backend == "codex_cli" else "неизвестный backend",
        "agent_llm": CONFIG.agent_llm_backend == "codex_cli",
        "agent_llm_provider": {"codex_cli": "Codex CLI · подписка"}.get(
            CONFIG.agent_llm_backend, "неизвестный backend"),
        "google_docs": gdocs.available(),
        "catcher_tg": bool(CONFIG.catcher_tg_string_session),
        # VK читается через API по токену или браузером после vk_browser_login.py
        "vk": bool(CONFIG.vk_access_token) or vk_browser.session_ready(),
        "vk_sales_enabled": CONFIG.vk_sales_enabled,
        "vk_sales": vk_messenger.STATUS,
        "dry_run": CONFIG.dry_run,
        "scheduler_enabled": CONFIG.scheduler_enabled,
        "group_reply_mode": CONFIG.group_reply_mode,
        "started_at": runtime.started_at.isoformat(),
        "uptime_hours": round(uptime.total_seconds() / 3600, 1),
        "crm_url": f"http://{CONFIG.crm_host}:{CONFIG.crm_port}",
    }


def _vk_sales_line(s: dict) -> str:
    """Диалоги продаж в личке VK (vk_messenger.py): включены ли, когда был опрос, ошибки."""
    st = s["vk_sales"]
    if not s["vk_sales_enabled"]:
        return "⚪ Диалоги в VK: выкл (VK_SALES_ENABLED=0 в .env)"
    with db.session() as conn:
        until = vk_browser.pause_until(conn)
    if until:
        return (f"⛔ Диалоги в VK на паузе до {vk_browser.msk(until)} МСК: VK запросил проверку. "
                "Ожидающие сообщения сохранены.")
    if st.halted:
        return f"⛔ Диалоги в VK ОСТАНОВЛЕНЫ: {_e(st.halted)}"
    mark = "⚠️" if st.last_error or not st.last_ok_at else "✅"
    line = f"{mark} Диалоги в VK: попытка опроса {_fmt_dt(st.last_poll_at) if st.last_poll_at else 'ещё не было'}"
    line += f", успешный опрос {_fmt_dt(st.last_ok_at) if st.last_ok_at else 'ещё не подтверждён'}"
    line += f", лидов в белом списке: {st.dialogs}"
    if st.skipped_busy:
        line += f", пропущено тиков (браузер занят ловцом): {st.skipped_busy}"
    if st.last_error:
        line += f"\n   ⚠️ последняя ошибка: {_e(st.last_error[:200])}"
    return line


def render_system(note: str = "") -> tuple[str, InlineKeyboardMarkup]:
    s = system_status()
    ok = lambda flag: "✅" if flag else "❌"  # noqa: E731
    if s["userbot_connected"]:
        userbot = "✅ Продающий аккаунт подключён"
    elif s["userbot_configured"]:
        userbot = "❌ Продающий аккаунт НЕ подключён — нужен перезапуск"
    else:
        userbot = "❌ Продающий аккаунт не настроен"
    lines = [
        "<b>⚙️ Состояние системы</b>\n",
        userbot,
        f"{ok(s['cashier_bot'])} Бот передачи заявок",
        f"{ok(s['llm'])} ИИ продавца ({s['llm_provider']})",
        f"{ok(s['agent_llm'])} ИИ агента ({s['agent_llm_provider']})",
        f"{ok(s['google_docs'])} Google Docs",
        f"{ok(s['catcher_tg'])} Ловец: Telegram · {ok(s['vk'])} VK",
        _vk_sales_line(s),
        f"✅ CRM: {s['crm_url']}",
        f"Работает с {_fmt_dt(s['started_at'])} ({s['uptime_hours']} ч)\n",
        "<b>Режимы</b>",
        ("🟢 Боевой режим: ВКЛ — бот реально отвечает людям" if not s["dry_run"]
         else "⚪ Боевой режим: ВЫКЛ — бот только пишет в лог, людям ничего не уходит"),
        ("🟢 Напоминания затихшим: ВКЛ" if s["scheduler_enabled"] else "⚪ Напоминания затихшим: ВЫКЛ"),
        f"Ответы в группах: {'выкл' if s['group_reply_mode'] == 'off' else s['group_reply_mode']} (меняется в .env)",
    ]
    if note:
        lines.insert(0, note + "\n")
    extra = [[_btn("▶️ Возобновить VK", "sys:vkresume")]] if s["vk_sales"].halted else []
    kb = _kb(
        *extra,
        [_btn("⏸ Выключить боевой режим" if not s["dry_run"] else "▶️ Включить боевой режим",
              f"sys:dry:{'on' if not s['dry_run'] else 'off'}")],
        [_btn("⏸ Выключить напоминания" if s["scheduler_enabled"] else "▶️ Включить напоминания",
              f"sys:sch:{'off' if s['scheduler_enabled'] else 'on'}")],
        [_btn("🔄 Обновить", "menu:system")],
    )
    return "\n".join(lines), kb


# Для dry: 'on' = включить тестовый режим (DRY_RUN=1), 'off' = выключить его (боевой режим)
TOGGLES = {
    "dry": {
        "env": "DRY_RUN", "attr": "dry_run",
        "confirm": {
            "on": "Выключить боевой режим? Бот перестанет отвечать людям и будет только писать в лог.",
            "off": "Включить боевой режим? Бот начнёт РЕАЛЬНО отвечать людям в Telegram.",
        },
        "done": {"on": "⏸ Боевой режим выключен.", "off": "▶️ Боевой режим включён."},
    },
    "sch": {
        "env": "SCHEDULER_ENABLED", "attr": "scheduler_enabled",
        "confirm": {
            "on": "Включить напоминания? Бот сам будет писать затихшим лидам (через 1, 3 и 7 дней) "
                  "и напоминать о незавершённых заявках.",
            "off": "Выключить напоминания затихшим лидам?",
        },
        "done": {"on": "▶️ Напоминания включены.", "off": "⏸ Напоминания выключены."},
    },
}


def apply_toggle(kind: str, value: str) -> str:
    spec = TOGGLES[kind]
    flag = value == "on"
    setattr(CONFIG, spec["attr"], flag)
    save_env_value(spec["env"], "1" if flag else "0")
    return spec["done"][value]


HELP_TEXT = (
    "<b>❓ Что я умею</b>\n\n"
    "Кнопки внизу — разделы:\n"
    "• <b>📊 Сводка</b> — что произошло сегодня\n"
    "• <b>🔥 Лиды</b> — горячие, последние диалоги, заблокированные; карточка человека с перепиской\n"
    "• <b>🎣 Ловец</b> — обойти чаты (можно сразу с Google-документом), разобрать кандидатов, добавить чат\n"
    "• <b>📋 Заявки</b> — заявки по этапам, перевод на следующий этап\n"
    "• <b>📈 Аналитика</b> — начато → ответили → лиды по чатам, таблица Excel файлом\n"
    "• <b>⚙️ Система</b> — всё ли работает, боевой режим, напоминания\n\n"
    "А ещё можно просто писать обычным текстом, например:\n"
    "— кто сегодня самый горячий?\n"
    "— что бот ответил @ivan?\n"
    "— обойди все чаты и пришли документ\n"
    "— сколько заявок на этапе договора?\n\n"
    "/new — начать разговор заново (я забуду предыдущие вопросы)"
)


# --- обработчики --------------------------------------------------------------------------

async def _show(target: Message | CallbackQuery, view: tuple[str, InlineKeyboardMarkup]) -> None:
    """Сообщение → новое сообщение; нажатие кнопки → правим то же сообщение."""
    text, kb = view
    if isinstance(target, CallbackQuery):
        try:
            await target.message.edit_text(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
        except TelegramBadRequest as exc:
            if "message is not modified" not in str(exc):
                raise
        await target.answer()
    else:
        await target.answer(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)


async def _guard(target: Message | CallbackQuery) -> bool:
    user = target.from_user
    if allowed(user.id if user else None):
        return True
    if isinstance(target, CallbackQuery):
        await target.answer("Нет доступа", show_alert=True)
    else:
        await target.answer(
            f"Этот бот только для оператора og1. Ваш Telegram-ID: {user.id if user else '?'} — "
            "добавьте его в AGENT_ALLOWED_IDS в .env, чтобы получить доступ."
        )
    return False


@router.message(CommandStart())
@router.message(Command("menu"))
async def cmd_start(message: Message) -> None:
    if not await _guard(message):
        return
    await message.answer(
        "Я агент og1 — помощник по боту продаж и ловцу лидов.\n\n"
        "Разделы — на кнопках внизу. Или просто напишите вопрос обычным текстом.",
        reply_markup=main_keyboard(),
    )


@router.message(Command("help"))
@router.message(F.text == BTN_HELP)
async def cmd_help(message: Message) -> None:
    if await _guard(message):
        await message.answer(HELP_TEXT, parse_mode="HTML", reply_markup=main_keyboard())


@router.message(Command("new"))
async def cmd_new(message: Message) -> None:
    if not await _guard(message):
        return
    from agent_bot import reset_history

    await reset_history(message.chat.id)
    await message.answer("Начали разговор заново — прошлые вопросы я забыл.", reply_markup=main_keyboard())


@router.message(Command("summary"))
@router.message(F.text == BTN_SUMMARY)
async def btn_summary(message: Message) -> None:
    if await _guard(message):
        await _show(message, render_summary())


@router.message(F.text == BTN_LEADS)
async def btn_leads(message: Message) -> None:
    if await _guard(message):
        await _show(message, render_leads_menu())


@router.message(F.text == BTN_CATCHER)
async def btn_catcher(message: Message) -> None:
    if await _guard(message):
        await _show(message, render_catcher_menu())


@router.message(F.text == BTN_ORDERS)
async def btn_orders(message: Message) -> None:
    if await _guard(message):
        await _show(message, render_orders_menu())


@router.message(F.text == BTN_SYSTEM)
async def btn_system(message: Message) -> None:
    if await _guard(message):
        await _show(message, render_system())


@router.message(Command("analytics"))
@router.message(F.text == BTN_ANALYTICS)
async def btn_analytics(message: Message) -> None:
    if await _guard(message):
        await _show(message, await asyncio.to_thread(render_analytics))


MENU_VIEWS = {
    "summary": render_summary,
    "leads": render_leads_menu,
    "catcher": render_catcher_menu,
    "orders": render_orders_menu,
    "system": render_system,
}


@router.callback_query(F.data.startswith("menu:"))
async def cb_menu(cb: CallbackQuery) -> None:
    if await _guard(cb):
        view = MENU_VIEWS.get(cb.data.split(":", 1)[1])
        if view:
            await _show(cb, view())


@router.callback_query(F.data.startswith("leads:"))
async def cb_leads(cb: CallbackQuery) -> None:
    if await _guard(cb):
        await _show(cb, render_leads_list(cb.data.split(":", 1)[1]))


@router.callback_query(F.data.startswith("lead:"))
async def cb_lead(cb: CallbackQuery) -> None:
    if await _guard(cb):
        await _show(cb, render_lead_card(int(cb.data.split(":", 1)[1])))


@router.callback_query(F.data.startswith("lead_unblock:"))
async def cb_unblock(cb: CallbackQuery) -> None:
    if not await _guard(cb):
        return
    lead_id = int(cb.data.split(":", 1)[1])
    with db.session() as conn:
        db.unblock_lead(conn, lead_id)
    logger.info("agent: lead %s unblocked by %s", lead_id, cb.from_user.id)
    await _show(cb, render_lead_card(lead_id, note="🔓 Разблокирован — бот снова будет отвечать этому человеку."))


@router.callback_query(F.data.regexp(r"^lead_manual:\d+:(on|off)$"))
async def cb_manual(cb: CallbackQuery) -> None:
    if not await _guard(cb):
        return
    _, lead_id, mode = cb.data.split(":")
    on = mode == "on"
    with db.session() as conn:
        db.set_manual_mode(conn, int(lead_id), on)
    logger.info("agent: lead %s manual_mode=%s by %s", lead_id, on, cb.from_user.id)
    note = (
        "🙋 Теперь диалог ведёте вы — бот молчит. Ваши сообщения и ответы человека сохраняются в истории."
        if on else "🤖 Диалог снова ведёт бот — он продолжит с учётом всей переписки."
    )
    await _show(cb, render_lead_card(int(lead_id), note=note))


def _page_from(data: str) -> int:
    """cat:sources / cat:sources:p:2 → номер страницы."""
    parts = data.split(":")
    return int(parts[3]) if len(parts) == 4 and parts[2] == "p" and parts[3].isdigit() else 0


@router.callback_query(F.data.startswith("cat:pick"))
async def cb_cat_pick(cb: CallbackQuery) -> None:
    if await _guard(cb):
        await _show(cb, render_sources(pick=True, page=_page_from(cb.data)))


@router.callback_query(F.data.startswith("cat:sources"))
async def cb_cat_sources(cb: CallbackQuery) -> None:
    if await _guard(cb):
        await _show(cb, render_sources(pick=False, page=_page_from(cb.data)))


@router.callback_query(F.data == "cat:add")
async def cb_cat_add(cb: CallbackQuery) -> None:
    if not await _guard(cb):
        return
    _awaiting_source.add(cb.message.chat.id)
    await _show(cb, (
        "Пришлите ссылку на <b>открытую</b> группу или канал — или сразу <b>список</b> "
        "(каждая ссылка с новой строки, через пробел или запятую):\n"
        "• Telegram: https://t.me/название или @название\n"
        "• VK: https://vk.com/название (или vk.ru/название)\n"
        "• Беседа VK: https://vk.com/im/convo/2000000001 — адрес беседы из браузера ловца "
        "(сначала вступите в неё этим аккаунтом; приглашение vk.me/join/… не подходит)\n\n"
        "Служебный аккаунт ловца должен иметь доступ к чату (для закрытых — вступить в него заранее).",
        _kb([_btn("Отмена", "cat:addcancel")]),
    ))


@router.callback_query(F.data == "cat:addcancel")
async def cb_cat_add_cancel(cb: CallbackQuery) -> None:
    if await _guard(cb):
        _awaiting_source.discard(cb.message.chat.id)
        await _show(cb, render_sources(pick=False))


@router.message(F.text, lambda m: m.chat.id in _awaiting_source and m.text not in MENU_BUTTONS and not m.text.startswith("/"))
async def on_source_link(message: Message) -> None:
    if not await _guard(message):
        return
    if parse_source_link(message.text) is None and not any(m in message.text for m in ("t.me", "vk.com", "vk.ru", "vk.me", "@")):
        # Это не попытка прислать ссылку, а обычный вопрос — отдаём его свободному диалогу
        _awaiting_source.discard(message.chat.id)
        raise SkipHandler()
    result = add_sources_from_text(message.text)
    note = describe_added(result)
    if result["added"] or result["duplicates"]:
        _awaiting_source.discard(message.chat.id)
        text, kb = render_sources(pick=False)
        await message.answer(f"{_e(note)}\n\n{text}", parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
    else:
        await message.answer(_e(note), parse_mode="HTML", reply_markup=_kb([_btn("Отмена", "cat:addcancel")]),
                             disable_web_page_preview=True)


@router.callback_query(F.data.startswith("cat:toggle:"))
async def cb_cat_toggle(cb: CallbackQuery) -> None:
    if not await _guard(cb):
        return
    parts = cb.data.split(":")  # cat:toggle:<id>[:<страница>]
    source_id = int(parts[2])
    page = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
    with db.session() as conn:
        source = catcher_db.get_source(conn, source_id)
        if source is not None:
            catcher_db.set_source_enabled(conn, source_id, not source["enabled"])
    await _show(cb, render_sources(pick=False, page=page))


RUN_PLATFORM = {"cat:runall": "all", "cat:rundoc": "all", "cat:runtg": "tg", "cat:runvk": "vk"}


@router.callback_query(F.data.in_(set(RUN_PLATFORM)))
@router.callback_query(F.data.startswith("cat:run:"))
async def cb_cat_run(cb: CallbackQuery, bot: Bot) -> None:
    if not await _guard(cb):
        return
    import agent_bot  # здесь, а не наверху: agent_bot сам импортирует этот модуль

    single = cb.data.startswith("cat:run:")
    ids = [int(cb.data.rsplit(":", 1)[1])] if single else []
    platform = "all" if single else RUN_PLATFORM[cb.data]
    export = cb.data == "cat:rundoc"
    result = agent_bot.start_catcher_job(bot, cb.message.chat.id, ids, export=export, platform=platform)
    what = {"all": "всех чатов", "tg": "чатов Telegram", "vk": "сообществ и бесед ВКонтакте"}[platform]
    if "error" in result:
        note = f"⚠️ {_e(result['error'])}"
    elif export:
        note = (f"📄 Запустил обход {what}. Это займёт несколько минут — пришлю итог "
                "и ссылку на Google-документ с лидами, кому ещё не писали.")
    elif single:
        note = "▶️ Запустил обход. Это займёт несколько минут — итог пришлю отдельным сообщением."
    else:
        note = f"▶️ Запустил обход {what}. Это займёт несколько минут — итог пришлю отдельным сообщением."
    text, kb = render_catcher_menu()
    await _show(cb, (f"{note}\n\n{text}", kb))


@router.callback_query(F.data.startswith("cat:cand:"))
async def cb_cat_candidate(cb: CallbackQuery) -> None:
    if await _guard(cb):
        parts = cb.data.split(":")  # cat:cand:<offset>[:h]
        await _show(cb, render_candidate(int(parts[2]), only_high=parts[-1] == "h"))


@router.callback_query(F.data.startswith("cat:done:"))
async def cb_cat_done(cb: CallbackQuery) -> None:
    if not await _guard(cb):
        return
    parts = cb.data.split(":")  # cat:done:<id>:<offset>[:h]
    with db.session() as conn:
        catcher_db.mark_contacted(conn, int(parts[2]))
    # отмеченный уходит из списка «новых», поэтому на том же месте уже следующий
    await _show(cb, render_candidate(int(parts[3]), note="✅ Отметил, что вы написали.", only_high=parts[-1] == "h"))


@router.callback_query(F.data.startswith("cat:vksend:"))
async def cb_cat_vksend(cb: CallbackQuery) -> None:
    if not await _guard(cb):
        return
    parts = cb.data.split(":")  # cat:vksend:<id>:<offset>[:h]
    try:
        who = vk_messenger.queue_first_message(int(parts[2]))
    except RuntimeError as exc:
        await cb.answer(f"Не получилось: {exc}", show_alert=True)
        return
    note = (f"🤖 Пишу в VK: {_e(who)}. Сообщение уйдёт в ближайшие минуты "
            f"(в рабочие часы {_e(CONFIG.vk_sales_hours)} МСК), результат пришлю отдельно.")
    await _show(cb, render_candidate(int(parts[3]), note=note, only_high=parts[-1] == "h"))


@router.callback_query(F.data.startswith("cat:reject:"))
async def cb_cat_reject(cb: CallbackQuery) -> None:
    if not await _guard(cb):
        return
    parts = cb.data.split(":")
    with db.session() as conn:
        catcher_db.migrate(conn)
        catcher_db.reject_candidate(conn, int(parts[2]), cb.from_user.id)
    await _show(cb, render_candidate(
        int(parts[3]), note="❌ Убрал кандидата. Сохранил сообщение как пример неподходящего обращения.",
        only_high=parts[-1] == "h"))


@router.callback_query(F.data == "cat:doc")
async def cb_cat_doc(cb: CallbackQuery) -> None:
    if await _guard(cb):
        await _show(cb, render_doc_menu())


@router.callback_query(F.data.startswith("cat:mkdoc:"))
async def cb_cat_mkdoc(cb: CallbackQuery) -> None:
    if not await _guard(cb):
        return
    import agent_bot

    _, _, status, days = cb.data.split(":")
    await _show(cb, ("⏳ Собираю документ…", _kb()))
    try:
        url, count = await asyncio.to_thread(agent_bot.export_leads_sync, status, [], int(days))
        text = f"📄 Документ готов, лидов в нём: {count}\n{_e(url)}"
    except Exception as exc:
        logger.exception("agent menu: export failed")
        text = f"Документ собрать не удалось: {_e(exc)}"
    await cb.message.edit_text(text, parse_mode="HTML", reply_markup=_kb([_btn("« Ловец", "menu:catcher")]))


@router.callback_query(F.data.startswith("an:v:"))
async def cb_an_view(cb: CallbackQuery) -> None:
    if await _guard(cb):
        _, _, days, plat = cb.data.split(":")
        await _show(cb, await asyncio.to_thread(render_analytics, int(days), plat))


@router.callback_query(F.data.startswith("an:xls:"))
async def cb_an_xlsx(cb: CallbackQuery) -> None:
    if not await _guard(cb):
        return
    _, _, days, plat = cb.data.split(":")
    await cb.answer("Собираю таблицу…")
    try:
        report = await asyncio.to_thread(analytics_report, int(days), plat)
        data = await asyncio.to_thread(analytics_xlsx.build_workbook, report)
    except Exception as exc:
        logger.exception("agent menu: analytics xlsx failed")
        await cb.message.answer(f"Таблицу собрать не удалось: {_e(str(exc)[:300])}")
        return
    name = f"analytics_{analytics.today_msk():%Y-%m-%d}_{plat}_{days or 'all'}.xlsx"
    await cb.message.answer_document(BufferedInputFile(data, filename=name), caption=f"📈 Аналитика по чатам, {report.period_label()}")


@router.callback_query(F.data.startswith("ord:list:"))
async def cb_orders_list(cb: CallbackQuery) -> None:
    if await _guard(cb):
        await _show(cb, render_orders_list(int(cb.data.rsplit(":", 1)[1])))


@router.callback_query(F.data.startswith("ord:adv:"))
async def cb_order_adv(cb: CallbackQuery) -> None:
    if await _guard(cb):
        await _show(cb, render_order_confirm(int(cb.data.rsplit(":", 1)[1])))


@router.callback_query(F.data.startswith("ord:advok:"))
async def cb_order_advok(cb: CallbackQuery) -> None:
    if not await _guard(cb):
        return
    import bot as bot_module

    order_id = int(cb.data.rsplit(":", 1)[1])
    try:
        new_status = await bot_module.advance_and_notify(order_id)
        note = f"✅ Заявка переведена в «{_status_label(new_status)}»."
    except ValueError:
        note = "Заявка не найдена."
    logger.info("agent: order %s advanced by %s", order_id, cb.from_user.id)
    await _show(cb, render_order_card(order_id, note=note))


@router.callback_query(F.data.regexp(r"^ord:\d+$"))
async def cb_order(cb: CallbackQuery) -> None:
    if await _guard(cb):
        await _show(cb, render_order_card(int(cb.data.split(":", 1)[1])))


@router.callback_query(F.data.regexp(r"^sys:(dry|sch):(on|off)$"))
async def cb_sys_confirm(cb: CallbackQuery) -> None:
    if not await _guard(cb):
        return
    _, kind, value = cb.data.split(":")
    text = TOGGLES[kind]["confirm"][value]
    await _show(cb, (text, _kb([_btn("✅ Да", f"sys:ok:{kind}:{value}"), _btn("Отмена", "menu:system")])))


@router.callback_query(F.data == "sys:vkresume")
async def cb_sys_vk_resume(cb: CallbackQuery) -> None:
    """Оператор прошёл проверку VK в браузере — снова разрешаем отправку в личку VK."""
    if not await _guard(cb):
        return
    vk_messenger.resume()
    logger.warning("agent: VK sales resumed by %s", cb.from_user.id)
    await _show(cb, render_system(note="▶️ Диалоги в VK возобновлены — со следующего опроса."))


@router.callback_query(F.data.regexp(r"^sys:ok:(dry|sch):(on|off)$"))
async def cb_sys_apply(cb: CallbackQuery) -> None:
    if not await _guard(cb):
        return
    _, _, kind, value = cb.data.split(":")
    note = apply_toggle(kind, value)
    logger.warning("agent: %s set to %s by %s", TOGGLES[kind]["env"], value, cb.from_user.id)
    await _show(cb, render_system(note=note))


async def set_commands(bot: Bot) -> None:
    try:
        await bot.set_my_commands(BOT_COMMANDS)
    except Exception:
        logger.exception("agent: failed to set bot commands")
