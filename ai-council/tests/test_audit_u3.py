"""Аудит, этап У3 «Деньги»: E-01 резерв без цен, E-02 оборванные ответы, B-01 неполный рейтинг, B-03 повторы.
Плюс G-01 (потолок лимита при повторе) — та же логика повторов."""
import asyncio
import json

import pytest

from council import estimate
from council.client import Completion
from council.mock import MockClient
from council.session import Council
from council.voting import Ranking, agreement, as_ranking, normalize_ranking, pairwise_matrix, tally
from tests.test_council import make_cfg


def run(coro):
    return asyncio.run(coro)


# ------------------------------------------------------------ E-01

def test_unknown_price_reserves_most_expensive_request_of_stage_and_warns_once():
    events = []
    c = Council(make_cfg(), MockClient(delay=0), pricing={}, stage_out={"cost_max": {"verdict": 0.2}},
                on_event=lambda e, **d: events.append((e, d)))
    m = c.cfg.member("a")
    msgs = [{"role": "user", "content": "x" * 100}]
    assert c._call_estimate(m, msgs, 1000, False, "verdict") == pytest.approx(0.2)  # раньше — средняя цена (0)
    c._note_cost("proposal", 0.03, 0, lambda: 0.0)
    assert c._call_estimate(m, msgs, 1000, False, "proposal") == pytest.approx(0.03)  # самый дорогой на этапе
    assert c._call_estimate(m, msgs, 1000, False, "critique") == pytest.approx(0.06)  # нет истории — вдвое
    warns = [d["text"] for e, d in events if e == "warning"]
    assert len(warns) == 1 and "лимит может быть превышен" in warns[0]


def test_demo_without_catalog_does_not_warn():
    events = []
    c = Council(make_cfg(), MockClient(delay=0), on_event=lambda e, **d: events.append(e))  # демо: pricing=None
    c._call_estimate(c.cfg.member("a"), [], 1000, False, "verdict")
    assert "warning" not in events


def test_learn_lengths_keeps_most_expensive_request_per_stage(tmp_path):
    tr = [{"member": "a", "stage": "verdict", "model": "m/a", "tokens": [10, 20], "cost": 0.3, "parsed": {}},
          {"member": "b", "stage": "verdict", "model": "m/b", "tokens": [10, 20], "cost": 0.1, "parsed": {}},
          {"member": "b", "stage": "proposal", "model": "m/b", "tokens": [10, 20], "cost": 0.02, "parsed": {}}]
    (tmp_path / "20260101-000000-x.json").write_text(json.dumps({"transcript": tr}), encoding="utf-8")
    out = estimate.learn_lengths(tmp_path)
    assert out["cost_max"] == {"verdict": 0.3, "proposal": 0.02}


def test_catalog_keeps_previous_list_when_refresh_fails(monkeypatch):
    calls = []

    class Client:
        def __init__(self, *a, **k):
            pass

        async def list_models(self):
            calls.append(1)
            if len(calls) > 1:
                raise OSError("сеть недоступна")
            return [{"id": "m/a"}]

        async def aclose(self):
            pass

    monkeypatch.setattr("council.client.OpenRouterClient", Client)
    cat = estimate.ModelCatalog(ttl=0)
    assert run(cat.get()) == [{"id": "m/a"}]
    assert run(cat.get()) == [{"id": "m/a"}]  # раньше None: цены пропадали, резерв считался по средней


# ------------------------------------------------------------ E-02

def test_unknown_cost_of_broken_stream_counts_towards_budget():
    c = Council(make_cfg(max_cost_usd=1.0), MockClient(delay=0))
    c._note_cost("verdict", 0.0, 2, lambda: 0.3)
    assert c.total_cost == 0 and c._spent == pytest.approx(0.6)


# ------------------------------------------------------------ B-01

def test_partial_ranking_shares_last_place():
    r = normalize_ranking(["B"], ["A", "B", "C"], partial=True)
    assert list(r) == ["B", "A", "C"] and r.tied_from == 1
    with pytest.raises(ValueError):
        normalize_ranking([], ["A", "B"], partial=True)  # пустой — по-прежнему ошибка
    with pytest.raises(ValueError):
        normalize_ranking(["A"], ["A", "B"])  # без partial — прежнее строгое правило
    d = pairwise_matrix(["A", "B", "C"], {"x": r})
    assert d["B", "A"] == 1 and d["A", "C"] == 0 and d["C", "A"] == 0  # неназванные не сравнены между собой
    rows = {row.label: row for row in tally(["A", "B", "C"], {"x": r}, {})}
    assert rows["B"].borda == 1.0 and rows["A"].borda == rows["C"].borda == 0.25
    assert as_ranking(["B", "A", "C"], ["A", "C"]).tied_from == 1  # из сохранённого бюллетеня
    a = agreement({"x": r, "y": ["A", "B", "C"]}, ["A", "C"])
    assert a["leaders_compared"] == 1  # A и C в неполном бюллетене не сравнивались


class PartialVotes(MockClient):
    """Голосующие называют только лучший вариант."""

    async def complete(self, model, messages, **kw):
        meta = kw.get("meta") or {}
        if meta.get("stage") == "vote":
            self.calls.append({"model": model, "meta": meta})
            return Completion(text=json.dumps({"ranking": [meta["labels"][0]], "rationale": "лучший"}),
                              prompt_tokens=10, completion_tokens=10, cost=0.001, model=model)
        return await super().complete(model, messages, **kw)


def test_session_accepts_partial_ballots_without_paying_again():
    cli = PartialVotes(delay=0)
    c = Council(make_cfg(), cli, seed=1)
    res = run(c.run("Вопрос?"))
    votes = [x for x in cli.calls if x["meta"].get("stage") == "vote"]
    assert len(votes) == 4  # по одному запросу на голосующего — без повторов
    assert res.verdict.final_answer and res.ballots
    assert all(len(b.ranking) == 3 and len(b.unranked) == 2 for b in res.ballots.values())


# ------------------------------------------------------------ B-03

class BadFormat(MockClient):
    """Участник d всегда отвечает не по формату."""

    async def complete(self, model, messages, **kw):
        if model == "m/d":
            self.calls.append({"model": model, "meta": kw.get("meta") or {}})
            return Completion(text="не JSON", prompt_tokens=10, completion_tokens=10, cost=0.001, model=model)
        return await super().complete(model, messages, **kw)


def test_member_failing_format_gets_one_request_on_later_stages():
    cli = BadFormat(delay=0)
    c = Council(make_cfg(json_retries=2), cli, seed=1)
    run(c.run("Вопрос?"))
    by_stage = {}
    for x in cli.calls:
        if x["model"] == "m/d":
            by_stage.setdefault(x["meta"].get("stage"), 0)
            by_stage[x["meta"].get("stage")] += 1
    first = next(iter(by_stage))
    assert by_stage[first] == 3  # первый провал — со всеми попытками
    assert all(n == 1 for st, n in by_stage.items() if st != first), by_stage


# ------------------------------------------------------------ G-01

class AlwaysCut(MockClient):
    """Участник b на этапе вариантов всегда упирается в лимит: программа продолжает, потом повторяет с большим."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.limits = []

    async def complete(self, model, messages, **kw):
        meta = kw.get("meta") or {}
        if model == "m/b" and meta.get("stage") == "proposal":
            self.limits.append(kw.get("max_tokens"))
            return Completion(text='{"summary": "очень длинный отв', prompt_tokens=10, completion_tokens=10,
                              cost=0.001, model=model, finish_reason="length", max_tokens=kw.get("max_tokens") or 0)
        return await super().complete(model, messages, **kw)


def test_retry_after_cut_never_lowers_configured_limit():
    cli = AlwaysCut(delay=0)
    c = Council(make_cfg(max_tokens=64000, max_tokens_cap=32000, json_retries=1), cli, seed=1)
    run(c.run("Вопрос?"))
    assert cli.limits and min(cli.limits) >= 64000, cli.limits  # раньше «удвоение» давало 32 000


def test_ranking_type_is_plain_list_for_storage():
    r = Ranking(["A", "B"], tied_from=1)
    assert json.loads(json.dumps(r)) == ["A", "B"]
