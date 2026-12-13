"""Этап Д1 (повторный аудит 13.12): охват «Отбора» — план поиска выполняется целиком, полнота оценивается отдельно
(S03, S04), предел списка оставляет место каждому обязательному поиску (S19), длинный список «подходят» председатель
разбирает частями (S09), на экране решения — охват: сколько найдено, сколько дошло до сравнения, что пропущено."""
from __future__ import annotations

import asyncio
import json
import re

from council.client import Completion
from council.config import CouncilConfig
from council.decision import coverage, summarize
from council.mock import MockClient
from council.modes import selection as M
from council.reports.docx import render_docx
from council.reports.html import render_html
from council.reports.md import render_md
from council.reports.view import View
from council.session import Council
from council.telegram.bot import _status_lines
from council.web.app import events_from_result


def cfg(path, **opts):
    return CouncilConfig.model_validate({
        "mode": "selection", "members": [{"name": n, "model": "test/" + n} for n in "abcd"], "chair": "a",
        "runs_dir": str(path), "max_cost_usd": 5,
        "selection": {"reuse_sessions": False, "lists": 0, "discover_by": "search", **opts}})


class Market(MockClient):
    """Рынок по направлениям: что находит каждое; досье — по названию; остальное — демо."""

    def __init__(self, frame, finds=None, dossier=None, part=None):
        super().__init__(delay=0)
        self.frame = {"refined_question": "Найти производителей", "object_kind": "производитель",
                      "attributes": [{"name": "Мощность", "kind": "number", "better": "high", "weight": 5}], **frame}
        self.finds = finds or {}
        self.dossier = dossier or (lambda nm: {"name": nm, "fit": "unknown"})
        self.part = part
        self.searched: list[str] = []
        self.dossiers: list[str] = []
        self.prompts: dict[str, list[str]] = {}

    async def complete(self, model, messages, **kw):
        meta = kw.get("meta") or {}
        stage = meta.get("stage")
        text = messages[-1]["content"]
        self.prompts.setdefault(stage, []).append(text)
        if stage == "frame":
            out = self.frame
        elif stage == "discover":
            self.searched.append(meta["angle"])
            out = {"items": [{"name": n} for n in self.finds.get(meta["angle"], [])]}
        elif stage == "dossier":
            rows = re.findall(r"(?m)^(\d+)\. (.+?)(?: \(also| — |$)",
                              text.split("Companies:")[-1].split("\n\nFor each")[0])
            self.dossiers += [n for _, n in rows]
            out = {"items": [{"n": int(i), **self.dossier(n)} for i, n in rows]}
        elif stage == "review_part":
            if self.part is not None:
                out = self.part(meta, text)
            else:
                out = {"leaders": [{"n": int(n), "why": "наибольшая мощность"} for n, f in
                                   re.findall(r"(?m)^(\d+)\. .+?: .*?(\d+) kg/month", text) if int(f) >= 1000]}
        elif stage == "conclusion":
            out = {"summary": "Сравнение кандидатов (тест)."}
        elif stage == "angles":
            out = {"angles": []}
        else:
            return await super().complete(model, messages, **kw)
        if isinstance(out, BaseException):
            raise out
        return Completion(text=json.dumps(out, ensure_ascii=False), model=model)


def run(tmp_path, mock, q="Найти производителей", pages=None, **opts):
    async def links(urls, **_):
        return {u: {"status": "ok", "text": (pages or {}).get(u, "")} for u in urls}
    c = Council(cfg(tmp_path, **opts), mock, link_checker=links)
    return asyncio.run(c.run(q, mode="selection")).to_dict()


# ------------------------------------------------------------------ план поиска: волны, контрольный поиск (S03, S04)

def test_plan_waves_required_in_packs_and_optional_tail():
    req = [f"r{i}" for i in range(21)]
    w = M.plan_waves(req, ["o1", "o2", "o3"], True)
    assert [x["kind"] for x in w] == ["must", "must", "optional"]
    assert w[0]["angles"] == req[:20] and w[1]["angles"] == ["r20", "o1", "o2"] and w[2]["angles"] == ["o3"]
    assert M.plan_waves([], [f"a{i}" for i in range(8)], True) == [
        {"angles": ["a0", "a1", "a2", "a3"], "kind": "must"}, {"angles": ["a4", "a5", "a6", "a7"], "kind": "optional"}]
    assert [x["kind"] for x in M.plan_waves(req, ["o1"], False)] == ["must", "must"]


def test_s03_control_search_finds_new_so_the_plan_continues(tmp_path):
    routes = [f"route {i}" for i in range(1, 9)]
    finds = {r: ["Popular Aurora"] if i < 4 else ["Specialty Zenith"] for i, r in enumerate(routes)}
    m = Market({"angles": routes}, finds)
    d = run(tmp_path, m)
    assert set(m.searched) == set(routes)  # первые четыре нашли одного и того же — но контрольный нашёл второго
    assert set(m.dossiers) == {"Popular Aurora", "Specialty Zenith"}
    kinds = [r["kind"] for r in d["selection"]["discovery"]["rounds"]]
    assert kinds == ["must", "control", "rest"]
    plan = d["selection"]["discovery"]["plan"]
    assert plan["counts"]["done"] == 8 and not plan["counts"]["not_done"]


def test_s03_saturated_list_skips_the_rest_with_a_reason(tmp_path):
    routes = [f"route {i}" for i in range(1, 9)]
    m = Market({"angles": routes}, {r: ["Popular Aurora"] for r in routes})
    d = run(tmp_path, m)
    assert len(m.searched) == 5  # четыре + контрольный
    items = {x["angle"]: x for x in d["selection"]["discovery"]["plan"]["items"]}
    assert items["route 5"]["status"] == "done"
    assert all(items[f"route {i}"]["status"] == "skipped" and "контрольный поиск не нашёл новых" in items[f"route {i}"]["reason"]
               for i in (6, 7, 8))
    cov = coverage(d["selection"])
    assert "Направления поиска: выполнено 5 из 8." in cov["lines"]
    assert any("Не выполнены направления поиска: route 6; route 7; route 8" in g for g in cov["gaps"])


def test_s04_all_required_searches_run(tmp_path):
    req = [f"mandatory {i}" for i in range(1, 22)]
    finds = {r: ["Popular Aurora"] for r in req}
    finds[req[-1]] = ["Specialty Zenith"]
    m = Market({"required_angles": req}, finds)
    d = run(tmp_path, m)
    assert set(m.searched) == set(req) and "Specialty Zenith" in m.dossiers
    c = d["selection"]["discovery"]["plan"]["counts"]
    assert c["required"] == 21 and c["required_done"] == 21
    by = {x["angle"]: x for x in d["selection"]["discovery"]["plan"]["items"]}
    assert by[req[-1]]["unique"] == 1 and by[req[0]]["unique"] == 0


def test_failed_direction_is_named_and_not_counted_in_completeness(tmp_path):
    from council.client import ProviderError

    class Flaky(Market):
        async def complete(self, model, messages, **kw):
            if (kw.get("meta") or {}).get("angle") == "broken":
                raise ProviderError("поиск недоступен")
            return await super().complete(model, messages, **kw)

    m = Flaky({"angles": ["good", "broken", "other"]}, {"good": ["A1", "B1"], "other": ["A1"]})
    d = run(tmp_path, m, discover_waves=False)
    by = {x["angle"]: x for x in d["selection"]["discovery"]["plan"]["items"]}
    assert by["broken"]["status"] == "failed" and by["broken"]["reason"] == "ни один поиск не ответил"
    assert d["selection"]["discovery"]["rounds"][0]["ok"] == 2


# ------------------------------------------------------------------ предел списка: место обязательным поискам (S19)

def test_s19_cap_keeps_a_place_for_each_required_search(tmp_path):
    common = [f"Atlas Plant {i:03}" for i in range(10)]
    m = Market({"required_angles": ["industry catalogue", "niche category", "trade fair"]},
               {"industry catalogue": common, "trade fair": common, "niche category": ["Zenith Specialty"]})
    d = run(tmp_path, m, max_candidates=10, rounds=1)
    assert "Zenith Specialty" in m.dossiers and len(m.dossiers) == 10
    cap = d["selection"]["discovery"]["cap"]
    assert cap["limit"] == 10 and cap["cut"] == 1 and not cap["uncovered"]
    assert [p["name"] for p in d["selection"]["pending"]] == ["Atlas Plant 009"]


def test_cap_with_more_required_searches_than_places_names_the_uncovered():
    ents = [{"id": f"O{i}", "name": f"N{i}", "angles": [f"cat {i} · m"]} for i in range(5)]
    keep, over, meta = M.cap_with_quota(ents, 3, [f"cat {i}" for i in range(5)])
    assert [e["id"] for e in keep] == ["O0", "O1", "O2"] and meta["uncovered"] == ["cat 3", "cat 4"]


# ------------------------------------------------------------------ вывод председателя по частям (S09)

def _fit61(tmp_path, part=None):
    names = [f"Atlas Plant {i:03}" for i in range(60)] + ["Zenith Specialty"]
    pages = {f"https://p{i:03}.example/": n + " own factory" for i, n in enumerate(names)}
    m = Market({"objects": names}, dossier=lambda n: {
        "name": n, "sources": [f"https://p{names.index(n):03}.example/"], "fit": "yes",
        "facts": "10000 kg/month" if n == "Zenith Specialty" else "10 kg/month"}, part=part)
    return run(tmp_path, m, q="Проверить производителей и найти лидера по мощности", pages=pages, start="check"), m


def test_s09_long_fit_list_is_reviewed_in_parts(tmp_path):
    d, m = _fit61(tmp_path)
    sel = d["selection"]
    assert len(sel["groups"]["fit"]) == 61 and len(m.prompts["review_part"]) == 2
    assert all("Criteria: Мощность" in p for p in m.prompts["review_part"])  # одни критерии у всех частей
    final = m.prompts["conclusion"][-1]
    assert "compared in 2 parts" in final
    first = final.split("Fit (by the dossier):")[1].strip().splitlines()[0]
    assert first.startswith("- Zenith Specialty") and "10000 kg/month" in first  # лидер части — первым и подробно
    rv = sel["review"]
    assert rv["parts"] == 2 and rv["reviewed"] == 61 and rv["leaders"] == [next(
        o["id"] for o in sel["objects"] if o["name"] == "Zenith Specialty")]
    assert any("разобрал 2 частями" in x for x in coverage(sel)["lines"])


def test_s09_failed_part_is_visible_in_coverage(tmp_path):
    from council.client import ProviderError

    def part(meta, text):
        return ProviderError("нет ответа") if meta.get("part") == 2 else {"leaders": [{"n": 1, "why": "x"}]}
    d, _ = _fit61(tmp_path, part)
    rv = d["selection"]["review"]
    assert rv["failed_parts"] == 1 and rv["reviewed"] == 60
    assert any("Не разобрано частей списка «подходят»: 1" in g for g in coverage(d["selection"])["gaps"])


def test_short_fit_list_has_no_part_review(tmp_path):
    m = Market({"objects": ["Alpha Plant", "Beta Plant"]},
               dossier=lambda n: {"name": n, "fit": "yes", "sources": ["https://x.example/"]})
    d = run(tmp_path, m, start="check", pages={"https://x.example/": "Alpha Plant Beta Plant"})
    assert "review_part" not in m.prompts and d["selection"]["review"]["parts"] == 0


# ------------------------------------------------------------------ экран решения: охват

def test_dossier_screen_is_a_list_with_coverage_everywhere(tmp_path):
    routes = [f"route {i}" for i in range(1, 9)]
    m = Market({"angles": routes}, {r: ["Popular Aurora"] for r in routes},
               dossier=lambda n: {"name": n, "fit": "partly"})
    d = run(tmp_path, m)
    dec = summarize(d)
    assert dec["status"] == "list" and dec["title"] == "Список для обсуждения" and dec["kind"] == "dossier"
    assert dec["head"].startswith("Подходят 0 · под вопросом 1")
    texts = [c["text"] for c in dec["changes"]]
    assert any(t.startswith("Не выполнены направления поиска") for t in texts)
    assert any("подтверждение может добавить её к «подходят»" in t for t in texts)
    v = View(d)
    md, html = render_md(v), render_html(v)
    assert "Статус итога: список для обсуждения" in md and "**Охват:** Найдено кандидатов: 1" in md
    assert "Что может изменить список" in md and "Что может изменить список" in html and "Охват:" in html
    import io
    from docx import Document
    doc = "\n".join(p.text for p in Document(io.BytesIO(render_docx(v))).paragraphs)
    assert "Охват: Найдено кандидатов: 1" in doc
    bot = "\n".join(_status_lines(v, 2))
    assert "🔎" in bot and "Что может изменить список" in bot
    ev = events_from_result(d, "x")
    assert any(e["type"] == "decision" and e["status"] == "list" for e in ev)


def test_table_screen_says_best_among_checked_when_some_never_reached_the_table():
    sel = {"method": "table", "start": "find", "candidates": 30, "ranking": [{"object": "O1", "rank": 1, "score": 80}],
           "objects": [{"id": "O1", "name": "Альфа"}], "excluded": [{"id": "O2"}],
           "pending": [{"id": f"O{i}", "reason": "не выяснено"} for i in range(3, 10)],
           "discovery": {"completeness": {"share": 0.6}}}
    dec = summarize({"mode": "selection", "verdict": {"winner": "O1"}, "selection": sel})
    assert dec["scope"] == "лучший среди проверенных — не все найденные сравнивались"
    assert "Подробно сравнено (таблица): 1; исключено при отсеве: 1; не дошли до таблицы: 7." in dec["coverage"]["lines"]
    assert any(c["kind"] == "coverage" for c in dec["changes"])


def test_old_dossier_archive_without_plan_still_has_coverage():
    sel = {"method": "dossier", "start": "find", "candidates": 250, "groups": {"fit": [f"O{i}" for i in range(230)],
           "maybe": [], "unfit": []}, "pending": [], "dossier_stats": {"total": 250, "searched": 250, "memory": 0},
           "discovery": {"completeness": {"share": 0.8}}}
    dec = summarize({"mode": "selection", "verdict": {"winner": ""}, "selection": sel})
    assert dec["status"] == "list"
    assert "В выводе председателя — 200 из 230 «подходят»." in dec["coverage"]["lines"]
    assert not any("Направления поиска" in x for x in dec["coverage"]["lines"])
