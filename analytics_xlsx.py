"""Таблица аналитики по чатам файлом .xlsx — собирается локально, по кнопке «Аналитика → Скачать».

Счётчики записывает бот, производные колонки (конверсии, дни наблюдения, дни без лидов) — формулы,
как в образце chat_analytics_tz.xlsx: Excel/Numbers/Google Sheets считают их при открытии.
"""
from __future__ import annotations

from datetime import date
from io import BytesIO

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

import analytics

TAB_SUMMARY, TAB_CHATS, TAB_DAYS, TAB_RULES = "Сводка", "По чатам", "По дням", "Правила расчета"
PLATFORM_LABEL = {"tg": "Telegram", "vk": "ВК"}

CHAT_HEADERS = [
    "Платформа", "Название чата", "Ссылка", "ID чата", "Дата подключения", "Первый диалог",
    "Дней наблюдения", "Активных дней", "Начато диалогов", "Диалогов с ответом", "Уникальных лидов",
    "Конверсия в ответ", "Конверсия в лид", "Диалогов / активный день", "Лидов / активный день",
    "Последний диалог", "Последний лид", "Дней без лидов", "Статус",
]
DAY_HEADERS = ["Платформа", "Название чата", "ID чата", "Дата", "Начато диалогов", "Диалогов с ответом", "Лидов"]
SUMMARY_HEADERS = ["Платформа", "Чатов", "Начато диалогов", "Диалогов с ответом", "Лидов",
                   "Конверсия в ответ", "Конверсия в лид"]

RULES = [
    ["Показатель", "Правило / источник"],
    ["Ключ чата", "Пара (платформа, ID чата); название может меняться"],
    ["Диалог", "Пара (чат, автор). Начат, когда оператор нажал «✅ Написал» на кандидате ловца. "
               "У диалогов, начатых до запуска аналитики, дата старта приближённая (дата находки кандидата)"],
    ["Период отчета", "Диалоги и лиды фильтруются по дню старта диалога (МСК); дата подключения и первый диалог — исторические"],
    ["Начато диалогов", "Уникальные диалоги с днём старта в периоде"],
    ["Диалогов с ответом", "Из начатых диалогов — те, где человек написал хотя бы одно входящее сообщение (по когорте стартов)"],
    ["Уникальных лидов", "Лид = заказ с контактом (человек прислал номер/время для связи). Считаются лиды из диалогов, начатых в периоде"],
    ["Атрибуция", "Если человеку писали из нескольких чатов, лид и ответ засчитываются чату, с которого заговорили первым"],
    ["Конверсия в ответ", "Диалоги с ответом / начатые диалоги одной когорты"],
    ["Конверсия в лид", "Лиды из начатых диалогов / начатые диалоги одной когорты"],
    ["Активные дни", "Уникальные даты, в которые были начаты диалоги в этом чате"],
    ["Дней наблюдения", "Конец периода − дата подключения + 1 (конец периода = сегодня, если период по сегодня)"],
    ["Дней без лидов", "Конец периода − дата последнего лида; если лидов не было — «не было»"],
    ["Статус", f"Удалён из обходов — недоступный чат убран из списка, история сохранена; Отключён — чат выключен в ловце; Простаивает — новых диалогов {analytics.IDLE_DAYS}+ дней; "
               "Без лидов — диалоги есть, лидов нет; иначе Активен"],
    ["Часовой пояс", "Москва. Файл собирается в момент нажатия кнопки «Скачать таблицу»"],
    ["Охват источников", "В списке все известные чаты, включая включённые без диалогов и отключённые. "
                          "Чатов — размер списка; подключено — источники с включённым обходом; с диалогами — чаты, где начали диалог в периоде."],
]


def _end_expr(until: date) -> str:
    return "TODAY()" if until == analytics.today_msk() else f"DATE({until.year},{until.month},{until.day})"


def chat_id_label(platform: str, chat_id: int) -> str:
    return f"{platform}_{chat_id}"


def build_tables(report: analytics.Report) -> dict[str, list[list]]:
    end = _end_expr(report.until)
    chats = [CHAT_HEADERS]
    for i, c in enumerate(report.chats, start=2):
        chats.append([
            PLATFORM_LABEL.get(c.platform, c.platform), c.title, c.url, chat_id_label(c.platform, c.chat_id),
            c.connected, c.first_dialog,
            f'=IF(E{i}="","",MAX(0,{end}-E{i}+1))', c.active_days, c.started, c.replied, c.leads,
            f"=IFERROR(J{i}/I{i},0)", f"=IFERROR(K{i}/I{i},0)", f"=IFERROR(I{i}/H{i},0)", f"=IFERROR(K{i}/H{i},0)",
            c.last_dialog, c.last_lead,
            f'=IF(Q{i}="","не было",MAX(0,{end}-Q{i}))', c.status,
        ])
    days = [DAY_HEADERS] + [
        [PLATFORM_LABEL.get(x.platform, x.platform), x.title, chat_id_label(x.platform, x.chat_id),
         x.day, x.started, x.replied, x.leads]
        for x in report.days
    ]
    scope = {"tg": "только Telegram", "vk": "только ВК"}.get(report.platform or "", "все платформы")
    summary = [["Период", report.period_label()], ["Платформы", scope], [], SUMMARY_HEADERS]
    for n, (key, label) in enumerate((("all", "Все"), ("tg", "Telegram"), ("vk", "ВК")), start=5):
        t = report.totals[key]
        summary.append([label, t.chats, t.started, t.replied, t.leads,
                        f"=IFERROR(D{n}/C{n},0)", f"=IFERROR(E{n}/C{n},0)"])
    summary.extend([[], ["Охват источников", "Все", "Telegram", "ВК"],
                    ["Подключено", *[report.totals[k].enabled_chats for k in ("all", "tg", "vk")]],
                    ["С диалогами за период", *[report.totals[k].chats_with_dialogs for k in ("all", "tg", "vk")]]])
    return {TAB_SUMMARY: summary, TAB_CHATS: chats, TAB_DAYS: days, TAB_RULES: RULES}


def _style_sheet(ws, header_row: int, ncols: int, widths: dict[int, int], formats: dict[int, str]) -> None:
    fill = PatternFill("solid", fgColor="E3EDFA")
    for cell in ws[header_row][:ncols]:
        cell.font = Font(bold=True)
        cell.fill = fill
        cell.alignment = Alignment(wrap_text=True, vertical="center")
    for col in range(1, ncols + 1):
        ws.column_dimensions[get_column_letter(col)].width = widths.get(col, 16)
    for col, fmt in formats.items():
        for row in ws.iter_rows(min_row=header_row + 1, min_col=col, max_col=col):
            row[0].number_format = fmt


def build_workbook(report: analytics.Report) -> bytes:
    tables = build_tables(report)
    wb = Workbook()
    wb.remove(wb.active)
    for title in (TAB_SUMMARY, TAB_CHATS, TAB_DAYS, TAB_RULES):
        ws = wb.create_sheet(title)
        for row in tables[title]:
            ws.append(row)
        # Chat titles/URLs are untrusted text, even when they begin with '='.
        if title in (TAB_CHATS, TAB_DAYS):
            for row in ws.iter_rows(min_row=2):
                for cell in row[:4 if title == TAB_CHATS else 3]:
                    if isinstance(cell.value, str):
                        cell.data_type = "s"
    date_fmt = "DD.MM.YYYY"
    ws = wb[TAB_CHATS]
    _style_sheet(ws, 1, len(CHAT_HEADERS), {2: 34, 3: 34, 4: 12, 19: 14},
                 {5: date_fmt, 6: date_fmt, 16: date_fmt, 17: date_fmt, 12: "0.0%", 13: "0.0%", 14: "0.00", 15: "0.00"})
    ws.freeze_panes = "C2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(CHAT_HEADERS))}{max(ws.max_row, 1)}"
    ws = wb[TAB_DAYS]
    _style_sheet(ws, 1, len(DAY_HEADERS), {2: 34, 3: 12}, {4: date_fmt})
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(DAY_HEADERS))}{max(ws.max_row, 1)}"
    ws = wb[TAB_SUMMARY]
    _style_sheet(ws, 4, len(SUMMARY_HEADERS), {1: 14}, {6: "0.0%", 7: "0.0%"})
    for r in (1, 2):
        ws.cell(r, 1).font = Font(bold=True)
    ws = wb[TAB_RULES]
    _style_sheet(ws, 1, 2, {1: 22, 2: 110}, {})
    for row in ws.iter_rows(min_row=2):
        row[1].alignment = Alignment(wrap_text=True, vertical="top")
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()
