"""Этап Ж (повторный аудит 13.12): карточка заключения, HTML/MD/Word, Excel, файл финалистов и бот — из одной
структуры итога. Ни в одном выводе не теряются статус кандидата, причина отказа, оговорка («под вопросом» — почему),
конфликт (вторая версия досье), число необработанных и стоимость."""
from __future__ import annotations

import asyncio
import copy
import io
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from openpyxl import load_workbook

from council import outcome as O
from council.decision import summarize
from council.reports.docx import render_docx
from council.reports.html import render_html
from council.reports.md import render_md
from council.reports.view import View
from council.reports.xlsx import selection_xlsx
from council.telegram.bot import _status_lines
from tests.test_dossier import _council as dossier_council
from tests.test_selection import _council as table_council

COST = 0.37


def docx_text(data: bytes) -> str:
    from docx import Document
    doc = Document(io.BytesIO(data))
    parts = [p.text for p in doc.paragraphs]
    for t in doc.tables:
        for row in t.rows:
            parts += [c.text for c in row.cells]
    return "\n".join(parts)


def xlsx_text(data: bytes) -> dict[str, str]:
    wb = load_workbook(io.BytesIO(data))
    return {ws.title: "\n".join(" | ".join("" if c is None else str(c) for c in row) for row in ws.iter_rows(values_only=True))
            for ws in wb.worksheets}


@pytest.fixture(scope="module")
def dossier_session() -> dict:
    """«Отбор» по досье, где есть все случаи: подходит; под вопросом из-за конфликта склеенных досье; по памяти;
    досье не собрано; не подходит; за пределом списка. Сохранённый текст итога устарел — его надо пересобрать."""
    r = asyncio.run(dossier_council().run("Найти контрактных производителей софтгелей", mode="selection"))
    d = r.to_dict()
    sel = d["selection"]
    objs = {o["id"]: o for o in sel["objects"]}
    g = sel["groups"]
    a, b = g["fit"][0], g["fit"][1]
    objs[a]["other_dossiers"] = [{"name": "Zircon Retail LLC", "fit": "no", "reason": "ZR_ONLY_RETAIL",
                                  "facts": "магазин"}]
    objs[a]["dossier_conflict"] = True
    objs[b]["dossier"]["memory"] = True
    g["fit"] = [i for i in g["fit"] if i not in (a, b)]
    g["maybe"] = [a, b, *g["maybe"]]
    sel["objects"].append({"id": "O99", "name": "Quasar Gel", "names": ["Quasar Gel"],
                           "dossier": {"fit": "unknown", "sources": [], "reason": "досье не собрано: поиск не ответил"}})
    g["maybe"].append("O99")
    st = sel["dossier_stats"]
    st["total"] += 1
    st["searched"] -= 1
    st["memory"] = 1
    sel["pending"] = [{"id": "O100", "name": "Nimbus Softgel", "website": "https://nimbus.example",
                       "reason": "не проверялся: за пределом «Кандидатов всего» (8)"}]
    d["total_cost_usd"] = COST
    d["verdict"]["final_answer"] = "STALE_TEXT"
    return d


def test_money_is_one_format():
    assert [O.money(x) for x in (0, 0.005, 0.0123, 0.37, 0.1, 1.2345, 12)] == \
        ["$0.00", "$0.005", "$0.0123", "$0.37", "$0.10", "$1.23", "$12.00"]


@pytest.mark.skipif(not __import__("shutil").which("node"), reason="нет node")
def test_site_shows_cost_in_the_same_format():
    import json
    import re
    import subprocess
    from pathlib import Path
    js = (Path(O.__file__).parent / "web" / "static" / "app.js").read_text(encoding="utf8")
    fn = re.search(r"const costText = \(x\) => \{.*?\n\};", js, re.S).group(0)
    vals = [0, 0.005, 0.0123, 0.37, 0.1, 0.99999, 0.995, 1.2345, 12, 0.00001]
    out = subprocess.run(["node", "-e", f"{fn}\nconsole.log(JSON.stringify({json.dumps(vals)}.map(costText)))"],
                         capture_output=True, text=True, check=True).stdout
    assert json.loads(out) == [O.money(x) for x in vals]


def test_rows_carry_status_reason_doubt_conflict(dossier_session):
    res = O.outcome(copy.deepcopy(dossier_session))
    by = {r["name"].split(" / ")[0]: r for r in res["rows"]}
    conflict = next(r for r in res["rows"] if r["conflict"])
    assert conflict["status"] == "maybe" and "противоречат" in conflict["doubt"]
    assert any("ZR_ONLY_RETAIL" in v for v in conflict["versions"])
    assert next(r for r in res["rows"] if r["memory"])["doubt"] == "по памяти модели, без поиска"
    assert by["Quasar Gel"]["doubt"] == "досье не собрано — условия не выяснены"
    assert by["Nimbus Softgel"]["status"] == "pending" and "за пределом" in by["Nimbus Softgel"]["reason"]
    unfit = [r for r in res["rows"] if r["status"] == "unfit"]
    assert unfit and all(r["reason"] for r in unfit)
    sm = res["summary"]
    assert sm["unprocessed"] == 2 and sm["not_collected"] == 1 and sm["counts"]["pending"] == 1
    assert sm["cost_text"] == "$0.37" and sm["status"] == "list"
    assert len({r["id"] for r in res["rows"]}) == len(res["rows"])  # каждый кандидат ровно один раз


def _must(text: str, rows: list[dict], *, where: str, cost: bool = True) -> None:
    """В выводе есть каждый кандидат со статусом, причиной, оговоркой и второй версией досье; необработанные; цена."""
    for r in rows:
        assert r["name"].split(" / ")[0] in text, (where, r["name"])
        if r["doubt"]:
            assert r["doubt"][:40] in text, (where, r["name"], r["doubt"])
        for v in r["versions"]:
            assert "ZR_ONLY_RETAIL" in v and "ZR_ONLY_RETAIL" in text, where
        if r["status"] in ("unfit", "pending") and r["reason"]:
            assert r["reason"][:30] in text, (where, r["name"], r["reason"])
    assert "Не обработано: 2" in text, where
    if cost:
        assert "$0.37" in text, where
    assert "STALE_TEXT" not in text, where


def test_reports_html_md_docx_match_the_structure(dossier_session):
    rows = O.rows(dossier_session["selection"])
    for name, render in (("md", render_md), ("html", render_html), ("docx", lambda v: docx_text(render_docx(v)))):
        text = render(View(copy.deepcopy(dossier_session)))
        _must(text, rows, where=name)
        assert "Статус итога: список для обсуждения" in text, name


def test_excel_matches_the_structure(dossier_session):
    sheets = xlsx_text(selection_xlsx(copy.deepcopy(dossier_session)))
    assert list(sheets)[0] == "Сводка"
    rows = O.rows(dossier_session["selection"])
    _must("\n".join(sheets.values()), rows, where="xlsx")
    assert "Не обработано | 2" in sheets["Сводка"] and "Стоимость заседания | $0.37" in sheets["Сводка"]
    assert "Статус итога | Список для обсуждения" in sheets["Сводка"]
    # у каждой строки досье — свой статус, оговорка и конфликт в своих колонках
    conflict = next(r for r in rows if r["conflict"])
    line = next(x for x in sheets["Досье"].splitlines() if conflict["name"] in x)
    assert line.startswith("Под вопросом") and "противоречат" in line and "ZR_ONLY_RETAIL" in line
    assert "Nimbus Softgel" in sheets["Не вошли в предел"] and "за пределом" in sheets["Не вошли в предел"]


def _app(tmp_path):
    from council.web import app as W
    from tests.test_audit_stage_c import scfg
    path = tmp_path / "config.yaml"
    path.write_text(scfg(tmp_path).model_dump_json(), encoding="utf8")
    app = W.create_app(path, mock_delay=0, password="")
    ep = {r.name: r.endpoint for r in app.routes if getattr(r, "endpoint", None)}
    return W, ep


def test_site_cards_and_finalists_file_match_the_structure(dossier_session, tmp_path):
    W, ep = _app(tmp_path)
    rows = O.rows(dossier_session["selection"])
    stored = dossier_session

    class Stop(Exception):
        pass
    got = {}

    def intercept(*a, **kw):
        got.update(kw)
        raise Stop()
    with (patch.object(W.Archive, "load", side_effect=lambda *a: copy.deepcopy(stored)),
          patch.object(W.Archive, "request_of", return_value={"mock": True}),
          patch.object(W.Archive, "view", return_value=SimpleNamespace(title_text="Демо")),
          patch.object(W.Checkpoint, "create", side_effect=intercept)):
        cards = asyncio.run(ep["selection_dossiers"]("demo"))
        ids = [r["id"] for r in rows if r["status"] in ("fit", "maybe", "unfit")]
        with pytest.raises(Stop):
            asyncio.run(ep["selection_debate"]("demo", W.FinalistsRequest(ids=ids)))
    # карточки сайта: те же статус, причина, оговорка и вторая версия
    flat = {c["id"]: c for g in cards["groups"].values() for c in g}
    for r in rows:
        if r["status"] in ("fit", "maybe", "unfit"):
            c = flat[r["id"]]
            assert (c["status_ru"], c["doubt"], c["other"], c["reason"]) == (r["status_ru"], r["doubt"], r["versions"],
                                                                            r["reason"])
    assert cards["summary"]["unprocessed"] == 2 and cards["summary"]["cost_text"] == "$0.37"
    # старая запись без поля режима — карточки всё равно строятся
    bare = {k: v for k, v in copy.deepcopy(stored).items() if k != "mode"}
    with patch.object(W.Archive, "load", return_value=bare):
        assert asyncio.run(ep["selection_dossiers"]("demo"))["groups"]["maybe"]
    # файл финалистов: каждый выбранный со статусом и оговоркой, сверху — сводка исходного отбора
    docs = "\n".join(a.text for a in got["attachments"] if a.name.startswith("finalisty"))
    _must(docs, [r for r in rows if r["id"] in ids], where="finalisty")
    for r in rows:
        if r["id"] in ids:
            assert f"Статус: {r['status_ru']}" in docs
    assert "Выбрано для обсуждения: " in docs and "Статус итога: список для обсуждения" in docs


def test_screen_and_bot_show_unprocessed(dossier_session):
    d = copy.deepcopy(dossier_session)
    scr = summarize(d)
    assert "Не обработано: 2 — не проверены из-за предела: 1; досье не собрано: 1 (остались «под вопросом»)." \
        in scr["coverage"]["lines"]
    lines = "\n".join(_status_lines(View(d)))
    assert "Не обработано: 2" in lines


def test_old_session_text_is_rebuilt_from_data_and_bad_data_keeps_it(dossier_session):
    d = copy.deepcopy(dossier_session)
    v = View(d)
    assert d["verdict"]["final_answer"] == "STALE_TEXT"  # список архива и статистика текст не пересобирают
    assert "STALE_TEXT" not in v.final_answer and "ZR_ONLY_RETAIL" in v.final_answer
    old = copy.deepcopy(dossier_session)
    del old["selection"]["conclusion"]  # заседание до сохранения вывода — текст не трогаем
    assert View(old).final_answer == "STALE_TEXT"
    broken = copy.deepcopy(dossier_session)
    broken["selection"]["conclusion"] = {"next_steps": 5}  # не читается — остаётся сохранённый
    assert View(broken).final_answer == "STALE_TEXT"
    # из архива на сайте — тоже пересобранный текст
    from council.web.app import events_from_result
    ev = events_from_result(copy.deepcopy(dossier_session), "x")
    verdict = next(e for e in ev if e["type"] == "verdict")
    assert "ZR_ONLY_RETAIL" in str(verdict) and "STALE_TEXT" not in str(verdict)


# --------------------------------------------------------------------------------------------- табличный метод

@pytest.fixture(scope="module")
def table_session() -> dict:
    r = asyncio.run(table_council("find").run("Найти производителей", mode="selection"))
    d = r.to_dict()
    sel = d["selection"]
    sel["unchecked"] = [{"id": "U1", "name": "Umbra Caps"}]
    d["total_cost_usd"] = COST
    return d


def test_table_excel_has_summary_statuses_and_unchecked(table_session):
    sheets = xlsx_text(selection_xlsx(copy.deepcopy(table_session), {"A2": 0}))
    assert list(sheets)[0] == "Сводка" and "Стоимость заседания | $0.37" in sheets["Сводка"]
    assert "Не удалось проверить" in sheets and "Umbra Caps" in sheets["Не удалось проверить"]
    assert "Ранг на листе «Ранг» пересчитан с вашими весами" in sheets["Сводка"]
    rows = O.rows(table_session["selection"])
    ranked = [r for r in rows if r["rank"] is not None]
    for r in ranked:
        line = next(x for x in sheets["Ранг"].splitlines() if f"| {r['name']} |" in x)
        assert r["status_ru"] in line
    win = next(r for r in ranked if r["winner"])
    assert "— решение заседания" in next(x for x in sheets["Ранг"].splitlines() if f"| {win['name']} |" in x)
    sm = O.summary(table_session)
    assert f"Не обработано | {sm['unprocessed']}" in sheets["Сводка"] and sm["counts"]["unchecked"] == 1
    md = render_md(View(copy.deepcopy(table_session)))
    assert sm["unprocessed_line"] in md and "Umbra Caps" in md


def test_table_card_counts_all_rows_not_only_shown():
    """На карточке — первые 12 строк допуска, но счёт «допущено / на уточнении / исключено» — по всем, как в Excel."""
    objs = [{"id": f"O{i}", "name": f"Obj{i:02}"} for i in range(1, 21)]
    rank = [{"object": o["id"], "rank": i, "score": 100 - i} for i, o in enumerate(objs, 1)]
    elig = {o["id"]: {"status": "fail" if i % 5 == 0 else "unknown" if i % 4 == 0 else "pass",
                      "items": {"C1": {"name": "GMP", "status": "fail" if i % 5 == 0 else
                                       "unknown" if i % 4 == 0 else "pass", "why": "нет данных"}}}
            for i, o in enumerate(objs, 1)}
    d = {"mode": "selection", "verdict": {"winner": "Obj01"},
         "selection": {"method": "table", "objects": objs, "ranking": rank, "eligibility": elig, "winner": "O1"}}
    scr = summarize(d)
    rows = O.rows(d["selection"])
    want = {"eligible": sum(r["status"] == "eligible" for r in rows), "pending": sum(r["status"] == "conditional" for r in rows),
            "excluded": sum(r["status"] == "violates" for r in rows)}
    assert len(scr["rows"]) == 12 and scr["more"] == 8
    assert {k: scr["counts"][k] for k in want} == want == {"eligible": 12, "pending": 4, "excluded": 4}
    # причины у строки карточки — те же, что в Excel и отчёте
    by = {r["id"]: r for r in rows}
    for row in scr["rows"]:
        if row["status"] != "eligible":
            assert row["issues"] == by[row["label"]]["issues"]
    rows_v = View(d).decision_rows
    assert rows_v[-1]["name"] == "ещё 8" and "допущено 12, на уточнении 4, исключено 4" in rows_v[-1]["why"]


# --------------------------------------------------------------------------------------------------- совет

def test_council_card_rows_are_in_every_report():
    from tests.test_stage_g1 import OPTS3, _r03, go
    from tests.test_stage_g2 import follows
    r, _ = go(_r03(follows), options=OPTS3)
    d = r.to_dict()
    rows = View(copy.deepcopy(d)).decision_rows
    assert rows
    cost = View(d).cost_text
    assert cost == O.money(View(d).cost)
    for name, text in (("md", render_md(View(copy.deepcopy(d)))), ("html", render_html(View(copy.deepcopy(d)))),
                       ("docx", docx_text(render_docx(View(copy.deepcopy(d)))))):
        for row in rows:
            assert row["status"] in text and (row["why"] == "—" or row["why"][:40] in text), (name, row)
        assert cost in text, name
