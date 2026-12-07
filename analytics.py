"""Аналитика по чатам-источникам: сколько диалогов начато, сколько ответили, сколько стало лидами.

Правила — лист «Правила расчета» в Google-таблице (gsheets.RULES), здесь они в коде:
- диалог = пара (чат, автор): начат, когда оператор нажал «✅ Написал» на кандидате (catch_candidates.contacted_at);
- ответ = лид завёл переписку (прислал входящее) — по leads;
- лид = заказ с контактом (orders.contact не пусто), дата — orders.contact_at;
- всё считается по когорте дня старта диалога: конверсии согласованы с «начато»;
- человек, которому писали из нескольких чатов, засчитывается тому чату, из которого написали первым.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import catcher_db

MSK = ZoneInfo("Europe/Moscow")
IDLE_DAYS = 14  # столько дней без новых диалогов — чат «Простаивает»

STATUS_ACTIVE = "Активен"
STATUS_NO_LEADS = "Без лидов"
STATUS_IDLE = "Простаивает"
STATUS_OFF = "Отключён"
STATUS_REMOVED = "Удалён из обходов"
STATUS_NO_DIALOGS = "Без диалогов за период"


def today_msk() -> date:
    return datetime.now(MSK).date()


def to_msk_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(MSK).date()


@dataclass
class ChatStat:
    chat_id: int
    platform: str  # 'tg' | 'vk'
    title: str
    url: str
    enabled: bool
    connected: date | None
    first_dialog: date | None  # исторический, не зависит от периода
    active_days: int = 0
    started: int = 0
    replied: int = 0
    leads: int = 0
    last_dialog: date | None = None
    last_lead: date | None = None
    status: str = STATUS_ACTIVE
    removed: bool = False


@dataclass
class DayStat:
    chat_id: int
    platform: str
    title: str
    day: date
    started: int = 0
    replied: int = 0
    leads: int = 0


@dataclass
class Totals:
    chats: int = 0
    enabled_chats: int = 0
    chats_with_dialogs: int = 0
    started: int = 0
    replied: int = 0
    leads: int = 0

    @property
    def reply_rate(self) -> float:
        return self.replied / self.started if self.started else 0.0

    @property
    def lead_rate(self) -> float:
        return self.leads / self.started if self.started else 0.0


@dataclass
class Report:
    since: date | None
    until: date
    platform: str | None
    chats: list[ChatStat] = field(default_factory=list)
    days: list[DayStat] = field(default_factory=list)
    totals: dict[str, Totals] = field(default_factory=dict)  # 'all' | 'tg' | 'vk'

    def period_label(self) -> str:
        if self.since is None:
            return f"всё время по {self.until:%d.%m.%Y}"
        return f"{self.since:%d.%m.%Y} — {self.until:%d.%m.%Y}"


def period_bounds(days: int | None, today: date | None = None) -> tuple[date | None, date]:
    today = today or today_msk()
    return (today - timedelta(days=days - 1) if days else None), today


def _person_key(cid: int, tg_id, username) -> str:
    if tg_id:
        return f"tg:{tg_id}"
    if username:
        return f"u:{str(username).strip().lower().lstrip('@')}"
    return f"c:{cid}"


def _has_reply(lead: sqlite3.Row) -> bool:
    if (lead["last_in_msg_id"] or 0) > 0:
        return True
    for line in (lead["dialog_context"] or "").split("\n"):
        if line.startswith("лид:") and not line.startswith("лид: [комментарий в группе"):
            return True
    return False


def _lead_facts(conn: sqlite3.Connection) -> dict:
    """lead_id -> {'replied': bool, 'lead_date': date|None} и индексы поиска лида по автору."""
    contact_dates: dict[int, date | None] = {}
    for r in conn.execute(
        "SELECT lead_id, MIN(COALESCE(contact_at, created_at)) AS at FROM orders "
        "WHERE COALESCE(contact, '') <> '' GROUP BY lead_id"
    ):
        contact_dates[r["lead_id"]] = to_msk_date(r["at"])
    facts: dict[int, dict] = {}
    by_tg: dict[int, int] = {}
    by_name: dict[str, int] = {}
    by_vk: dict[str, int] = {}
    for lead in conn.execute("SELECT * FROM leads"):
        lid = lead["id"]
        has_contact = lid in contact_dates
        facts[lid] = {"replied": has_contact or _has_reply(lead), "lead_date": contact_dates.get(lid)}
        if lead["platform"] == "vk":
            if lead["vk_path"]:
                by_vk[lead["vk_path"].strip().lower()] = lid
            if lead["vk_id"]:
                by_vk[f"id{lead['vk_id']}"] = lid
        else:
            by_tg[lead["tg_id"]] = lid
            if lead["username"]:
                by_name[lead["username"].strip().lower().lstrip("@")] = lid
    return {"facts": facts, "by_tg": by_tg, "by_name": by_name, "by_vk": by_vk}


def _dialogs(conn: sqlite3.Connection) -> list[dict]:
    """Все начатые диалоги (без фильтра периода) с найденным лидом, уже дедуплицированные."""
    idx = _lead_facts(conn)
    vk_first = {r["candidate_id"]: r["lead_id"] for r in conn.execute(
        "SELECT candidate_id, lead_id FROM vk_first_outbox WHERE lead_id IS NOT NULL")}
    rows = conn.execute(
        """
        SELECT c.id AS cid, c.contacted_at, sc.id AS chat_id, sc.platform,
               rm.author_tg_id, rm.author_username
        FROM catch_candidates c
        JOIN raw_messages rm ON rm.id = c.raw_message_id
        JOIN source_chats sc ON sc.id = rm.source_chat_id
        WHERE c.status = 'contacted' AND c.contacted_at IS NOT NULL
        ORDER BY c.contacted_at, c.id
        """
    ).fetchall()
    seen: dict[tuple, dict] = {}
    for r in rows:
        key = (r["chat_id"], _person_key(r["cid"], r["author_tg_id"], r["author_username"]))
        if key in seen:
            continue
        day = to_msk_date(r["contacted_at"])
        if day is None:
            continue
        name = (r["author_username"] or "").strip().lower().lstrip("@")
        lead_id = vk_first.get(r["cid"])
        if lead_id is None:
            if r["platform"] == "vk":
                lead_id = idx["by_vk"].get(name)
            else:
                lead_id = idx["by_tg"].get(r["author_tg_id"]) if r["author_tg_id"] else None
                if lead_id is None and name:
                    lead_id = idx["by_name"].get(name)
        seen[key] = {"chat_id": r["chat_id"], "platform": r["platform"], "day": day,
                     "at": r["contacted_at"], "lead_id": lead_id}
    dialogs = list(seen.values())
    # Лид засчитывается только диалогу, с которого с ним заговорили первым
    owner: dict[int, dict] = {}
    for d in dialogs:  # rows уже отсортированы по времени
        if d["lead_id"] is not None and d["lead_id"] not in owner:
            owner[d["lead_id"]] = d
    for d in dialogs:
        lid = d["lead_id"]
        f = idx["facts"].get(lid) if lid is not None and owner.get(lid) is d else None
        d["replied"] = bool(f and f["replied"])
        d["lead_date"] = f["lead_date"] if f else None
    return dialogs


def _chat_status(c: ChatStat, until: date) -> str:
    if c.removed:
        return STATUS_REMOVED
    if not c.enabled:
        return STATUS_OFF
    if c.started == 0:
        return STATUS_NO_DIALOGS
    if c.last_dialog is not None and (until - c.last_dialog).days >= IDLE_DAYS:
        return STATUS_IDLE
    if c.leads == 0:
        return STATUS_NO_LEADS
    return STATUS_ACTIVE


def compute(conn: sqlite3.Connection, since: date | None, until: date, platform: str | None = None) -> Report:
    catcher_db.migrate(conn)  # колонки contacted_at/added_at и бэкфилл — идемпотентно
    dialogs = _dialogs(conn)
    chats_meta = {r["id"]: r for r in conn.execute("SELECT * FROM source_chats")}

    first_dialog: dict[int, date] = {}
    for d in dialogs:
        cur = first_dialog.get(d["chat_id"])
        if cur is None or d["day"] < cur:
            first_dialog[d["chat_id"]] = d["day"]

    report = Report(since=since, until=until, platform=platform,
                    totals={"all": Totals(), "tg": Totals(), "vk": Totals()})
    # Inventory is independent of the selected cohort: an unused source is still connected.
    stats: dict[int, ChatStat] = {
        cid: ChatStat(chat_id=cid, platform=m["platform"],
                      title=(m["title"] or "").strip() or m["url"], url=m["url"],
                      enabled=bool(m["enabled"]), connected=to_msk_date(m["added_at"]),
                      first_dialog=first_dialog.get(cid), removed=bool(m["removed_at"]))
        for cid, m in chats_meta.items() if not platform or m["platform"] == platform
    }
    active: dict[int, set[date]] = {cid: set() for cid in stats}
    daily: dict[tuple[int, date], DayStat] = {}

    for d in dialogs:
        if platform and d["platform"] != platform:
            continue
        if (since and d["day"] < since) or d["day"] > until:
            continue
        meta = chats_meta.get(d["chat_id"])
        if meta is None:
            continue
        c = stats[d["chat_id"]]
        active[d["chat_id"]].add(d["day"])
        has_lead = d["lead_date"] is not None
        c.started += 1
        c.replied += d["replied"]
        c.leads += has_lead
        if c.last_dialog is None or d["day"] > c.last_dialog:
            c.last_dialog = d["day"]
        if has_lead and (c.last_lead is None or d["lead_date"] > c.last_lead):
            c.last_lead = d["lead_date"]
        ds = daily.setdefault((d["chat_id"], d["day"]), DayStat(
            chat_id=c.chat_id, platform=c.platform, title=c.title, day=d["day"]))
        ds.started += 1
        ds.replied += d["replied"]
        ds.leads += has_lead
        for key in ("all", d["platform"]):
            t = report.totals[key]
            t.started += 1
            t.replied += d["replied"]
            t.leads += has_lead

    for cid, c in stats.items():
        c.active_days = len(active[cid])
        c.status = _chat_status(c, until)
        report.totals["all"].chats += 1
        report.totals[c.platform].chats += 1
        for key in ("all", c.platform):
            report.totals[key].enabled_chats += c.enabled
            report.totals[key].chats_with_dialogs += c.started > 0
    report.chats = sorted(stats.values(), key=lambda c: (-c.leads, -c.started, c.title.lower()))
    report.days = sorted(daily.values(), key=lambda x: (x.day, x.title.lower()))
    return report
