"""Этап В повторного аудита 13.12: итог без председателя, отступление, короткие ответы, исследование (R01, R12, R15),
отбор (S05–S10, S21), деньги (T1, T4). Ответы моделей подставные, сети нет."""

import asyncio
import json
import re
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from council import research as R
from council import selection as S
from council.client import Completion, OpenRouterClient, ProviderError
from council.config import CouncilConfig
from council.costs import stage_costs, unknown_note
from council.mock import MockClient
from council.modes import selection as M
from council.modes.common import deviation_ok
from council.reports.view import View
from council.schemas import Proposal
from council.session import BudgetExceeded, Council, check_substance, has_answer


# ---------------------------------------------------------------- совет: итог без председателя, отступление, «391»

class Probe(MockClient):
    def __init__(self, reply):
        super().__init__(delay=0)
        self.reply = reply

    async def complete(self, model, messages, **kw):
        meta = kw["meta"]
        out = self.reply(meta["stage"], meta["member"], meta)
        if out is None:
            return await super().complete(model, messages, **kw)
        return Completion(model=model, text=json.dumps(out, ensure_ascii=False), citations=[])


def council_run(reply, n=5, q="Выбрать лучший вариант", **kw):
    cfg = CouncilConfig.model_validate({"chair": "a", "members": [{"name": m, "model": f"m/{m}"} for m in "abcdefgh"[:n]]})
    return asyncio.run(Council(cfg, Probe(reply), seed=42).run(q, **kw))


def test_tie_without_chair_same_answer_whatever_the_order():
    """№01: два судьи за «Север», два за «Юг», председатель не ответил. Итог — ничья, одинаковый при любом порядке
    ввода, без выдуманного «председатель выбрал»."""
    answers = []
    for options in (["Север", "Юг"], ["Юг", "Север"]):
        def reply(stage, member, meta, options=options):
            if stage == "vote":
                return {"ranking": sorted(sorted(meta["labels"]), key=lambda x: options[ord(x) - 65], reverse=member in "cd")}
            if stage == "verdict":
                raise ProviderError("председатель недоступен")
        r = council_run(reply, n=4, options=options)
        v = View(r.to_dict())
        assert r.co_leaders == ["A", "B"] and r.verdict.unfinished
        assert "председатель выбрал" not in v.tie_line
        assert v.decision_callouts[0][1] == "Итог не завершён"
        answers.append(r.verdict.final_answer)
    assert answers[0] == answers[1] and "выбор между ними не сделан" in answers[0]


def test_chair_failure_does_not_claim_the_option_fits():
    """№02: «цена не выше 100», цены 130 и 140, председатель не ответил — итог не завершён, пригодность не проверена."""
    def reply(stage, member, meta):
        if stage == "framing":
            return {"refined_question": "Купить только при цене до 100", "criteria": ["Цена", "Срок"],
                    "requirements": ["Цена не выше 100"]}
        if stage == "vote":
            return {"ranking": ["A", "B"]}
        if stage == "verdict":
            raise ProviderError("председатель недоступен")
    r = council_run(reply, options=["Север. Цена 130", "Юг. Цена 140"], q="Купить только при цене до 100")
    assert "пригодность не проверена" in r.verdict.unfinished
    text = " ".join(x for _, _, x in View(r.to_dict()).decision_callouts)
    assert "никто не проверил" in text and "повторите заседание" in text


def test_bare_deviation_word_is_not_a_reason():
    """№10: все за A, председатель выбрал C со словом «risk» — не принимается; после попыток — лидер голосования."""
    assert not deviation_ok("risk")
    assert not deviation_ok("risk: плохо")
    assert deviation_ok("risk: площадка C единственная с сертификатом GMP, у A и B он истёк в 2025 году [E2]")

    def reply(stage, member, meta):
        if stage == "vote":
            return {"ranking": ["A", "B", "C"]}
        if stage == "verdict":
            return {"winner": "C", "final_answer": "Рекомендуется третий вариант.", "deviation": "risk",
                    "ideas": [{"id": i, "decision": "included"} for i in meta["ideas"]]}
    r = council_run(reply, options=["Север", "Запад", "Юг"])
    assert r.verdict.winner == "A" and r.verdict.unfinished


def test_short_numeric_answer_is_an_answer():
    """Q1: «391» — точный ответ, не заглушка."""
    assert has_answer("391") and has_answer("2,5 млн") and has_answer("Ответ: да")
    assert not has_answer("...") and not has_answer("") and not has_answer("**url:** **date:**", 10)
    check_substance(Proposal(title="Ответ", summary="391"))

    def reply(stage, member, meta):
        if stage == "verdict":
            return {"winner": meta["leader"], "final_answer": "391", "why": "Посчитано.",
                    "ideas": [{"id": i, "decision": "included"} for i in meta["ideas"]]}
    r = council_run(reply, mode="quick", q="Сколько будет 17 × 23?")
    assert r.verdict.final_answer == "391" and not r.verdict.unfinished


# ---------------------------------------------------------------- исследование

URL = "https://acme.example/factory"


def test_r01_link_check_without_quote_check_does_not_crash():
    ledger = {"claims": [{"id": "A-C1", "text": "Acme выпускает капсулы", "status": "confirmed",
                          "evidence": ["E1"], "support": ["E1"]}],
              "evidence": [{"id": "E1", "url": URL, "claims": ["A-C1"]}]}
    out = R.apply_links(ledger, {URL: {"status": "ok", "code": 200}}, quote_check=False)
    assert out["claims"][0]["status"] == "confirmed"


def test_r12_answer_about_a_claim_from_another_batch_is_ignored():
    from council.config import load_config
    from council.modes.research import search
    from pathlib import Path

    class Misdirected(MockClient):
        async def complete(self, model, messages, **kw):
            comp = await super().complete(model, messages, **kw)
            ids = kw["meta"]["claims"]
            got = [] if "A-C6" in ids else [{"claim_id": "A-C6", "status": "confirmed",
                                             "sources": [{"url": URL, "quote": "x", "relation": "supports"}]}]
            comp.text = json.dumps({"checked_claims": got})
            return comp

    async def pages(urls, **kw):
        return {u: {"status": "ok", "code": 200} for u in urls}

    cfg = load_config(Path(R.__file__).resolve().parents[1] / "config.yaml")
    events = []
    sess = Council(cfg, Misdirected(delay=0), link_checker=pages, seed=1, on_event=lambda e, **d: events.append((e, d)))
    selected = [R.summary_claim(f"A-C{i}", f"Проверка {i}", "A") for i in range(1, 7)]
    resp = asyncio.run(search(sess, R, "Сравните", "", "", selected, cfg.research, "arbitration", missions=1))
    led = R.build_ledger(selected, resp, "offline")
    assert next(c for c in led["claims"] if c["id"] == "A-C6")["status"] != "confirmed"
    assert any(e == "warning" and "не отправляли" in d.get("text", "") for e, d in events)


def test_r15_made_up_source_marked_even_with_empty_ledger():
    v = R.ResearchVerdict(winner="A", why="", final_answer="Доход Acme — 999 999 ₽ [E999].", known=[])
    out = R.check_verdict(v, ledger={"evidence": [], "claims": []}, n_subq=0, mark=True, strict=True)
    assert "[E999 ⚠ нет в реестре]" in out.final_answer


# ---------------------------------------------------------------- отбор

def scfg(tmp_path, **opts):
    return CouncilConfig.model_validate({
        "mode": "selection", "members": [{"name": n, "model": "m/" + n} for n in "abcd"], "chair": "a",
        "runs_dir": str(tmp_path), "max_cost_usd": 2,
        "selection": {"review": [], "reuse_sessions": False, "lists": 0, "discover_by": "search", **opts}})


class Dossiers(MockClient):
    """Рамка «нужна своя фабрика», досье — как задано, вывод председателя запоминается."""

    def __init__(self, objects=None, found=None, dossier=None):
        super().__init__(delay=0)
        self.frame = {"refined_question": "Проверить производителей", "object_kind": "производитель",
                      "inclusion": ["собственная фабрика"], "exclusion": ["только перепродажа"],
                      "attributes": [{"name": "Собственная фабрика", "kind": "bool", "screen": True,
                                      "knockout": "Нет своей фабрики", "better": "yes"}]}
        if objects:
            self.frame["objects"] = objects
        if found:
            self.frame["angles"] = list(found)
        self.found = found or {}
        self.dossier = dossier
        self.conclusion = ""

    async def complete(self, model, messages, **kw):
        meta = kw.get("meta") or {}
        stage = meta.get("stage")
        if stage == "frame":
            out = self.frame
        elif stage == "discover":
            out = {"items": [{"name": n} for n in self.found.get(meta["angle"], [])]}
        elif stage == "dossier":
            rows = re.findall(r"(?m)^(\d+)\. (.+?)(?: \(also| — |$)",
                              messages[-1]["content"].split("Companies:")[-1].split("\n\nFor each")[0])
            out = {"items": [{"n": int(i), **self.dossier(nm)} for i, nm in rows]}
        elif stage == "conclusion":
            self.conclusion = messages[-1]["content"]
            out = {"summary": "Сравнение кандидатов."}
        elif stage == "angles":
            out = {"angles": []}
        else:
            return await super().complete(model, messages, **kw)
        return Completion(text=json.dumps(out, ensure_ascii=False), model=model)


def select(tmp_path, client, q, pages=None, **opts):
    async def checker(urls, **_):
        return {u: {"status": "ok", "text": (pages or {}).get(u, "")} for u in urls}
    return asyncio.run(Council(scfg(tmp_path, **opts), client, link_checker=checker).run(q, mode="selection")).selection


def test_s05_early_merge_needs_a_shared_name_across_domain_zones():
    raw = [S.Candidate(name="Northern Capsules", website="https://nutraplant.com"),
           S.Candidate(name="Southern Trading", website="https://nutraplant.net")]
    assert len(S.merge_candidates([("r1", raw[0]), ("r2", raw[1])])) == 2
    same = [S.Candidate(name="BioGrowing Co", website="https://biogrowing.cn"),
            S.Candidate(name="BioGrowing", website="https://biogrowing.com")]
    assert len(S.merge_candidates([("r1", same[0]), ("r2", same[1])])) == 1


def test_s06_shared_industry_word_is_not_the_same_company(tmp_path):
    assert not M._mentions("Beta Pharmaceuticals owns the factory", {"name": "Alpha Pharmaceuticals"})
    assert M._mentions("Alpha Pharmaceuticals Co., Ltd.", {"name": "Alpha Pharmaceuticals"})
    assert M._mentions("weihai baihe biotech", {"name": "Weihai Baihe Biotechnology Co., Ltd."})
    url = "https://beta.example/about"
    m = Dossiers(objects=["Alpha Pharmaceuticals"], dossier=lambda nm: {
        "name": "Beta Pharmaceuticals", "sources": [url], "fit": "yes", "facts": "Beta owns the factory"})
    s = select(tmp_path, m, "Проверить Alpha Pharmaceuticals", pages={url: "Beta Pharmaceuticals owns the factory."},
               start="check")
    o = s["objects"][0]
    assert o["id"] not in s["groups"]["fit"] and (o.get("dossier") or {}).get("name") != "Beta Pharmaceuticals"


def test_s07_own_page_denies_production_is_not_fit(tmp_path):
    from council.links import plain
    deny = [t for t in ("We do not manufacture products", "Мы не являемся производителем", "We have no factory.",
                        "Компания не производит отходов", "no factory minimum order", "Own factory since 1998")
            if M.DENIES_PRODUCTION.search(plain(t))]
    assert deny == ["We do not manufacture products", "Мы не являемся производителем", "We have no factory."]
    url = "https://zenith.example/about"
    page = "Zenith Contract is only a reseller. We do not manufacture products and have no factory."
    m = Dossiers(objects=["Zenith Contract"], dossier=lambda nm: {"name": nm, "sources": [url], "fit": "yes",
                                                                  "facts": "Own production"})
    s = select(tmp_path, m, "Требуется собственная фабрика, исключить перепродавцов.", pages={url: page}, start="check")
    o = s["objects"][0]
    assert s["groups"]["maybe"] == [o["id"]] and "пишет обратное" in M.dossier_doubt(o)


def test_s08_no_from_memory_is_a_question_not_a_rejection(tmp_path):
    m = Dossiers(found={"catalogue": ["Zenith Contract"]},
                 dossier=lambda nm: {"name": nm, "sources": [], "memory": True, "fit": "no", "reason": "Only a reseller"})
    s = select(tmp_path, m, "Найти производителей, исключить перепродавцов", start="find", rounds=1)
    o = s["objects"][0]
    assert s["groups"]["maybe"] == [o["id"]] and "по памяти" in M.dossier_doubt(o)


def test_s09_chair_sees_every_fit_company(tmp_path):
    names = [f"Atlas Plant {i:03}" for i in range(60)] + ["Zenith Specialty"]
    pages = {f"https://atlas{i:03}.example/": nm + " Own factory" for i, nm in enumerate(names)}
    m = Dossiers(objects=names, dossier=lambda nm: {
        "name": nm, "sources": [f"https://atlas{names.index(nm):03}.example/"], "fit": "yes",
        "facts": "10000 kg/month" if nm == "Zenith Specialty" else "10 kg/month"})
    s = select(tmp_path, m, "Перечислить производителей и найти лидера по мощности", pages=pages, start="check")
    assert len(s["groups"]["fit"]) == 61
    assert "Zenith Specialty" in m.conclusion and "10000 kg/month" in m.conclusion


def test_s21_conflict_reaches_card_and_finalists_file():
    a = {"id": "O1", "name": "Atlas", "link": "ok", "dossier": {"fit": "yes", "facts": "Own factory", "reason": "yes_factory"}}
    b = {"id": "O2", "name": "Atlas LLC", "dossier": {"fit": "no", "facts": "Retail only", "reason": "retail_only"}}
    objs = S.merge_entities([a, b], [["O1", "O2"]])
    assert objs[0]["dossier_conflict"] and M.dossier_group(objs[0]) == "maybe"
    text = S.finalists_text({"method": "dossier", "objects": objs, "groups": {"maybe": ["O1"]}})
    assert "retail_only" in text and "противоречат" in text and "yes_factory" in text


def _handoff_app(tmp_path):
    from council.web import app as W
    conf = scfg(tmp_path)
    path = tmp_path / "config.yaml"
    path.write_text(conf.model_dump_json(), encoding="utf8")
    app = W.create_app(path, mock_delay=0, password="")
    endpoint = next(r.endpoint for r in app.routes if getattr(r, "name", "") == "selection_debate")
    return W, endpoint


def test_s10_finalists_keep_task_settings_and_every_company(tmp_path):
    W, endpoint = _handoff_app(tmp_path)
    objs = [{"id": f"O{i}", "name": f"TestCompany{i:03}", "dossier": {"fit": "yes", "facts": f"FACT{i:03} " + "x" * 400}}
            for i in range(1, 122)]
    ids = [o["id"] for o in objs]
    stored = {"question": "Выбрать двух финалистов из моего списка.",
              "selection": {"method": "dossier", "objects": objs, "groups": {"fit": ids}}}
    old = {"mock": True, "context": "Партия 500 штук", "criteria": ["Цена", "Срок"], "web_search": ["a"],
           "fact_check": True, "budget": 0.25}

    class Stop(Exception):
        pass
    got = {}

    def intercept(*a, **kw):
        got.update(kw)
        raise Stop()
    with (patch.object(W.Archive, "load", return_value=stored),
          patch.object(W.Archive, "request_of", return_value=old),
          patch.object(W.Archive, "view", return_value=SimpleNamespace(title_text="Демо")),
          patch.object(W.Checkpoint, "create", side_effect=intercept)):
        preview = asyncio.run(endpoint("demo", W.FinalistsRequest(ids=ids, preview=True)))
        assert not got  # предпросмотр ничего не запускает
        assert preview["count"] == 121 and preview["budget"] == 0.25 and preview["context"] and preview["fact_check"]
        with pytest.raises(Stop):
            asyncio.run(endpoint("demo", W.FinalistsRequest(ids=ids)))
        with pytest.raises(W.HTTPException):  # выбранные не найдены — ошибка, а не «все подходящие»
            asyncio.run(endpoint("demo", W.FinalistsRequest(ids=["X1"])))
    req = got["request"]
    docs = "\n".join(a.text for a in got["attachments"] if a.name.startswith("finalisty"))
    assert req["finalists"] == 121 and docs.count("TestCompany") == 121 and "FACT121" in docs
    assert req["budget"] == 0.25 and req["criteria"] == ["Цена", "Срок"] and req["context"] and req["fact_check"]
    assert "3–5" in req["question"] and "столько, сколько просит задача" in req["question"]
    assert not any(a.truncated for a in got["attachments"])


# ---------------------------------------------------------------- деньги

def _client(handler):
    return OpenRouterClient("test", transport=httpx.MockTransport(handler), max_retries=1, retry_base_delay=0)


def test_t1_paid_retry_does_not_break_the_limit():
    """Потрачено $0,90 из $1, попытка стоит $0,06 и вернулась пустой — повтор не отправляется, пауза."""
    sent = []

    def handler(req):
        sent.append(1)
        good = len(sent) > 1
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"title": "t", "summary": "ответ по существу"}'
                                                                  if good else ""},
                                                      "finish_reason": "stop" if good else "length"}],
                                         "usage": {"prompt_tokens": 10, "completion_tokens": 5, "cost": .06}})

    async def go(before):
        client = _client(handler)
        try:
            c = Council(CouncilConfig.model_validate({"chair": "a", "max_cost_usd": 1, "budget_reserve": True,
                                                      "members": [{"name": n, "model": f"m/{n}"} for n in "abcd"]}), client)
            c.stats["a"].cost = before
            c._budget_warned = True
            c._call_estimate = lambda *a, **k: .06
            try:
                await c._ask(c.cfg.members[0], "proposal", "q", Proposal)
                return "ok", c.total_cost
            except BudgetExceeded:
                return "paused", c.total_cost
        finally:
            await client.aclose()
    state, total = asyncio.run(go(.90))
    assert state == "paused" and len(sent) == 1 and total <= 1.0
    sent.clear()
    state, _ = asyncio.run(go(.50))  # денег хватает — повтор идёт как раньше
    assert state == "ok" and len(sent) == 2


def test_t4_unknown_cost_is_counted():
    tr = [{"stage": "proposal", "member": "a", "tokens": [10, 5], "cost": 0, "parsed": {}, "cost_unknown": 1},
          {"stage": "vote", "member": "b", "tokens": [10, 5], "cost": .01, "parsed": {}}]
    sc = stage_costs(tr)
    assert sc["cost_unknown"] == 1 and "неизвестна у 1 попытки" in unknown_note(sc)
    assert unknown_note(stage_costs(tr[1:])) == ""
