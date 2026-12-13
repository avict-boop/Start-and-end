"""Этап Г1 (повторный аудит 13.12): обязательные условия к варианту — статусы «да / нет / неизвестно / спорно»,
запрет выбрать установленное «нет», «подходящих нет», исходная версия при смене подхода (№06), проверка фактов
нового победителя (№09), допуск в табличном «Отборе» отдельно от баллов (S17)."""
from __future__ import annotations

import asyncio
import json
from unittest.mock import patch

import pytest

from council import conditions as C
from council import selection as S
from council.client import Completion, ProviderError
from council.config import CouncilConfig
from council.mock import MockClient
from council.modes import common
from council.modes import selection as M
from council.reports.docx import render_docx
from council.reports.html import render_html
from council.reports.md import render_md
from council.reports.view import View
from council.schemas import Ballot, Framing, Proposal, RequirementList, condition_mark
from council.session import BudgetExceeded, Council


class Probe(MockClient):
    """Подставляет ответы по этапам; остальное — демо-ответы."""

    def __init__(self, response):
        super().__init__(delay=0)
        self.response = response
        self.inputs: list[tuple[str, str, dict, str]] = []
        self.events: list[tuple[str, dict]] = []

    async def complete(self, model, messages, **kwargs):
        meta = kwargs["meta"]
        prompt = json.dumps(messages, ensure_ascii=False)
        self.inputs.append((meta["stage"], meta["member"], meta, prompt))
        answer = self.response(meta["stage"], meta["member"], meta, prompt)
        if answer is None:
            return await super().complete(model, messages, **kwargs)
        return Completion(model=model, text=json.dumps(answer, ensure_ascii=False), citations=[])

    def seen(self, stage: str, text: str) -> int:
        return sum(text in p for s, _, _, p in self.inputs if s == stage)

    def n_calls(self, stage: str) -> int:
        return sum(1 for s, *_ in self.inputs if s == stage)


def go(response, n=5, cfg=None, q="Выбрать лучший вариант", **kw):
    config = CouncilConfig.model_validate(
        dict(chair="a", members=[dict(name=m, model="local/" + m) for m in "abcdefgh"[:n]]) | (cfg or {}))
    p = Probe(response)
    c = Council(config, p, seed=42, on_event=lambda e, **d: p.events.append((e, d)))
    return asyncio.run(c.run(q, **kw)), p


def ideas_ok(meta):
    return [{"id": i, "decision": "included", "reason": "использовано"} for i in meta.get("ideas") or []]


# ------------------------------------------------------------------------------------------------ разбор

def test_requirement_kinds_from_model_and_fallback():
    f = Framing.model_validate({"refined_question": "q", "criteria": ["a"], "requirements": [
        "Ответ на русском языке", {"text": "Срок не более 10 дней", "kind": "condition"},
        {"text": "Привести таблицу", "kind": "format"}, "Цена до 100", "Только краткосрочные кредиты"]})
    assert f.requirements[1] == "Срок не более 10 дней"
    assert f.requirement_kinds == ["format", "condition", "format", "condition", "condition"]
    rl = RequirementList.model_validate({"requirements": ["Срок доставки строго не более 10 дней", "Не более 500 слов"]})
    assert rl.requirement_kinds == ["condition", "format"]
    assert C.conditions_of(f.requirements, f.requirement_kinds) == [
        {"id": "R2", "text": "Срок не более 10 дней"}, {"id": "R4", "text": "Цена до 100"},
        {"id": "R5", "text": "Только краткосрочные кредиты"}]


def test_condition_marks_in_any_shape():
    assert condition_mark("no: «Срок доставки 23 дня»") == {"status": "fail", "quote": "Срок доставки 23 дня", "note": ""}
    assert condition_mark("нет данных")["status"] == "unclear"
    assert condition_mark("не соответствует — нет фабрики")["status"] == "fail"
    assert condition_mark("да, 9 дней")["status"] == "pass"
    assert condition_mark("maybe") is None
    b = Ballot.model_validate({"ranking": ["A", "B"], "conditions": {
        "Proposal A": {"r1": "no «23 дня»"}, "B": [{"id": "R1", "status": "yes"}]}})
    assert b.conditions == {"A": {"R1": {"status": "fail", "quote": "23 дня", "note": ""}},
                            "B": {"R1": {"status": "pass", "quote": "", "note": ""}}}
    b = Ballot.model_validate({"ranking": ["A"], "conditions": [{"label": "A", "req": "R2", "status": "нет", "quote": "x"}]})
    assert b.conditions["A"]["R2"]["status"] == "fail"


def _ballots(marks: dict[str, dict[str, str]]) -> dict[str, Ballot]:
    return {v: Ballot.model_validate({"ranking": ["A"], "conditions": {"A": {"R1": m}}}) for v, m in marks.items()}


def test_judge_needs_majority_and_a_real_quote():
    conds = [{"id": "R1", "text": "Срок не более 10 дней"}]
    props = {"A": Proposal(title="План", summary="Срок доставки 23 дня, цена 85.")}
    j = lambda marks, authors=None: C.judge(conds, props, authors or {"A": None}, _ballots(marks))["A"]  # noqa: E731
    # большинство и цитата из текста варианта — установленное «нет»
    assert j({"v1": "no: «Срок доставки 23 дня»", "v2": "no", "v3": "yes"})["status"] == "fail"
    # одно замечание без подтверждения — «спорно», не исключение
    assert j({"v1": "no: «срок большой»", "v2": "yes", "v3": "yes"})["status"] == "conflict"
    # цитаты нет в тексте варианта — выдумана: не «нет», а «спорно»
    assert j({"v1": "no: «Срок 40 дней»", "v2": "no: «Срок 40 дней»", "v3": "yes"})["status"] == "conflict"
    # один судья с проверенной цитатой — достаточно (двух участников)
    assert j({"v1": "no: «23 дня»"})["status"] == "fail"
    # один судья без цитаты — нет
    assert j({"v1": "no"})["status"] == "conflict"
    # единодушно без цитаты (нарушение пропуском) — установлено
    assert j({"v1": "no", "v2": "no"})["status"] == "fail"
    assert j({"v1": "unclear", "v2": "yes"})["status"] == "unknown"
    assert j({})["status"] == "unknown"
    assert j({"v1": "yes", "v2": "yes", "v3": "unclear"})["status"] == "pass"
    # автор варианта его не судит
    assert j({"v1": "yes", "v2": "no: «23 дня»", "v3": "no: «23 дня»"}, {"A": "v2"})["items"]["R1"]["judged"] == 2


# ----------------------------------------------------------------------------- №06: исходная версия и ручные критерии

MARK = "HYBRID_BEST"


def _r06(with_marks=True, req=True):
    def reply(stage, member, meta, prompt):
        if stage == "framing":
            return {"requirements": [{"text": "Срок доставки строго не более 10 дней", "kind": "condition"}]
                    if req else []}
        if stage == "proposal":
            return {"title": "Поставка", "summary": ("Срок доставки 9 дней, цена 80. " + MARK) if member == "b"
                    else "Срок доставки 23 дня, цена 85."}
        if stage == "critique":
            return {"reviews": [{"label": l, "scores": {"Срок": 6}} for l in meta["labels"]]}
        if stage == "revision":
            return {"title": "Оптовая поставка", "summary": "Срок доставки 23 дня, цена 85.", "position": "switched",
                    "changes": "Перешёл на оптовую поставку."}
        if stage == "vote":
            labels = meta["labels"]
            nine = {l for l in labels if MARK in prompt.split(f"### Proposal {l}:")[1].split("### Proposal")[0]}
            out = {"ranking": sorted(labels, key=lambda l: (l in nine, l))}  # голосующим нравится «23 дня»
            if with_marks:
                out["conditions"] = {l: {"R1": "yes" if l in nine else "no: «Срок доставки 23 дня»"} for l in labels}
            return out
    return reply


def test_06_manual_criteria_still_get_conditions_and_the_compliant_original_wins():
    r, p = go(_r06(), mode="debate", q="Срок доставки строго не более 10 дней", criteria=["Срок"])
    assert r.criteria == ["Срок"] and r.requirements == ["Срок доставки строго не более 10 дней"]
    assert r.requirement_kinds == ["condition"]
    assert p.seen("vote", "Hard CONDITIONS") == 5
    assert len(r.proposals) == 5 and r.kept_originals  # исходный план «9 дней» вернулся отдельным вариантом
    kept = next(iter(r.kept_originals))
    assert MARK in r.proposals[kept].summary and "исходная версия" in r.proposals[kept].title
    assert r.authors[kept] == "b" and p.seen("vote", MARK) == 4  # автор за свою исходную версию не голосует
    assert r.verdict.winner == kept and r.verdict.acceptable is not False
    assert {l: e["status"] for l, e in r.conditions["options"].items()} == {
        l: ("pass" if l == kept else "fail") for l in r.proposals}
    v = View(r.to_dict())
    assert v.excluded_leader_line and not v.deviation_line
    assert "Условия по вариантам" in render_md(v) and "исходная версия" in render_md(v)
    assert any(e == "kept_originals" for e, _ in p.events) and any(e == "conditions" for e, _ in p.events)


def test_06_no_conditions_no_extra_options():
    r, p = go(_r06(req=False), mode="debate", q="Подобрать поставку", criteria=["Срок"])
    assert len(r.proposals) == 4 and not r.kept_originals and not r.conditions
    assert p.seen("vote", "Hard CONDITIONS") == 0


# ------------------------------------------------------------------------- №02 и выбор председателя

def _r02(verdict):
    def reply(stage, member, meta, prompt):
        if stage == "framing":
            return {"refined_question": "Купить только при цене до 100", "criteria": ["Цена", "Срок"],
                    "requirements": ["Цена не выше 100"]}
        if stage == "vote":
            return {"ranking": sorted(meta["labels"]), "conditions": {
                "A": {"R1": "no: «Цена 130»"}, "B": {"R1": "no: «Цена 140»"}}}
        if stage == "verdict":
            return verdict(meta)
    return reply


def test_02_chair_down_and_every_option_breaks_a_condition():
    def down(meta):
        raise ProviderError("недоступен")
    r, _ = go(_r02(down), options=["Север. Цена 130", "Юг. Цена 140"], q="Купить только при цене до 100")
    v = r.verdict
    assert v.acceptable is False and v.unfinished and "Цена 130" in v.decisive_defects[0]
    assert "подходящих вариантов нет" in v.why
    titles = [t for _, t, _ in View(r.to_dict()).callouts]
    assert titles[:2] == ["Итог не завершён", "Ни один вариант не подходит"]


def test_02_debate_all_fail_forces_no_fit_even_if_chair_says_otherwise():
    def says_ok(meta):
        return {"winner": meta["leader"], "final_answer": "Берите Север.", "why": "дешевле", "acceptable": True,
                "ideas": ideas_ok(meta)}
    r, p = go(_r02(says_ok), options=["Север. Цена 130", "Юг. Цена 140"], q="Купить только при цене до 100")
    assert r.verdict.acceptable is False and r.verdict.decisive_defects
    assert p.seen("verdict", "Every option has an established violation") == 1


def _r03(verdict, c_mark="unclear"):
    def reply(stage, member, meta, prompt):
        if stage == "framing":
            return {"refined_question": "q", "criteria": ["Цена"],
                    "requirements": [{"text": "Цена не выше 100", "kind": "condition"}]}
        if stage == "vote":
            return {"ranking": ["A", "B", "C"], "conditions": {
                "A": {"R1": "no: «Цена 130»"}, "B": {"R1": c_mark}, "C": {"R1": "yes"}}}
        if stage == "verdict":
            return verdict(meta)
    return reply


OPTS3 = ["Север. Цена 130", "Юг. Цена не указана", "Запад. Цена 90"]


def test_chair_cannot_pick_an_established_violation():
    def stubborn(meta):
        return {"winner": "A", "final_answer": "Берём Север.", "why": "лучший", "ideas": ideas_ok(meta)}
    r, p = go(_r03(stubborn), options=OPTS3, q="Купить при цене до 100")
    assert p.n_calls("verdict") == 3 and r.verdict.winner == "B" and r.verdict.unfinished  # запасной итог — из подходящих
    assert "нарушает обязательное условие" in r.verdict.why
    assert p.seen("verdict", "CANNOT be the winner") == 3


def test_leader_excluded_best_allowed_is_not_a_deviation_but_conditional():
    def follows(meta):
        return {"winner": meta["leader"], "final_answer": "Берём Юг.", "why": "лучший из подходящих",
                "ideas": ideas_ok(meta)}
    r, p = go(_r03(follows), options=OPTS3, q="Купить при цене до 100")
    assert r.verdict.winner == "B" and not r.verdict.deviation and p.n_calls("verdict") == 1
    v = View(r.to_dict())
    assert not v.deviation_line and v.excluded_leader_line.startswith("Лидер голосования A")
    assert "не подтверждено" in v.conditional_line and "R1" in v.conditional_line
    assert [t for _, t, _ in v.callouts][:2] == ["Лидер голосования нарушает обязательное условие", "Выбор условный"]
    # B подтверждён — выбор не условный
    r, _ = go(_r03(follows, c_mark="yes"), options=OPTS3, q="Купить при цене до 100")
    assert r.verdict.winner == "B" and not View(r.to_dict()).conditional_line


def test_format_requirements_do_not_exclude():
    def reply(stage, member, meta, prompt):
        if stage == "framing":
            return {"refined_question": "q", "criteria": ["Польза"],
                    "requirements": [{"text": "Ответ таблицей", "kind": "format"}]}
        if stage == "vote":
            assert "Hard CONDITIONS" not in prompt
            return None
    r, _ = go(reply, mode="quick")
    assert r.requirements == ["Ответ таблицей"] and not r.conditions and r.verdict.acceptable is not False


# ---------------------------------------------------------------------------------------- №09

def _r09(stage, member, meta, prompt):
    if stage == "vote":
        return {"ranking": ["A", "B", "C"]}
    if stage == "factcheck":
        if meta.get("label") == "C":
            return {"claims": [{"claim": "Юг — производитель", "status": "refuted",
                                "sources": ["https://example.invalid/south"]}]}
        return {"claims": [{"claim": "Собственная фабрика", "status": "refuted",
                            "sources": ["https://example.invalid/owner"]},
                           {"claim": "Срок", "status": "confirmed", "sources": ["нет данных"]}]}
    if stage == "verdict":
        return {"winner": "C", "why": "Два лидера лишились основания.", "final_answer": "Выбрана компания Юг.",
                "deviation": "fact: обе первые компании оказались посредниками по проверке фактов.",
                "ideas": ideas_ok(meta)}


OPTS9 = ["Север, фабрика", "Запад, фабрика", "Юг, фабрика"]


def test_09_new_winner_is_checked_after_the_verdict():
    r, p = go(_r09, options=OPTS9, criteria=["Владелец"], cfg={"fact_check": {"enabled": True, "top": 2}})
    assert sorted(r.fact_check) == ["A", "B", "C"] and r.fact_check["C"]["after_verdict"]
    assert r.fact_check["A"]["claims"][1]["status"] == "unclear"  # «нет данных» — не источник
    kind, text = View(r.to_dict()).winner_facts_line
    assert kind == "bad" and "Юг — производитель" in text
    ev = [d for e, d in p.events if e == "factcheck"][-1]
    assert sorted(ev["results"]) == ["A", "B", "C"]  # сайт получает все результаты вместе


def test_09_no_budget_for_the_recheck_is_said_plainly():
    real = common.fact_check

    async def limited(c, question, proposals, rows, *, labels=None, known=None):
        if labels:
            raise BudgetExceeded("лимит")
        return await real(c, question, proposals, rows, labels=labels, known=known)

    with patch.object(common, "fact_check", limited):
        r, p = go(_r09, options=OPTS9, criteria=["Владелец"], cfg={"fact_check": {"enabled": True, "top": 2}})
    assert sorted(r.fact_check) == ["A", "B"] and r.verdict.winner == "C"
    assert any("не хватило бюджета" in d["text"] for e, d in p.events if e == "warning")
    kind, text = View(r.to_dict()).winner_facts_line
    assert "не проверены" in text
    assert "Факты выбранного варианта" in [t for _, t, _ in View(r.to_dict()).callouts]


# ---------------------------------------------------------------------------------------- S17

def _sel_config(path, **opts):
    return CouncilConfig.model_validate({
        "mode": "selection", "members": [{"name": n, "model": "test/" + n} for n in "abcd"],
        "chair": "a", "runs_dir": str(path), "max_cost_usd": 2,
        "selection": {"review": [], "reuse_sessions": False, "lists": 0, "discover_by": "search", **opts}})


class SelScript(MockClient):
    def __init__(self, frame):
        super().__init__(delay=0)
        self.frame = {"refined_question": "Проверить производителей", "object_kind": "производитель",
                      "inclusion": ["собственная фабрика"], "exclusion": ["только перепродажа"], **frame}
        self.conclusion = ""

    async def complete(self, model, messages, **kw):
        stage = (kw.get("meta") or {}).get("stage")
        if stage == "frame":
            result = self.frame
        elif stage == "conclusion":
            self.conclusion = messages[-1]["content"]
            result = {"summary": "Сравнение кандидатов."}
        elif stage == "angles":
            result = {"angles": []}
        else:
            return await super().complete(model, messages, **kw)
        return Completion(text=json.dumps(result, ensure_ascii=False), model=model)


def _cell(v, status="official"):
    return {"status": status, "value": str(v), "unit": "", "url": "https://x.example/p", "quote": f"q {v}"}


def _s17(tmp_path, values):
    names = list(values)
    m = SelScript({"objects": names, "attributes": [
        {"name": "Собственная фабрика", "kind": "bool", "weight": 4, "screen": True,
         "knockout": "Нет своей фабрики", "better": "yes"},
        {"name": "Цена", "kind": "number", "weight": 6, "screen": False, "better": "low"}]})

    async def fill(c, frame, attrs, e, fillers):
        own, price = values[e["name"]]
        return {"cells": {attrs[0].id: _cell(own), attrs[1].id: _cell(price)}, "urls": []}

    c = Council(_sel_config(tmp_path, method="table", start="check"), m)
    with patch.object(M, "fill_object", fill):
        res = asyncio.run(c.run("Только с собственной фабрикой. При этом желательно дешевле.", mode="selection"))
    return res, m


def test_s17_mandatory_condition_is_not_just_a_weight(tmp_path):
    res, m = _s17(tmp_path, {"LowPrice Trading": ("нет", 10), "Real Manufacturer": ("да", 20)})
    sel = res.selection
    names = {o["id"]: o["name"] for o in sel["objects"]}
    assert names[sel["ranking"][0]["object"]] == "LowPrice Trading"  # по баллам посредник выше — ранг не тронут
    assert res.verdict.winner == "Real Manufacturer" and res.verdict.acceptable is not False
    low = next(i for i, n in names.items() if n == "LowPrice Trading")
    assert sel["eligibility"][low]["status"] == "fail"
    assert "NOT ALLOWED TO WIN" in m.conclusion
    assert "нарушено обязательное условие" in res.verdict.why
    assert "✕" in res.verdict.final_answer and "### Обязательные условия" in res.verdict.final_answer
    assert View(res.to_dict()).selection_facts["first"] == "Real Manufacturer"
    # смена весов: условие по-прежнему отделено — и при весе цены 10, и при весе фабрики 0
    attrs = sel["attributes"]
    rr = M.rerank(sel, {attrs[0]["id"]: 0, attrs[1]["id"]: 10})
    assert names[rr["winner"]] == "Real Manufacturer" and low not in rr["first_group"]


def test_s17_nobody_meets_the_condition(tmp_path):
    res, _ = _s17(tmp_path, {"Trader One": ("нет", 10), "Trader Two": ("нет", 20)})
    assert res.verdict.acceptable is False and res.verdict.decisive_defects
    assert res.selection["winner"] == "" and "Подходящих нет" in res.verdict.final_answer
    assert "подходящих нет" in View(res.to_dict()).selection_facts["first"]


def test_s17_unconfirmed_value_makes_a_conditional_choice(tmp_path):
    a = S.Attribute(id="A1", name="Собственная фабрика", kind="bool", knockout="Нет своей фабрики", better="yes")
    assert S.gate_status(a, _cell("нет", "unverified"))[0] == "conflict"
    assert S.gate_status(a, _cell("да", "unverified"))[0] == "unknown"
    assert S.gate_status(a, {"status": "none", "value": ""})[0] == "unknown"
    assert S.gate_status(a, {"status": "disputed", "value": "да"})[0] == "conflict"
    p = S.Attribute(id="A2", name="Мощность", kind="number", unit="т/год", knockout="меньше 1000 т/год")
    assert S.gate_status(p, {**_cell("500", "document"), "unit": "т/год"})[0] == "fail"
    assert S.gate_status(p, {**_cell("2000", "document"), "unit": "т/год"})[0] == "pass"
    screen = {"checks": [{"attr": "A1", "verdict": "fail", "quote": "We are a trading company only"}]}
    assert S.gate_status(a, {"status": "none", "value": ""}, screen)[0] == "fail"
    rank = [{"object": "o1"}, {"object": "o2"}]
    assert S.table_winner(rank, {"o1": {"status": "fail"}, "o2": {"status": "unknown"}}) == "o2"
    assert S.table_winner(rank, {"o1": {"status": "fail"}, "o2": {"status": "fail"}}) is None
    assert S.first_group(rank, {"o1": {"status": "fail"}}, 1) == ["o2"]


# ---------------------------------------------------------------------------------------- показ

def test_reports_show_conditions_table_and_kinds():
    def reply(stage, member, meta, prompt):
        if stage == "framing":
            return {"refined_question": "q", "criteria": ["Цена"], "requirements": [
                {"text": "Цена не выше 100", "kind": "condition"}, {"text": "Ответ таблицей", "kind": "format"}]}
        if stage == "vote":
            return {"ranking": sorted(meta["labels"]), "conditions": {
                "A": {"R1": "no: «Цена 130»"}, "B": {"R1": "yes"}}}
    r, _ = go(reply, options=["Север. Цена 130", "Юг. Цена 90"], q="Купить при цене до 100")
    v = View(r.to_dict())
    assert v.requirement_items == ["Цена не выше 100 — условие к варианту", "Ответ таблицей — оформление ответа"]
    assert v.condition_rows == [{"id": "R1", "text": "Цена не выше 100", "cells": {"A": "нет: «Цена 130»", "B": "да"}}]
    md = render_md(v)
    assert "| R1. Цена не выше 100 | нет: «Цена 130» | да |" in md
    assert "Условия по вариантам" in render_html(v) and len(render_docx(v)) > 1000


def test_demo_run_carries_conditions():
    r, _ = go(lambda *a: None, mode="debate", q="Как запустить кофейню")
    assert r.requirement_kinds == ["format", "format", "condition"]
    assert r.conditions["items"] == [{"id": "R3", "text": "Бюджет запуска — не больше 600 000 ₽"}]
    assert r.verdict.winner in r.proposals and r.conditions["options"][r.verdict.winner]["status"] == "pass"


@pytest.mark.parametrize("mode", ["quick", "debate"])
def test_conditions_event_reaches_the_site(mode):
    r, p = go(lambda *a: None, mode=mode, q="Как запустить кофейню")
    ev = [d for e, d in p.events if e == "conditions"]
    assert ev and set(ev[0]["options"]) == set(r.proposals)
    fr = [d for e, d in p.events if e == "framing"][-1]
    assert fr["requirement_kinds"] == ["format", "format", "condition"]
