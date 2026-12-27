"""Выгрузка «Отбора» в Excel: сводка итога, ранг, полная таблица со статусами, источники и цитаты по ячейкам, исключённые.

Статус кандидата, причина, оговорка, конфликт, число необработанных и стоимость — из единой структуры итога
(council/outcome.py, этап Ж): те же, что на сайте, в отчёте и в файле финалистов."""
from __future__ import annotations

import io
from typing import Any

from .. import selection as S

FILL = {"document": "C6EFCE", "official": "DDEBF7", "secondary": "FFF2CC", "unverified": "FCE4D6", "none": "EDEDED"}


def selection_xlsx(d: dict[str, Any], weights: dict[str, float] | None = None, use_trust: bool | None = None) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    from ..modes.selection import rerank

    from ..outcome import rows as outcome_rows
    sel = d["selection"]
    if sel.get("method") == "dossier":
        return dossier_xlsx(sel, d)
    attrs = [S.Attribute.model_validate(a) for a in sel["attributes"]]
    if weights:
        attrs = [a.model_copy(update={"weight": weights.get(a.id, a.weight)}) for a in attrs]
    rr = rerank(sel, weights, use_trust)
    names = rr["names"]
    objs = {o["id"]: o for o in sel["objects"]}
    table = sel["table"]
    top_n = sel.get("top_n") or len(rr["ranking"])
    bold = Font(bold=True)
    wrap = Alignment(wrap_text=True, vertical="top")

    wb = Workbook()
    ws = wb.active
    ws.title = "Ранг"
    scored = [a for a in attrs if a.scorable]
    group = set(rr.get("first_group") or [r["object"] for r in rr["ranking"] if r["rank"] <= top_n])
    elig = rr.get("eligibility") or {}
    rows = outcome_rows(sel)
    status = {r["id"]: r for r in rows}
    ws.append(["№", "Объект", "Статус", "Сайт", "Балл", "Первая группа", "Обязательные условия", "Кто подтвердил (отсев)",
               "Эксперты"] + [f"{a.name} (вес {a.weight:g})" for a in scored])
    for r in rr["ranking"]:
        o = objs.get(r["object"], {})
        e = elig.get(r["object"]) or {}
        gate = ("" if not e else "выполнены" if e["status"] == "pass" else
                ("нарушено: " if e["status"] == "fail" else "не подтверждено: ") + S.gate_line(e))
        row = status.get(r["object"]) or {}
        ws.append([r["rank"], names.get(r["object"]),
                   (row.get("status_ru") or "") + (" — решение заседания" if row.get("winner") else ""),
                   o.get("website", ""), r["score"],
                   "да" if r["object"] in group else "", gate, S.agree_label(o), S.expert_votes(o)]
                  + [round(r["parts"].get(a.id, 0) * 100, 1) for a in scored])
    _style_head(ws, bold)

    ws2 = wb.create_sheet("Таблица")
    ws2.append(["№", "Объект"] + [a.name for a in attrs])
    for r in rr["ranking"]:
        row = [r["rank"], names.get(r["object"])]
        for a in attrs:
            c = table[r["object"]].get(a.id) or {}
            v = "" if c.get("status") in (None, "none") else f"{c.get('value', '')} {c.get('unit', '')}".strip()
            row.append(v)
        ws2.append(row)
        for j, a in enumerate(attrs):
            st = (table[r["object"]].get(a.id) or {}).get("status", "none")
            ws2.cell(row=ws2.max_row, column=3 + j).fill = PatternFill("solid", fgColor=FILL.get(st, "FFFFFF"))
    ws2.append([])
    ws2.append(["Цвет:", "зелёный — документ; голубой — сайт компании; жёлтый — вторичный источник; "
                         "оранжевый — цитата не найдена; серый — не найдено"])
    _style_head(ws2, bold)

    ws3 = wb.create_sheet("Источники и цитаты")
    ws3.append(["Объект", "Признак", "Значение", "Единица", "На дату", "Статус", "Ссылка", "Цитата", "Решено советом",
                "Совпало"])
    for r in rr["ranking"]:
        for a in attrs:
            c = table[r["object"]].get(a.id) or {}
            if c.get("status") in (None, "none") and not c.get("options"):
                continue
            ws3.append([names.get(r["object"]), a.name, c.get("value", ""), c.get("unit", ""), c.get("as_of", ""),
                        S.STATUS_RU.get(c.get("status", "none"), ""), c.get("url", ""), c.get("quote", ""),
                        "да" if c.get("ruled") else "", f"{c.get('agree', '')} из {c.get('of', '')}" if c.get("of") else ""])
            ws3.cell(row=ws3.max_row, column=8).alignment = wrap
    _style_head(ws3, bold)

    if sel.get("voi") or rr.get("voi"):
        ws4 = wb.create_sheet("Что выяснить")
        ws4.append(["Объект", "Что", "Место сейчас", "Лучший исход", "Худший исход"])
        for v in rr.get("voi") or []:
            ws4.append([names.get(v["object"]), v["text"], v["rank"], v["best"], v["worst"]])
        _style_head(ws4, bold)
    pend = [r for r in rows if r["status"] == "pending"]
    if pend:
        wp = wb.create_sheet("Требуют проверки")
        wp.append(["Объект", "Статус", "Другие названия", "Сайт", "Где найдена", "Подтверждено", "Не выяснено", "Причина"])
        for x in pend:
            wp.append([x["name"], x["status_ru"], ", ".join(x.get("names") or []), x.get("website", ""),
                       "; ".join(x.get("found_by") or []), ", ".join(x.get("confirmed") or []),
                       ", ".join(x.get("open") or []), x.get("reason", "")])
        _style_head(wp, bold)
    unch = [r for r in rows if r["status"] == "unchecked"]
    if unch:  # раньше в Excel их не было вовсе — только в отчёте
        wu = wb.create_sheet("Не удалось проверить")
        wu.append(["Объект", "Статус", "Причина"])
        for x in unch:
            wu.append([x["name"], x["status_ru"], x["reason"]])
        _style_head(wu, bold)
    if sel.get("experts"):
        we = wb.create_sheet("Эксперты")
        we.append(["Эксперт", "Модель", "«Да»", "Подтвердила проверка", "«Нет»", "Не знает"])
        for x in sel["experts"]:
            we.append([x["name"], x["model"], x["yes"], x["confirmed"], x["no"], x["unknown"]])
        _style_head(we, bold)
    excl = [r for r in rows if r["status"] == "excluded"]
    if excl:
        ws5 = wb.create_sheet("Исключены")
        ws5.append(["Объект", "Статус", "Причина"])
        for x in excl:
            ws5.append([x["name"], x["status_ru"], x["reason"]])
        _style_head(ws5, bold)
    if sel.get("sources"):
        ws6 = wb.create_sheet("Страницы")
        ws6.append(["Адрес", "Уровень", "Скачана", "Открылась", "Ячеек", "Копия"])
        for x in sel["sources"]:
            ws6.append([x["url"], S.STATUS_RU.get(x.get("kind", ""), x.get("kind", "")), x.get("fetched", ""),
                        x.get("status", ""), x.get("cells", 0), x.get("copy", "")])
        _style_head(ws6, bold)

    _summary_sheet(wb, d, rows, bold, wrap, note="Ранг на листе «Ранг» пересчитан с вашими весами; статус итога и решение — "
                                            "по весам заседания." if weights else "")
    for sh in wb.worksheets:
        for i, col in enumerate(sh.columns, 1):
            width = max((len(str(c.value or "")) for c in col), default=8)
            sh.column_dimensions[get_column_letter(i)].width = max(8, min(60, width + 2))
    buf = io.BytesIO()
    _as_text(wb)
    wb.save(buf)
    return buf.getvalue()


def _summary_sheet(wb: Any, d: dict[str, Any], rows: list[dict[str, Any]], bold: Any, wrap: Any, note: str = "") -> None:
    """Первый лист «Сводка»: статус итога, решение, счёт по статусам, необработанные и почему, охват, стоимость —
    та же сводка, что в файле финалистов и на экране решения."""
    from ..outcome import GROUP_ORDER, GROUP_TITLE, summary
    sm = summary(d, rows)
    ws = wb.create_sheet("Сводка", 0)
    ws.append(["Показатель", "Значение"])
    items = [("Задача", d.get("refined_question") or d.get("question") or ""),
             ("Статус итога", sm["title"]), ("Итог", sm["head"]),
             ("Решение заседания", sm["winner"]) if sm["winner"] else None,
             ("Почему не окончательный", "\n".join(sm["reasons"])) if sm["reasons"] else None,
             *[(GROUP_TITLE[k], sm["counts"][k]) for k in GROUP_ORDER if sm["counts"].get(k)],
             ("Не обработано", sm["unprocessed"]), ("Почему не обработаны", sm["unprocessed_line"]),
             ("Охват", "\n".join(sm["coverage"])) if sm["coverage"] else None,
             ("Что может изменить итог", "\n".join(sm["gaps"])) if sm["gaps"] else None,
             ("Стоимость заседания", sm["cost_text"]),
             ("Веса", note) if note else None]
    for it in items:
        if it and it[1] not in (None, ""):
            ws.append(list(it))
            ws.cell(row=ws.max_row, column=2).alignment = wrap
    for c in ws[1]:
        c.font = bold
    ws.column_dimensions["A"].width = 28
    ws.column_dimensions["B"].width = 100
    wb.active = 0


def _as_text(wb: Any) -> None:
    """Текст моделей и сайтов — всегда текст: строка, начинающаяся с «=», иначе становится формулой Excel
    (аудит 10.12: «=HYPERLINK(…)» из ответа модели исполнялся при открытии файла)."""
    for ws in wb.worksheets:
        for row in ws.iter_rows():
            for c in row:
                if c.data_type == "f":
                    c.data_type = "s"


def _style_head(ws: Any, bold: Any) -> None:
    for c in ws[1]:
        c.font = bold
    ws.freeze_panes = "C2"


def dossier_xlsx(sel: dict[str, Any], d: dict[str, Any] | None = None) -> bytes:
    """«Отбор» по досье: сводка, все компании с группой и досье (причина, почему «под вопросом», вторая версия
    склеенного досье), не вошедшие в предел — с причиной. Строки — из единой структуры итога (этап Ж)."""
    from io import BytesIO

    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font

    from ..outcome import rows as outcome_rows
    sel = {**sel, "method": "dossier"}
    d = {**(d or {"mode": "selection"}), "selection": sel}
    rows = outcome_rows(sel)
    wb = Workbook()
    ws = wb.active
    ws.title = "Досье"
    ws.append(["Группа", "Компания", "Другие названия", "Сайт", "Где", "Кто это", "Что делает", "Главное", "Ответ модели",
               "Почему", "Под вопросом — почему", "Конфликт: другая версия досье", "Источники", "Пометки"])
    for r in rows:
        if r["status"] not in ("fit", "maybe", "unfit"):
            continue
        ws.append([S.GROUP_RU[r["status"]], r["name"], ", ".join(r["names"]), r["website"], r["location"], r["kind"],
                   r["products"], r["facts"], r["answer"], r["reason"], r["doubt"], "\n".join(r["versions"]),
                   "\n".join(r["sources"]), ", ".join(r["marks"])])
    for c in ws[1]:
        c.font = Font(bold=True)
    for col, w in zip("ABCDEFGHIJKLMN", (14, 34, 24, 30, 18, 20, 36, 44, 12, 40, 36, 44, 40, 20)):
        ws.column_dimensions[col].width = w
    for row in ws.iter_rows(min_row=2):
        for c in row:
            c.alignment = Alignment(wrap_text=True, vertical="top")
    ws.freeze_panes = "C2"
    pend = [r for r in rows if r["status"] == "pending"]
    if pend:
        ws2 = wb.create_sheet("Не вошли в предел")
        ws2.append(["Компания", "Сайт", "Статус", "Причина"])
        for x in pend:
            ws2.append([x["name"], x["website"], x["status_ru"], x["reason"]])
    _summary_sheet(wb, d, rows, Font(bold=True), Alignment(wrap_text=True, vertical="top"))
    buf = BytesIO()
    _as_text(wb)
    wb.save(buf)
    return buf.getvalue()
