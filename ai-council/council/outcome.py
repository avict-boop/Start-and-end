"""Итог «Отбора» одной структурой (повторный аудит 13.12, этап Ж).

Карточки на сайте, отчёт (HTML, MD, Word, PDF), Excel, файл финалистов для «Дебатов» и бот берут кандидатов и сводку
отсюда. Поэтому у всех одни и те же:

- статус кандидата («подходит», «под вопросом», «не подходит», «допущен», «на уточнении», «нарушено условие»,
  «исключён при отсеве», «не проверен», «не удалось проверить»);
- причина статуса — почему не подходит, почему исключён, почему не проверялся;
- оговорка — почему «под вопросом» или «на уточнении»;
- конфликт — у склеенной карточки досье расходятся; вторая версия видна целиком;
- число необработанных — не проверены (предел), не удалось проверить, досье не собрано;
- стоимость заседания и статус итога.

Раньше каждый вывод собирал их сам, и часть терялась по дороге: в Excel и отчёте по досье не было причины сомнения и
второй версии досье, в Excel — стоимости, статуса итога и «не удалось проверить», в отчёте — причин у не вошедших
в предел.

Только читает сохранённый результат — работает и для старых заседаний.
"""
from __future__ import annotations

import logging
from typing import Any

from . import selection as S

log = logging.getLogger("council.outcome")

STATUS_RU = {
    # досье
    "fit": "подходит", "maybe": "под вопросом", "unfit": "не подходит",
    # таблица: допуск по обязательным условиям отдельно от баллов
    "eligible": "допущен", "conditional": "на уточнении", "violates": "исключён", "ranked": "в ранге",
    # не дошли до сравнения
    "excluded": "исключён при отсеве", "pending": "не проверен", "unchecked": "не удалось проверить",
}
UNPROCESSED = ("pending", "unchecked")
GATE_RU = {"fail": "нарушено", "conflict": "спорно", "unknown": "не выяснено"}
GROUP_ORDER = ("fit", "maybe", "unfit", "eligible", "conditional", "violates", "ranked", "excluded", "pending", "unchecked")
# заголовки групп для таблиц и файлов
GROUP_TITLE = {"fit": "Подходят", "maybe": "Под вопросом", "unfit": "Не подходят", "eligible": "Допущены",
               "conditional": "На уточнении", "violates": "Исключены (нарушено условие)", "ranked": "В ранге",
               "excluded": "Исключены при отсеве", "pending": "Не проверены", "unchecked": "Не удалось проверить"}


def money(cost: float) -> str:
    """Стоимость одинаково во всех выводах: от доллара — до центов, меньше — до четырёх знаков без лишних нулей
    ($0.37, $0.005, $0.0123). Раньше шапка отчёта и бот округляли до центов ($0.005 → $0.01), а подробности — нет."""
    c = float(cost or 0)
    if c == 0 or round(c, 4) >= 1:
        return f"${c:.2f}"
    whole, frac = f"{c:.4f}".split(".")
    return f"${whole}.{frac.rstrip('0').ljust(2, '0')}"


def cost_of(d: dict[str, Any]) -> float:
    return float(d.get("total_cost_usd") or sum((s or {}).get("cost", 0) for s in (d.get("stats") or {}).values()))


def _other_names(o: dict[str, Any]) -> list[str]:
    return [n for n in o.get("names") or [] if n and n not in (o.get("name") or "")][:4]


def _marks(o: dict[str, Any], d: dict[str, Any]) -> list[str]:
    return [m for m, on in (("по памяти модели", d.get("memory")), ("ссылки не открылись", o.get("link") == "dead"),
                            ("на странице нет названия", o.get("link") == "no_name"), ("из задания", o.get("seed")))
            if on]


def _dossier_rows(sel: dict[str, Any]) -> list[dict[str, Any]]:
    from .modes.selection import dossier_doubt
    objs = {o["id"]: o for o in sel.get("objects") or [] if o.get("id")}
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for g in ("fit", "maybe", "unfit"):
        for i in (sel.get("groups") or {}).get(g) or []:
            o = objs.get(i)
            if not o or i in seen:
                continue
            seen.add(i)
            d = o.get("dossier") or {}
            versions = S.other_versions(o)
            doubt = dossier_doubt(o) if g == "maybe" else ""
            if g == "maybe" and not doubt:  # «под вопросом» без названной причины — назвать её
                doubt = ("часть условий не подтверждена" if d.get("fit") == "partly" else
                         "по досье не подходит — оставлен, потому что он из вашего списка"
                         if d.get("fit") == "no" and o.get("seed") else
                         "досье не собрано — условия не выяснены" if "не собрано" in str(d.get("reason") or "") else
                         "условия не выяснены")
            rows.append({
                "id": i, "name": o.get("name") or i, "names": _other_names(o),
                "website": d.get("website") or o.get("website") or "",
                "location": d.get("location") or o.get("location") or "",
                "status": g, "status_ru": STATUS_RU[g], "rank": None, "score": None, "winner": False,
                "answer": S.FIT_RU.get(d.get("fit") or "unknown", ""), "fit": d.get("fit") or "unknown",
                # причина — ответ модели без приписки «(под вопросом: …)»: оговорка — отдельным полем
                "reason": d.get("reason") or str(o.get("reason") or "").split(" (под вопросом:")[0],
                "doubt": doubt, "conflict": bool(o.get("dossier_conflict") or versions), "versions": versions,
                "marks": _marks(o, d), "sources": list(d.get("sources") or []),
                "kind": d.get("kind") or "", "products": d.get("products") or "", "facts": d.get("facts") or "",
                "memory": bool(d.get("memory")), "link": o.get("link") or "", "seed": bool(o.get("seed")),
                "dossier": d, "issues": []})
    return rows


def _table_rows(sel: dict[str, Any]) -> list[dict[str, Any]]:
    objs = {o["id"]: o for o in sel.get("objects") or [] if o.get("id")}
    elig = sel.get("eligibility") or {}
    win = sel.get("winner")
    if win is None:
        win = S.table_winner(sel.get("ranking") or [], elig) or ""
    rows: list[dict[str, Any]] = []
    for r in sel.get("ranking") or []:
        oid = r.get("object")
        o = objs.get(oid) or {"id": oid, "name": oid}
        e = elig.get(oid) or {}
        st = ("ranked" if not elig else "eligible" if e.get("status") == "pass" else
              "violates" if e.get("status") == "fail" else "conditional")
        gate = S.gate_line(e) if e else ""
        issues = [f"{x.get('name')}: {GATE_RU.get(x.get('status'), x.get('status'))}"
                  + (f" ({x['why']})" if x.get("why") else "")
                  for x in (e.get("items") or {}).values() if x.get("status") != "pass"]
        rows.append({
            "id": oid, "name": o.get("name") or oid, "names": _other_names(o), "website": o.get("website") or "",
            "location": o.get("location") or "", "status": st, "status_ru": STATUS_RU[st],
            "rank": r.get("rank"), "score": r.get("score"), "winner": bool(win) and oid == win,
            "answer": "", "fit": "",
            "reason": gate if st == "violates" else "", "doubt": gate if st == "conditional" else "",
            "conflict": e.get("status") == "conflict" or any(x.get("status") == "conflict"
                                                           for x in (e.get("items") or {}).values()),
            "versions": [], "marks": [m for m in (S.origin_label(o), S.agree_label(o)) if m], "sources": [],
            "kind": "", "products": "", "facts": "", "memory": False, "link": o.get("link") or "",
            "seed": bool(o.get("seed")), "dossier": {}, "issues": issues})
    for x in sel.get("excluded") or []:
        if sel.get("method") == "dossier":
            break  # у досье «исключены» — это группа «не подходят», она уже выше
        rows.append(_side(x, "excluded", x.get("reason") or ""))
    return rows


def _side(x: dict[str, Any], status: str, reason: str) -> dict[str, Any]:
    """Кандидат, не дошедший до сравнения: исключён при отсеве, не проверен, не удалось проверить."""
    return {"id": x.get("id") or x.get("name") or "", "name": x.get("name") or "", "names": _other_names(x),
            "website": x.get("website") or "", "location": x.get("location") or "", "status": status,
            "status_ru": (f"{STATUS_RU[status]} — {x['status_ru']}" if status == "pending" and x.get("status_ru")
                          else STATUS_RU[status]),
            "rank": None, "score": None, "winner": False, "answer": "", "fit": "", "reason": reason, "doubt": "",
            "conflict": False, "versions": [], "marks": [], "sources": [], "kind": "", "products": "", "facts": "",
            "memory": False, "link": "", "seed": False, "dossier": {},
            "issues": [], "open": list(x.get("open") or []), "found_by": list(x.get("found_by") or []),
            "confirmed": list(x.get("confirmed") or [])}


def rows(sel: dict[str, Any]) -> list[dict[str, Any]]:
    """Все кандидаты «Отбора» — каждый ровно один раз, со статусом, причиной, оговоркой и конфликтом."""
    out = _dossier_rows(sel) if sel.get("method") == "dossier" else _table_rows(sel)
    for x in sel.get("pending") or []:
        out.append(_side(x, "pending", x.get("reason") or "не проверялся"))
    for x in sel.get("unchecked") or []:
        out.append(_side(x, "unchecked", x.get("reason") or "не нашлось ни одного значения: сайт не открылся или "
                                                           "поиск ничего не вернул"))
    return out


def unprocessed(sel: dict[str, Any], rs: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Сколько кандидатов не обработано и почему: не проверены (предел), не удалось проверить, досье не собрано.
    Одна строка для экрана решения, отчёта, Excel, файла финалистов и бота."""
    rs = rows(sel) if rs is None else rs
    pend = sum(1 for r in rs if r["status"] == "pending")
    unch = sum(1 for r in rs if r["status"] == "unchecked")
    st = sel.get("dossier_stats") or {}
    nc = 0
    if sel.get("method") == "dossier" and st.get("total"):
        nc = max(0, int(st["total"]) - int(st.get("searched", 0)) - int(st.get("memory", 0)))
    n = pend + unch + nc
    parts = [f"не проверены из-за предела: {pend}" if pend else "",
             f"не удалось проверить: {unch}" if unch else "",
             f"досье не собрано: {nc} (остались «под вопросом»)" if nc else ""]
    line = (f"Не обработано: {n} — " + "; ".join(p for p in parts if p) + "." if n else
            "Не обработано: 0 — все кандидаты рассмотрены.")
    return {"n": n, "pending": pend, "unchecked": unch, "not_collected": nc, "line": line}


def summary(d: dict[str, Any], all_rows: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Сводка итога: статус (тот же, что на экране решения), стоимость, счётчики по статусам и число необработанных."""
    from .decision import summarize
    sel = d.get("selection") or {}
    rs = rows(sel) if all_rows is None else all_rows
    dec = summarize(d) if d.get("verdict") else {}
    counts = {k: 0 for k in GROUP_ORDER}
    for r in rs:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    left = unprocessed(sel, rs)
    cost = cost_of(d)
    win = next((r["name"] for r in rs if r.get("winner")), "")
    return {"method": sel.get("method") or "table", "status": dec.get("status") or "",
            "title": dec.get("title") or "", "head": dec.get("head") or "", "reasons": list(dec.get("reasons") or []),
            "gaps": list(((dec.get("coverage") or {}).get("gaps")) or []),
            "coverage": list(((dec.get("coverage") or {}).get("lines")) or []),
            "winner": win, "cost": cost, "cost_text": money(cost), "counts": counts, "total": len(rs),
            "not_collected": left["not_collected"], "unprocessed": left["n"], "unprocessed_line": left["line"]}


def outcome(d: dict[str, Any]) -> dict[str, Any]:
    """{rows, summary} для заседания «Отбора» — пусто для других режимов."""
    sel = d.get("selection") or {}
    if d.get("mode") != "selection" or not sel:
        return {}
    rs = rows(sel)
    return {"rows": rs, "summary": summary(d, rs)}


def summary_lines(sm: dict[str, Any]) -> list[str]:
    """Сводка строками — для Excel, файла финалистов и отчёта: статус, счёт по группам, необработанные, стоимость."""
    c = sm.get("counts") or {}
    out = []
    if sm.get("title"):  # у досье «итог» — тот же счёт по группам, что строкой ниже: не повторять
        head = sm.get("head") if sm.get("method") != "dossier" else ""
        out.append(f"Статус итога: {sm['title'].lower()}" + (f" — {head}" if head else "") + ".")
    groups = [f"{GROUP_TITLE[k].lower()} {c[k]}" for k in GROUP_ORDER if c.get(k) and k not in UNPROCESSED]
    if groups:
        out.append("Кандидаты: " + ", ".join(groups) + ".")
    out.append(sm.get("unprocessed_line") or "")
    out += [r for r in sm.get("reasons") or []]
    out.append(f"Стоимость заседания: {sm.get('cost_text') or money(sm.get('cost') or 0)}.")
    return [x for x in out if x]


def refresh_answer(d: dict[str, Any]) -> dict[str, Any]:
    """Текст итога «Отбора» — заново из сохранённых данных, теми же функциями, что в конце заседания: исправления
    вывода видны и в старых заседаниях. Сбой — остаётся сохранённый текст."""
    sel = d.get("selection") or {}
    v = d.get("verdict")
    if d.get("mode") != "selection" or not sel or not isinstance(v, dict) or "conclusion" not in sel:
        return d
    try:
        concl = S.Conclusion.model_validate(sel["conclusion"]) if sel.get("conclusion") else None
        text = (S.dossier_report_md(sel, concl) if sel.get("method") == "dossier" else
                S.report_md(sel, concl) if sel.get("ranking") is not None and sel.get("attributes") is not None else None)
    except Exception:  # noqa: BLE001
        log.exception("текст итога «Отбора» не пересобран — остаётся сохранённый")
        return d
    if text:
        v["final_answer"] = text
    return d
