"""Инкрементальная выгрузка сообщений из открытой Telegram-группы (отдельный аккаунт).

НЕ использует боевую сессию userbot'а продаж (`TG_STRING_SESSION` из main.py) — отдельные
`CATCHER_TG_*` секреты, чтобы риск флуд-лимита/бана не задевал продающий канал
(см. .scratch/lead-catcher-auto/spec.md, user story 6).
"""
from __future__ import annotations

import asyncio
import logging
import sqlite3
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

from telethon import TelegramClient, utils
from telethon.errors import FloodWaitError
from telethon.sessions import StringSession
from telethon.tl.types import InputPeerChannel, InputPeerChat

import catcher_db
from config import CONFIG
from telegram_transport import client_options

logger = logging.getLogger(__name__)

CONNECT_ATTEMPTS = 3
CONNECT_RETRY_PAUSE = 15
CONNECT_TIMEOUT = 35
FETCH_TIMEOUT = 180
CLEANUP_TIMEOUT = 10
CHECKPOINT_EVERY = 100


class SourceFetchTimeout(RuntimeError):
    """One slow source exhausted its budget; other sources can still be read."""

    def __init__(self, message: str, *, fetched: int = 0):
        super().__init__(message)
        self.fetched = fetched


def _build_client() -> TelegramClient:
    if CONFIG.catcher_tg_string_session:
        return TelegramClient(
            StringSession(CONFIG.catcher_tg_string_session), CONFIG.catcher_tg_api_id, CONFIG.catcher_tg_api_hash,
            **client_options(catcher=True)
        )
    return TelegramClient("catcher_tg", CONFIG.catcher_tg_api_id, CONFIG.catcher_tg_api_hash,
                          **client_options(catcher=True))


def message_link(entity, message_id: int, fallback_url: str) -> str:
    """Публичный чат → t.me/<username>/<id>; закрытый супергруппа/канал → t.me/c/<id>/<id>;
    обычная маленькая группа ссылок на сообщения не имеет — остаётся адрес чата."""
    username = getattr(entity, "username", None)
    if username:
        return f"https://t.me/{username}/{message_id}"
    if getattr(entity, "megagroup", False) or getattr(entity, "broadcast", False):
        return f"https://t.me/c/{entity.id}/{message_id}"
    return fallback_url


# Поиск чата по @username (ResolveUsernameRequest) Telegram лимитирует жёстко: после ~сотни
# запросов в сутки - FloodWait на пару часов. Поэтому найденный peer храним в source_chats,
# а при бане не долбим поиск дальше - иначе блокировка только продлевается.
_resolve_blocked_until: datetime | None = None
# username -> InputPeer из диалогов аккаунта; грузим один раз на процесс, это без ResolveUsername.
_dialog_peers: dict[str, object] | None = None


def _username_from_url(url: str) -> str | None:
    tail = url.strip().rstrip("/").split("t.me/")[-1].lstrip("@")
    if not tail or tail.startswith("+") or "joinchat" in tail or "/" in tail:
        return None
    return tail.lower()


def _cached_peer(source):
    keys = source.keys()
    if "tg_peer_id" not in keys or not source["tg_peer_id"]:
        return None
    if source["tg_peer_type"] == "channel":
        return InputPeerChannel(int(source["tg_peer_id"]), int(source["tg_access_hash"] or 0))
    if source["tg_peer_type"] == "chat":
        return InputPeerChat(int(source["tg_peer_id"]))
    return None


async def _dialog_peer(client: TelegramClient, username: str | None):
    global _dialog_peers
    if username is None:
        return None
    if _dialog_peers is None:
        peers = {}
        try:
            async for dialog in client.iter_dialogs():
                name = getattr(dialog.entity, "username", None)
                if name:
                    peers[name.lower()] = utils.get_input_peer(dialog.entity)
        except Exception:
            logger.warning("не удалось загрузить диалоги ловца, ищу чат по ссылке", exc_info=True)
            return None
        _dialog_peers = peers
    return _dialog_peers.get(username)


async def _resolve_entity(client: TelegramClient, conn, source):
    """Сначала запомненный peer, потом диалоги аккаунта, и только в крайнем случае - поиск по @username."""
    global _resolve_blocked_until
    peer = _cached_peer(source)
    if peer is not None:
        return await client.get_entity(peer)

    peer = await _dialog_peer(client, _username_from_url(source["url"]))
    if peer is not None:
        entity = await client.get_entity(peer)
    else:
        now = datetime.now(timezone.utc)
        if _resolve_blocked_until and now < _resolve_blocked_until:
            minutes = int((_resolve_blocked_until - now).total_seconds() // 60) + 1
            raise RuntimeError(
                f"Telegram временно запретил поиск чатов по ссылке (ещё ~{minutes} мин), "
                "чат подхватится при следующем обходе"
            )
        try:
            entity = await client.get_entity(source["url"])
        except FloodWaitError as e:
            _resolve_blocked_until = now + timedelta(seconds=e.seconds)
            raise RuntimeError(
                f"Telegram временно запретил поиск чатов по ссылке (~{e.seconds // 60 + 1} мин), "
                "чат подхватится при следующем обходе"
            ) from e

    input_peer = utils.get_input_peer(entity)
    if isinstance(input_peer, InputPeerChannel):
        catcher_db.save_tg_peer(conn, source["id"], "channel", input_peer.channel_id, input_peer.access_hash)
    elif isinstance(input_peer, InputPeerChat):
        catcher_db.save_tg_peer(conn, source["id"], "chat", input_peer.chat_id, None)
    return entity


@asynccontextmanager
async def open_client():
    """Одно подключение на весь обход: раньше каждый чат открывал и закрывал своё,
    и при плохой сети таймауты подключения набегали на каждый чат."""
    if not CONFIG.catcher_tg_api_id or not CONFIG.catcher_tg_api_hash:
        raise RuntimeError("CATCHER_TG_API_ID/CATCHER_TG_API_HASH не заданы в .env")
    client = _build_client()
    try:
        for attempt in range(1, CONNECT_ATTEMPTS + 1):
            try:
                await asyncio.wait_for(client.connect(), CONNECT_TIMEOUT)
                break
            except (ConnectionError, OSError, asyncio.TimeoutError):
                if attempt == CONNECT_ATTEMPTS:
                    raise
                logger.warning("ловец: нет связи с Telegram, попытка %s/%s, жду %s с", attempt,
                               CONNECT_ATTEMPTS, CONNECT_RETRY_PAUSE)
                await asyncio.sleep(CONNECT_RETRY_PAUSE)
        yield client
    finally:
        try:
            await asyncio.wait_for(client.disconnect(), CLEANUP_TIMEOUT)
        except (ConnectionError, OSError, asyncio.TimeoutError):
            logger.warning("ловец: соединение Telegram закрыто с сетевой ошибкой")


async def fetch_new_messages(conn, source, client: TelegramClient | None = None) -> int:
    """Тянет только новые сообщения (offset_id=last_message_id), останавливаясь на уже виденном.
    Короткий FloodWait - ждёт и продолжает; длинный (дольше CATCHER_TG_FLOOD_MAX_WAIT) -
    чат пропускается до следующего обхода, чтобы не стопорить весь обход на часы.
    Без client открывает своё подключение (одиночный чат из CRM)."""
    if client is None:
        async with open_client() as own_client:
            return await fetch_new_messages(conn, source, own_client)

    progress = {"fetched": 0}
    try:
        async with asyncio.timeout(FETCH_TIMEOUT):
            return await _fetch_messages(conn, source, client, progress)
    except asyncio.TimeoutError as exc:
        raise SourceFetchTimeout("источник не ответил за отведённое время; повтор позже",
                                 fetched=progress["fetched"]) from exc


async def _fetch_messages(conn, source, client, progress=None) -> int:
    entity = await _resolve_entity(client, conn, source)
    offset_id = int(source["last_message_id"]) if source["last_message_id"] else 0
    cutoff = datetime.now(timezone.utc) - timedelta(days=CONFIG.catcher_max_message_age_days)
    # При первой выгрузке (offset_id=0) reverse=True без даты читает историю чата
    # с самого начала - может оказаться многолетней давности. offset_date прыгает
    # сразу к точке отсечки, дальше идём вперёд по времени как обычно.
    offset_date = cutoff if offset_id == 0 else None
    fetched = 0
    max_seen_id = offset_id
    saved_id = offset_id
    batch = []

    def checkpoint():
        nonlocal fetched, saved_id
        if max_seen_id == saved_id:
            return
        # Держим транзакцию только на время записи пачки и её курсора.
        with conn:
            inserted = sum(catcher_db.insert_raw_message(conn, source["id"], *row) is not None
                           for row in batch)
            catcher_db.update_cursor(conn, source["id"], str(max_seen_id), checked=False)
        batch.clear()
        saved_id = max_seen_id
        fetched += inserted
        if progress is not None:
            progress["fetched"] = fetched

    seen = 0
    try:
        while True:
            try:
                async for message in client.iter_messages(
                    entity, offset_id=max_seen_id, offset_date=offset_date, reverse=True, limit=None
                ):
                    if message.text and (not message.date or message.date >= cutoff):
                        sender = getattr(message, "sender", None)
                        if sender is None:
                            checkpoint()
                            sender = await message.get_sender()
                        username = getattr(sender, "username", None)
                        batch.append((
                            str(message.id), username or getattr(sender, "first_name", None),
                            message.text, message_link(entity, message.id, source["url"]),
                            message.date.isoformat() if message.date else None, username,
                            getattr(sender, "id", None),
                            str(message.reply_to_msg_id) if message.reply_to_msg_id else None,
                        ))
                    # Курсор продвигается только после подготовки строки или намеренного пропуска.
                    max_seen_id = max(max_seen_id, message.id)
                    seen += 1
                    if seen % CHECKPOINT_EVERY == 0:
                        checkpoint()
                break
            except FloodWaitError as e:
                checkpoint()
                if e.seconds > CONFIG.catcher_tg_flood_max_wait:
                    raise RuntimeError(
                        f"Telegram просит подождать {e.seconds // 60 + 1} мин, чат пропущен до следующего обхода"
                    ) from e
                logger.warning("FloodWaitError: жду %s сек и продолжаю", e.seconds)
                await asyncio.sleep(e.seconds)
                # Продолжаем с последнего сохранённого ID, без прежнего offset_date.
                if saved_id:
                    offset_date = None
    except sqlite3.Error:
        raise  # пачка откатилась; следующий обход начнётся с сохранённого курсора
    except (Exception, asyncio.CancelledError):
        checkpoint()
        raise
    checkpoint()
    with conn:
        catcher_db.mark_checked(conn, source["id"])
    return fetched
