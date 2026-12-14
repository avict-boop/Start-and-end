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


def test_core07_new_numbers_of_the_chair_are_marked(tmp_path):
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
    assert "Новые числа в итоге: 900" in _bot_summary(tmp_path, r)
    # без новых чисел — без предупреждения; старые заседания без поля — тоже
    assert new_numbers("Цена 1 200,00 ₽ и 12,5 %; шаг 3; 2026 год", ["цена 1200 и 12.5"]) == []
    old = r.to_dict()
    old["verdict"].pop("new_numbers")
    assert not any(t == "В итоге есть новые числа" for _, t, _ in View(old).callouts)


def _bot_summary(tmp_path, res) -> str:
    """Краткий итог бота для заседания (как после «Начать»): тот же View, что на сайте и в отчётах."""
    import httpx
    import yaml

    from council.report import save
    from council.telegram.api import TelegramAPI
    from council.telegram.bot import CouncilBot
    from tests.test_telegram import CHAT, OWNER, FakeTelegram

    runs = tmp_path / "runs"
    stem = save(res, runs)["json"].stem
    cfg = tmp_path / "config.yaml"
    cfg.write_text(yaml.safe_dump({"chair": "a", "runs_dir": str(runs),
                                   "members": [{"name": n, "model": f"m/{n}"} for n in "ab"]}), encoding="utf-8")
    fake = FakeTelegram()
    bot = CouncilBot(TelegramAPI("T", transport=httpx.MockTransport(fake.handler), max_retries=1), cfg,
                     allowed_users={OWNER}, edit_interval=0.01, mock_delay=0)
    asyncio.run(bot.send_summary(CHAT, stem))
    return fake.texts()[-1]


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


# ------------------------------------------------------------------ Р3: выключатель правил, меняющих итог

from unittest.mock import patch  # noqa: E402

from council.modes import selection as M  # noqa: E402
from council.settings import TOP_KEYS  # noqa: E402
from tests.test_stage_g1 import OPTS3, SelScript, _cell, _r03, _r06, _sel_config, ideas_ok  # noqa: E402

OFF = {"condition_rules": False}


def _follows(meta):
    return {"winner": meta["leader"], "final_answer": "Берём лидера.", "why": "лидер голосования",
            "ideas": ideas_ok(meta)}


def test_r3_switch_is_on_by_default_and_saved_from_settings():
    from pathlib import Path
    assert make_cfg().condition_rules is True and "condition_rules" in TOP_KEYS
    assert "condition_rules: true" in (Path(__file__).resolve().parents[1] / "config.yaml").read_text(encoding="utf-8")
    js = (Path(__file__).resolve().parents[1] / "council/web/static/settings.js").read_text(encoding="utf-8")
    assert 'id="sCondRules"' in js and 'sCondRules: ["condition_rules"]' in js


def test_r3_rules_on_is_unchanged():
    r, p = go(_r03(_follows), options=OPTS3, q="Купить при цене до 100")
    assert r.verdict.winner == "B" and "enforced" not in r.conditions
    assert p.seen("verdict", "switched OFF") == 0
    assert not any(c["kind"] == "rules" for c in summarize(r.to_dict())["changes"])


def test_r3_rules_off_vote_leader_wins_and_violation_is_only_shown():
    r, p = go(_r03(_follows), options=OPTS3, q="Купить при цене до 100", cfg=OFF)
    assert r.verdict.winner == "A" and not r.verdict.deviation  # лидер голосования, хотя у него R1 — «нет»
    assert r.conditions["enforced"] is False and r.conditions["options"]["A"]["status"] == "fail"
    assert p.seen("verdict", "switched OFF") == 1 and p.seen("verdict", "CANNOT be the winner") == 0
    assert any(e == "warning" and "выключены" in d["text"] for e, d in p.events)
    assert any(e == "conditions" and d.get("enforced") is False for e, d in p.events)
    d = summarize(r.to_dict())
    assert d["changes"][0]["kind"] == "rules" and "выключены в настройках" in d["changes"][0]["text"]
    row = next(x for x in d["rows"] if x["label"] == "A")
    assert row["status"] == "info" and row["winner"] and any("Цена не выше 100" in x for x in row["issues"])
    assert d["leader"] == ["A"]
    assert d["reasons"][0].startswith("У решения A нарушено обязательное условие") and "Цена 130" in d["reasons"][0]
    v = View({**r.to_dict(), "decision": d})
    assert v.rules_off and not v.excluded_leader_line and "выключены в настройках" in render_md(v)


def test_r3_rules_off_bot_names_the_violation(tmp_path):
    r, _ = go(_r03(_follows), options=OPTS3, q="Купить при цене до 100", cfg=OFF)
    t = _bot_summary(tmp_path, r)
    assert "нарушено обязательное условие" in t and "Цена 130" in t and "выключены в настройках" in t


def test_r3_rules_off_no_kept_originals_and_no_forced_none_fit():
    r, _ = go(_r06(), mode="debate", q="Срок доставки строго не более 10 дней", criteria=["Срок"], cfg=OFF)
    assert len(r.proposals) == 4 and not r.kept_originals

    def framing_and_votes(stage, member, meta, prompt):
        if stage == "framing":
            return {"refined_question": "q", "criteria": ["Цена"], "requirements": ["Цена не выше 100"]}
        if stage == "vote":
            return {"ranking": sorted(meta["labels"]),
                    "conditions": {"A": {"R1": "no: «Цена 130»"}, "B": {"R1": "no: «Цена 140»"}}}
        if stage == "verdict":
            return _follows(meta) | {"acceptable": True}

    r, p = go(framing_and_votes, options=["Север. Цена 130", "Юг. Цена 140"], q="Купить при цене до 100", cfg=OFF)
    assert r.verdict.acceptable is not False and p.seen("verdict", "Every option has an established violation") == 0
    assert summarize(r.to_dict())["status"] != "none_fit"


def test_r3_rules_off_table_selection_ranks_by_score(tmp_path):
    values = {"LowPrice Trading": ("нет", 10), "Real Manufacturer": ("да", 20)}
    m = SelScript({"objects": list(values), "attributes": [
        {"name": "Собственная фабрика", "kind": "bool", "weight": 4, "screen": True,
         "knockout": "Нет своей фабрики", "better": "yes"},
        {"name": "Цена", "kind": "number", "weight": 6, "screen": False, "better": "low"}]})

    async def fill(c, frame, attrs, e, fillers):
        own, price = values[e["name"]]
        return {"cells": {attrs[0].id: _cell(own), attrs[1].id: _cell(price)}, "urls": []}

    cfg = _sel_config(tmp_path, method="table", start="check").model_copy(update=OFF)
    with patch.object(M, "fill_object", fill):
        res = asyncio.run(Council(cfg, m).run("Только с собственной фабрикой, желательно дешевле.", mode="selection"))
    sel = res.selection
    assert sel["condition_rules"] is False and sel["eligibility"] == {}
    assert res.verdict.winner == "LowPrice Trading" and "— NOT ALLOWED TO WIN (" not in m.conclusion
    attrs = sel["attributes"]
    names = {o["id"]: o["name"] for o in sel["objects"]}
    assert names[M.rerank(sel, {attrs[0]["id"]: 0, attrs[1]["id"]: 10})["winner"]] == "LowPrice Trading"
    d = summarize(res.to_dict())
    assert d["changes"][0]["kind"] == "rules" and "по баллам таблицы" in d["changes"][0]["text"]
