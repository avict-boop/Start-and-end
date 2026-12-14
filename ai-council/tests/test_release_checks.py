"""Предвыпускная сверка (Р1): старые случаи аудита, которые ещё воспроизводились, — с положительными ожиданиями.

CORE-01 — 1 бюллетень из 5 не даёт «окончательного итога»; №04 — при нуле прямых сравнений лидеров нет вывода
о согласии; №05 — серьёзное замечание последнего рецензента доходит до председателя; №11 — судьи знают, что
длинный документ есть и условия взяты из него; №12 — переведённые критерии не сопоставляются по порядку (тесты
в test_council / test_audit_stage_a); CORE-07 — числа, которые председатель вписал сам, отмечаются; R03 — контекст
пользователя виден в «Исследовании» на всех этапах.
"""
from __future__ import annotations

import asyncio
import json

from council.attachments import Attachment
from council.client import Completion, ProviderError
from council.decision import summarize
from council.mock import MockClient
from council.modes.common import new_numbers
from council.reports.md import render_md
from council.reports.view import View
from council.schemas import CritiqueSet
from council.session import Council, _critique_notes
from council.voting import agreement, agreement_prompt, agreement_text
from council.web.app import events_from_result
from tests.test_council import make_cfg
from tests.test_stage_g1 import go


def _five_one_ballot(stage, member, meta, prompt):
    if stage == "vote" and member != "b":
        raise ProviderError("провайдер недоступен")


def test_core01_one_ballot_of_five_is_preliminary():
    r, _ = go(_five_one_ballot, cfg={"chair_proposes": False}, mode="debate")
    assert len(r.ballots) == 1
    d = summarize(r.to_dict())
    assert d["status"] == "preliminary" and d["evidence"]["expected"] == 5
    assert any("Проголосовали 1 из 5 судей" in x for x in d["reasons"])
    assert any(c["kind"] == "action" for c in d["changes"])
    v = View({**r.to_dict(), "decision": d})
    assert "голосовали 1 из 5 судей" in v.decision_status[2].lower()


def test_core01_full_vote_stays_final_and_old_sessions_without_stats_too():
    r, _ = go(lambda *a: None, mode="debate")
    d = r.to_dict()
    assert summarize(d)["evidence"]["expected"] == len(r.ballots)
    assert not any("голосование неполное" in x for x in summarize(d)["reasons"])
    old = {k: v for k, v in d.items() if k != "stats"}  # старое заседание: сбоев не знаем — ожидаем проголосовавших
    assert summarize(old)["evidence"]["expected"] == len(r.ballots)


def _two_of_four(stage, member, meta, prompt):
    if stage == "vote":
        if member in "ad":
            raise ProviderError("провайдер недоступен")
        return {"ranking": sorted(meta["labels"])}


def test_04_no_agreement_claim_when_leaders_never_compared():
    r, p = go(_two_of_four, n=4, cfg={"chair_proposes": True}, mode="debate")
    a = r.agreement
    assert a["tau"] == 1 and a["leaders_compared"] == 0 and sorted(a["leaders"]) == ["A", "B"]
    # председатель не получает «high»: ему сказано, что согласие по лидерам не установлено
    verdict_prompt = next(x for s, _, _, x in p.inputs if s == "verdict")
    assert "NOT ESTABLISHED" in verdict_prompt and "Council agreement on the ranking: high" not in verdict_prompt
    v = View(r.to_dict())
    assert v.agreement is None and v.agreement_raw["leaders_compared"] == 0
    assert v.agreement_line.startswith("не установлено") and "напрямую не сравнил ни один судья" in v.agreement_line
    md = render_md(v)
    assert "Согласие совета: не установлено" in md and "Модели согласны" not in md
    # архив на сайте: событие подсчёта несёт отметку; старое заседание без неё — считается заново
    old = {**r.to_dict(), "agreement": {k: x for k, x in a.items() if k not in ("leaders", "leaders_compared")}}
    tally = next(e for e in events_from_result(old, "s1") if e["type"] == "tally")
    assert tally["agreement"]["leaders_compared"] == 0
    assert View(old).agreement is None


def test_04_agreement_text_and_prompt():
    ballots = {"x": ["A", "C"], "y": ["B", "C"], "z": ["A", "C"]}
    a = agreement(ballots, ["A", "B"])
    assert a["leaders_compared"] == 0 and "не установлено" in agreement_text(a)
    assert agreement_prompt(a).startswith("NOT ESTABLISHED")
    b = agreement({"x": ["A", "B", "C"], "y": ["A", "B", "C"]}, ["A", "B"])
    assert b["leaders_compared"] == 2 and agreement_text(b).startswith("высокое")
    assert agreement_prompt(b).startswith("high")
    assert "leaders_compared" not in agreement(ballots)  # без лидеров — как раньше


def test_05_every_reviewer_reaches_the_chair_violations_first():
    marker = "QX94. Площадка закрыта, отгрузка невозможна"

    def reply(stage, member, meta, prompt):
        if stage == "critique":
            return {"reviews": [{"label": lab, "scores": {"Срок": 7, "Цена": 6}, "strengths": ["s1", "s2"],
                                 "weaknesses": ["общее замечание", marker if member == "e" and lab == "A" else "w2"]}
                                for lab in meta["labels"]]}

    r, p = go(reply, options=["Вариант 1", "Вариант 2", "Вариант 3"], criteria=["Срок", "Цена"])
    assert marker in str(r.critiques["e"])
    assert p.seen("verdict", marker) == 1
    assert p.seen("verdict", "must get an\\n  answer") == 1  # у серьёзного возражения — ответ в итоге

    cs = {m: CritiqueSet(reviews=[{"label": "A", "scores": {"x": 5}, "strengths": ["плюс"],
                                   "weaknesses": ["то же", "VIOLATES R1: бюджет" if m == "e" else "своё " + m]}])
          for m in "abcde"}
    notes = _critique_notes(cs)
    lines = notes.splitlines()
    assert lines[1].strip() == "- VIOLATES R1: бюджет"  # нарушение условия — первым
    assert "- то же (5 reviewers)" in notes and all(f"своё {m}" in notes for m in "abcd")
    assert notes.count("то же") == 1 and "+ плюс (5 reviewers)" in notes


def test_11_long_document_is_pointed_to_short_one_is_shown():
    for size, full in ((20_000, True), (20_001, False)):
        doc = Attachment(name="requirements.txt", kind="document", file="requirements.txt",
                         text="DOC_RULE_922".ljust(size, "x"), size=size, mime="text/plain")
        r, p = go(lambda *a: None, mode="quick", criteria=["Цена"], attachments=[doc])
        votes = [x for s, _, _, x in p.inputs if s == "vote"]
        assert votes and all(("DOC_RULE_922" in x) is full for x in votes)
        assert all(("requirements.txt (20001 chars)" in x and "too long to repeat" in x) is not full for x in votes)
        assert p.seen("verdict", "DOC_RULE_922") == 1  # председатель видит документ всегда


def test_core07_new_numbers_of_the_chair_are_marked():
    def reply(stage, member, meta, prompt):
        if stage == "verdict":
            return {"winner": meta.get("leader") or "A", "why": "лидер голосования",
                    "final_answer": "Поставщик Omega: продажи 900 billion.\nСрок 2027 года, цена 1 200 ₽ "
                                    "(добавлено председателем: 4 500)."}

    r, p = go(reply, mode="quick", q="Выбрать поставщика, бюджет до 1200 руб")
    assert r.verdict.new_numbers == ["900"]
    assert any(e == "warning" and "900" in d["text"] for e, d in p.events)
    v = View(r.to_dict())
    assert any(t == "В итоге есть новые числа" and "900" in x for _, t, x in v.callouts)
    assert "В итоге есть новые числа" in render_md(v)
    # без новых чисел — без предупреждения; старые заседания без поля — тоже
    assert new_numbers("Цена 1 200,00 ₽ и 12,5 %; шаг 3; 2026 год", ["цена 1200 и 12.5"]) == []
    old = r.to_dict()
    old["verdict"].pop("new_numbers")
    assert not any(t == "В итоге есть новые числа" for _, t, _ in View(old).callouts)


class _Ctx(MockClient):
    def __init__(self):
        super().__init__(delay=0)
        self.seen: dict[str, bool] = {}

    async def complete(self, model, messages, **kw):
        stage = (kw.get("meta") or {}).get("stage")
        self.seen[stage] = self.seen.get(stage, False) or "CTX_MARK_318" in json.dumps(messages, ensure_ascii=False)
        return await super().complete(model, messages, **kw)


def test_r03_research_context_reaches_every_stage():
    client = _Ctx()
    asyncio.run(Council(make_cfg(mode="research"), client, seed=3).run(
        "Стоит ли открывать кофейню у вуза?", context="CTX_MARK_318: только Москва"))
    for stage in ("framing", "proposal", "critique", "revision", "vote", "verdict"):
        assert client.seen.get(stage), stage
