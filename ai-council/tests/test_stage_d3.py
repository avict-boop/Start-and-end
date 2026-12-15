"""Этап Д3 (аудит 13.12): идеи из других вариантов не теряются (№07/08), идеи «Креатива» — отдельные единицы (№13)."""
from __future__ import annotations

import asyncio
import io
import json

import pytest

from council.client import Completion
from council.config import CouncilConfig
from council.mock import MockClient
from council.reports import samples
from council.schemas import CritiqueSet, IdeaDecision, Proposal, Revision, SupplementNeeded
from council.session import Council, collect_ideas, idea_word, listed_ideas, normalize_ideas


def make_cfg(**over):
    data = {"chair": "a", "members": [{"name": n, "model": f"m/{n}"} for n in "abcd"], "json_retries": 1,
            "chair_proposes": True}
    data.update(over)
    return CouncilConfig.model_validate(data)


def run(coro):
    return asyncio.run(coro)


def cs(*reviews):
    return CritiqueSet(reviews=[{"label": l, "scores": {"x": 5}, "keep": k} for l, k in reviews])


# ------------------------------------------------------------------ №07/08: идеи из других вариантов


def test_every_variant_gets_a_place_in_the_list_for_the_chair():
    # 8 вариантов: раньше первые критики заполняли весь перечень идеями одного-двух вариантов, остальные не доходили
    labels = "BCDEFGH"
    crit = {f"critic{n}": cs(*[(l, [f"{l}-идея {k}" for k in range(1, 4)]) for l in labels]) for n in range(3)}
    crit["critic0"].reviews.append(crit["critic0"].reviews[0].model_copy(update={"label": "A", "keep": ["лидер"]}))
    ideas = collect_ideas(crit, exclude={"A"})
    listed = listed_ideas(ideas)
    assert len(listed) == 15 and {i["label"] for i in listed} == set(labels)  # у каждого варианта есть место
    assert all(i["label"] != "A" for i in ideas)  # идеи самого решения не предлагаются
    over = [i for i in ideas if not i["listed"]]
    assert len(over) == 21 - 15 and all(i["id"] for i in over)  # сверх предела — сохранены, с отметкой


def test_overflow_ideas_get_a_reason_in_the_result():
    from council.modes.common import apply_idea_decisions
    from council.schemas import Verdict
    crit = {"k": cs(*[(l, [f"{l}1", f"{l}2", f"{l}3"]) for l in "BCDEFG"])}
    ideas = collect_ideas(crit)
    ids = [i["id"] for i in listed_ideas(ideas)]
    v = Verdict(winner="B", final_answer="ok", why="", ideas=[
        {"id": i, "decision": "deferred" if n % 2 else "included", "reason": "в разделе «План»"} for n, i in enumerate(ids)])
    apply_idea_decisions(v, ideas)
    assert {i["decision"] for i in ideas if i["listed"]} == {"included", "deferred"}
    rest = [i for i in ideas if not i["listed"]]
    assert rest and all(i["decision"] == "not_addressed" and "сверх предела" in i["reason"] for i in rest)


def test_idea_statuses_are_strict_words_and_deferred_is_kept():
    assert idea_word("Отложена") == "deferred" and idea_word("deferred") == "deferred"
    assert idea_word("не включена") == "rejected" and idea_word("частично") == "included"
    assert idea_word("maybe") == "" and idea_word("") == ""  # непонятное слово — не «включена» по умолчанию
    ids = ["I1", "I2", "I3"]
    with pytest.raises(ValueError, match="included|rejected|deferred"):
        normalize_ideas([IdeaDecision(id=i, decision="maybe", reason="x") for i in ids], ids, strict=True)
    with pytest.raises(ValueError, match="where in the answer"):
        normalize_ideas([IdeaDecision(id=i, decision="included") for i in ids], ids, strict=True)
    got = normalize_ideas([IdeaDecision(id="I1", decision="deferred", reason="нужны цены"),
                           IdeaDecision(id="I2", decision="hmm"), IdeaDecision(id="I3", decision="rejected", reason="дорого")],
                          ids, strict=False)
    assert [d.decision for d in got] == ["deferred", "not_addressed", "rejected"]
    assert IdeaDecision(id="I1").decision == ""  # пустое решение — не «включена»


def test_deferred_ideas_in_reports_and_on_the_site():
    from council.reports.md import render_md
    from council.reports.view import View
    d = samples.full_debate()
    d["ideas"][0]["decision"], d["ideas"][0]["reason"] = "deferred", "нужны данные о ценах"
    v = View(d, "x")
    assert "отложено 1" in v.ideas_line and "⏸ Отложена" in render_md(v)
    js = open("council/web/static/app.js", encoding="utf-8").read()
    assert 'deferred: ["warn", "Отложена"]' in js


# ------------------------------------------------------------------ №13: идеи «Креатива» — единицы

IDEAS = """## Идеи
### Технологичное
- **Нейросвет** — свет и разум **[смело]**
- **Лампа Мысли**: тёплая метафора
### Природное
1. **Лесной луч** — природа
2. Тихий свет — спокойствие
## Клише, которых избегаю
- **Свет+** — банально
## Мой топ-3
1. **Нейросвет**
"""


def test_parse_ideas_takes_directions_bold_marks_and_skips_cliches_and_top():
    from council.creative import parse_ideas
    got = parse_ideas(IDEAS)
    assert [(i["text"], i["direction"], i["bold"]) for i in got] == [
        ("Нейросвет", "Технологичное", True), ("Лампа Мысли", "Технологичное", False),
        ("Лесной луч", "Природное", False), ("Тихий свет", "Природное", False)]
    assert got[0]["why"] == "свет и разум"
    assert [i["text"] for i in parse_ideas("Нейросвет")] == ["Нейросвет"]  # короткий ответ без списка — тоже идея


def test_identical_one_line_proposals_are_one_idea_not_four():
    # аудит: четыре автора вернули одну и ту же строку — она прошла как четыре независимых варианта
    from council.creative import coverage_screen, idea_pool, pool_note
    props = {l: Proposal(title="Нейросвет", summary="Нейросвет") for l in "ABCD"}
    pool = idea_pool(props, {l: f"m{l}" for l in "ABCD"})
    cov = pool["coverage"]
    assert cov["unique"] == 1 and cov["raw"] == 4 and cov["copies"] == [["A", "B", "C", "D"]]
    assert pool["ideas"][0]["labels"] == ["A", "B", "C", "D"] and pool["ideas"][0]["id"] == "K1"
    note = pool_note(pool)
    assert "1 unique ideas" in note and "A = B = C = D" in note and "do not pad" in note
    scr = coverage_screen({"creative": pool})
    assert scr["kind"] == "creative" and scr["status"] == "list" and scr["head"].startswith("Разных идей 1")
    gaps = " ".join(scr["coverage"]["gaps"])
    assert "Разных идей всего 1" in gaps and "A, B, C, D — один и тот же текст" in gaps


def test_few_ideas_get_one_supplement_with_new_directions():
    from council.creative import IdeasAddon, check_variety, parse_ideas
    p = Revision(title="Нейросвет", summary="Нейросвет")
    with pytest.raises(SupplementNeeded) as e:
        check_variety(p)
    assert "«Нейросвет»" in e.value.supplement_prompt  # модель видит свои идеи (в дозаявке её ответа нет)
    merged = e.value.merge(IdeasAddon.model_validate({"ideas": [
        {"idea": "Нейросвет"}, {"name": "Лесной луч", "approach": "Природа", "risky": True}, "Свет-ум"]}))
    texts = [i["text"] for i in parse_ideas(merged.summary)]
    assert texts == ["Нейросвет", "Лесной луч", "Свет-ум"]  # своя идея не потерялась, повтор не добавлен
    assert isinstance(merged, Revision) and "## Дополнительные направления" in merged.summary
    five = Proposal(title="x", summary=IDEAS + "\n### Ещё\n- **Пятая** — ещё\n")
    assert check_variety(five) is five  # пять разных идей — без дозаявки


def test_sources_of_authors_are_kept():
    p = Proposal.model_validate({"title": "x", "summary": "текст", "sources": [
        {"url": "https://a.ru/x", "title": "A"}, "см. https://b.com/y.", "не ссылка"]})
    from council.creative import idea_pool
    assert idea_pool({"A": p})["sources"] == {"A": ["https://a.ru/x", "https://b.com/y"]}


class OneLine(MockClient):
    """Авторы «Креатива» отвечают одной строкой, на дозаявку — новыми идеями."""

    def __init__(self):
        super().__init__(delay=0)
        self.seen = []

    async def complete(self, model, messages, **kw):
        meta = kw.get("meta") or {}
        st, last = meta.get("stage"), messages[-1]["content"]
        self.seen.append((st, last))
        if st in ("proposal", "revision") and meta.get("creative"):
            if "Your answer was accepted" in last:
                out = {"ideas": [{"text": f"{meta['member']}-идея {n}", "direction": f"Направление {n % 3}"}
                                 for n in range(8)]}
            else:
                out = {"title": "Нейросвет", "summary": "Нейросвет", "sources": ["https://example.com/brands"],
                       "position": "kept"}
            return Completion(text=json.dumps(out, ensure_ascii=False), prompt_tokens=10, completion_tokens=10,
                              cost=0.0, model=model)
        return await super().complete(model, messages, **kw)


def test_creative_session_supplements_once_and_gives_the_pool_to_the_chair():
    cfg = make_cfg(mode="creative", members=[{"name": n, "model": f"m/{n}"} for n in "abcd"])
    c = OneLine()
    evs = []
    res = run(Council(cfg, c, seed=1, on_event=lambda e, **d: evs.append((e, d))).run("Придумай название лампы"))
    asks = [st for st, last in c.seen if "Your answer was accepted" in last]
    # одна дозаявка на ответ: у каждого автора при предложении и при доработке
    assert asks.count("proposal") == len(res.initial_proposals) and asks.count("revision") <= len(res.proposals)
    pool = res.creative
    assert pool["coverage"]["unique"] > 8 and pool["sources"]  # идеи дописаны, ссылки сохранены
    verdict = next(last for st, last in c.seen if st == "verdict")
    assert "IDEA POOL" in verdict and "K1" in verdict and "NOT verified" in verdict
    assert any(e == "creative_pool" for e, _ in evs)
    dec = next(d for e, d in evs if e == "decision")
    assert dec["kind"] == "creative" and dec["ideas"] and dec["changes_title"] == "Что может изменить список"
    from council.web.app import events_from_result
    assert any(e["type"] == "creative_pool" for e in events_from_result(res.to_dict(), "s1"))


def test_demo_creative_has_varied_ideas_and_no_supplements():
    cfg = make_cfg(mode="creative", members=[{"name": n, "model": f"m/{n}"} for n in "abc"])
    c = MockClient(delay=0)  # обычный демо-клиент
    res = run(Council(cfg, c, seed=1).run("Придумай название лампы"))
    cov = res.creative["coverage"]
    assert cov["unique"] >= 12 and cov["directions"] >= 4 and cov["bold"] >= 1 and not cov["copies"]


def test_creative_pool_in_reports():
    from docx import Document

    from council.creative import idea_pool
    from council.reports.docx import render_docx
    from council.reports.html import render_html
    from council.reports.md import render_md
    from council.reports.view import View
    cfg = make_cfg(mode="creative", members=[{"name": n, "model": f"m/{n}"} for n in "abc"])
    d = run(Council(cfg, MockClient(delay=0), seed=1).run("Придумай название лампы")).to_dict()
    d["creative"] = idea_pool({"A": Proposal(title="x", summary=IDEAS, sources=["https://a.ru/x"]),
                               "B": Proposal(title="y", summary="- **Нейросвет** — тоже")})
    v = View(d, "x")
    md = render_md(v)
    assert "## Все идеи совета" in md and "Нейросвет (A, B) — смело" in md
    assert "программа их не открывала" in md and "https://a.ru/x (A)" in md
    assert "**Статус итога: список идей.**" in md and "Что может изменить список" in md
    assert 'id="pool"' in render_html(v)
    doc = Document(io.BytesIO(render_docx(v)))
    assert any(p.text == "Все идеи совета" for p in doc.paragraphs)
    old = dict(d, creative={})  # архив до этапа Д3 — без экрана и без раздела
    assert "Все идеи совета" not in render_md(View(old, "x"))


def test_journal_replay_does_not_reask_a_paid_short_answer(tmp_path):
    # продолжение из журнала: оплаченный ответ с малым числом идей принимается как есть, не запрашивается заново
    from council.modes.common import Board
    from council.creative import check_variety

    class C:
        _replaying = True
    b = Board(question="q", refined="q", criteria=[], req=None, context=None, mode="creative", extra_check=check_variety)
    p = Proposal(title="Нейросвет", summary="Нейросвет")
    assert b.checked(p, C()) is p
    with pytest.raises(SupplementNeeded):
        b.checked(p, None)
