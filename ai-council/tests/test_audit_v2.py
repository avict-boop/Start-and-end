"""Аудит работоспособности 25.12: лимит ключа HTTP 400, несостоявшаяся проверка фактов, остановка во время записи
итога, журнал в пакете для разбора, согласованные пределы настроек и формы, виды требований."""
from __future__ import annotations

import asyncio
import io
import json
import re
import time
import zipfile
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from council import conditions as C
from council import settings as S
from council.client import KeyLimit, ProviderError, _key_error
from council.config import CouncilConfig
from council.decision import fact_failures, summarize
from council.mock import MockClient
from council.modes import common
from council.schemas import Framing, Proposal, requirement_kind
from council.session import Council, _limit_text
from council.web import app as W

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "council" / "web" / "static"


def _client(tmp_path, monkeypatch, delay=0.0, names="abcd", **extra):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    cfg = {"chair": "a", "runs_dir": str(tmp_path / "runs"),
           "members": [{"name": n, "model": f"m/{n}"} for n in names], **extra}
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    return TestClient(W.create_app(path, mock_delay=delay)), Path(cfg["runs_dir"])


def _events(c, sid):
    return [json.loads(ln[6:]) for ln in c.get(f"/api/sessions/{sid}/events").text.splitlines() if ln.startswith("data: ")]


def _start(c, **kw):
    r = c.post("/api/sessions", json={"question": "Как запустить продукт?", "mode": "debate", "mock": True, **kw})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _until(cond, seconds=60):
    end = time.time() + seconds
    while time.time() < end:
        v = cond()
        if v:
            return v
        time.sleep(0.02)
    raise AssertionError("не дождались")


# ------------------------------------------------------------ F1 лимит ключа

def _err(msg, **meta):
    return json.dumps({"error": {"message": msg, "metadata": meta}})


@pytest.mark.parametrize("code", [400, 402, 403])
def test_key_spend_limit_is_recognised_for_any_code(code):
    e = _key_error(code, _err("This API key's spend limit does not cover another paid tool call in this request."), "p/s")
    assert isinstance(e, KeyLimit) and "лимит расходов API-ключа" in str(e)


@pytest.mark.parametrize("msg", ["context length limit exceeded", "max_tokens is over the limit", "Invalid key: tools",
                                 "rate limit for this model"])
def test_other_bad_requests_are_not_key_limit(msg):
    assert _key_error(400, _err(msg), "p/s") is None


# ------------------------------------------------------------ F2 проверка фактов не состоялась

def _no_facts(monkeypatch, broken):
    real = MockClient.complete

    async def complete(self, model, messages, **kw):
        if broken["on"] and (kw.get("meta") or {}).get("stage") == "factcheck":
            raise ProviderError("p/s: HTTP 500: поиск недоступен.")
        return await real(self, model, messages, **kw)
    monkeypatch.setattr(MockClient, "complete", complete)


def test_failed_fact_check_is_said_aloud_and_can_be_redone(tmp_path, monkeypatch):
    broken = {"on": True}
    _no_facts(monkeypatch, broken)
    c, runs = _client(tmp_path, monkeypatch, fact_check={"enabled": True})
    with c:
        sid = _start(c)
        ev = _events(c, sid)
        assert ev[-1]["type"] == "done"
        fc = next(e for e in ev if e["type"] == "factcheck")
        assert fc["results"] == {} and len(fc["failed"]) == 2
        d = json.loads((runs / f"{sid}.json").read_text(encoding="utf-8"))
        w = d["verdict"]["winner"]
        assert w in d["fact_failed"] and d["fact_checker"]
        dec = summarize(d)
        assert dec["status"] == "preliminary"
        assert any("Проверка фактов включена, но не состоялась" in r and w in r for r in dec["reasons"])
        assert any("Доделать" in x["text"] for x in dec["changes"])
        again = next(e for e in W.events_from_result(d, sid) if e["type"] == "factcheck")  # из архива — то же событие
        assert again["failed"] == d["fact_failed"] and again["results"] == {}
        md = c.get(f"/api/sessions/{sid}/report?format=md").text
        assert "не состоялась" in md
        broken["on"] = False
        assert c.post(f"/api/sessions/{sid}/redo", json={}).status_code == 200
        ev = _events(c, sid)
        assert ev[-1]["type"] == "done"
        d = json.loads((runs / f"{sid}.json").read_text(encoding="utf-8"))
        assert len(d["fact_check"]) == 2 and d["fact_failed"] == {} and fact_failures(d) == {}
        assert not any("не состоялась" in r for r in summarize(d)["reasons"])


def test_fact_failures_from_old_archive_and_other_modes():
    d = {"mode": "debate", "proposals": {"A": {}, "B": {}}, "fact_check": {},
         "stats": {"факт-чек": {"failures": ["factcheck: A: p/s: HTTP 400: лимит", "framing: x"]}}}
    assert fact_failures(d) == {"A": "p/s: HTTP 400: лимит"}
    assert fact_failures({**d, "fact_check": {"A": {}}}) == {}
    assert fact_failures({**d, "mode": "research"}) == {} and fact_failures({"mode": "debate"}) == {}


def test_page_does_not_call_failed_check_done():
    js = (STATIC / "app.js").read_text(encoding="utf-8")
    assert 'return s.facts ? "проверено" : "готово"' not in js and '"не состоялась"' in js


# ------------------------------------------------------------ F3 журнал программы в пакете для разбора

def test_bundle_keeps_tail_of_big_log(tmp_path):
    from council.diagnostics import bundle
    logs = tmp_path / "logs"
    logs.mkdir()
    lines = [f"2026-12-25 10:00:00 строка {i} Bearer abcdefgh12345678" for i in range(5000)]
    (logs / "web.log").write_text("\n".join(lines) + "\n", encoding="utf-8")
    z = zipfile.ZipFile(io.BytesIO(bundle(tmp_path, max_log_bytes=20_000)))
    text = z.read("logs/web.log").decode("utf-8")
    assert "строка 4999" in text and "строка 0 " not in text and "начало журнала пропущено" in text.splitlines()[0]
    assert all(re.match(r"2026-12-25 10:00:00 строка \d+ ", ln) for ln in text.splitlines()[1:])
    assert "abcdefgh12345678" not in text
    whole = zipfile.ZipFile(io.BytesIO(bundle(tmp_path))).read("logs/web.log").decode("utf-8")
    assert "строка 0 " in whole and "пропущено" not in whole


# ------------------------------------------------------------ F4 остановка, когда итог уже записывается

def _slow_save(monkeypatch, seconds=1.0):
    real = W.save

    def slow(*a, **k):
        time.sleep(seconds)
        return real(*a, **k)
    monkeypatch.setattr(W, "save", slow)


def test_uninterrupted_finishes_the_work():
    async def main():
        done = []

        async def work():
            await asyncio.sleep(0.1)
            done.append(1)
            return "готово"

        async def outer():
            return await W.uninterrupted(work())
        t = asyncio.create_task(outer())
        await asyncio.sleep(0.02)
        t.cancel()
        await asyncio.sleep(0.02)
        t.cancel()
        assert await t == "готово" and done == [1]

        async def bad():
            raise ValueError("сбой записи")
        with pytest.raises(ValueError):
            await W.uninterrupted(bad())
    asyncio.run(main())


def test_stop_while_result_is_being_saved(tmp_path, monkeypatch):
    _slow_save(monkeypatch)
    c, runs = _client(tmp_path, monkeypatch)
    with c:
        sid = _start(c)
        r = _until(lambda: next((x for x in [c.post(f"/api/sessions/{sid}/cancel")] if x.status_code == 409), None)
                   if (st := _state(c, sid)).saving or st.status != "running" else None)
        assert "сохраняется" in r.json()["detail"]
        assert _events(c, sid)[-1]["type"] == "done"
        assert (runs / f"{sid}.json").is_file() and not (runs / "paused" / sid).exists()
        assert c.get("/api/paused").json()["items"] == []


def _state(c, sid):
    """Состояние идущего заседания из самого приложения."""
    for route in c.app.routes:
        if getattr(route, "path", "") == "/api/sessions/{sid}/cancel":
            fn = route.endpoint
            return fn.__closure__[fn.__code__.co_freevars.index("runs")].cell_contents[sid]
    raise AssertionError("маршрут не найден")


def test_series_deleted_while_part_is_being_saved(tmp_path, monkeypatch):
    _slow_save(monkeypatch)
    c, runs = _client(tmp_path, monkeypatch, names="abc")
    with c:
        body = {"title": "Серия", "task": "Проверь Company1 Foods, Company2 Foods", "max_parallel": 1, "auto_summary": True,
                "parts": [{"title": f"П{i}", "question": f"Проверь Company{i} Foods", "objects": [f"Company{i} Foods"]}
                          for i in (1, 2)],
                "request": {"mode": "research", "mock": True, "members": ["a", "b", "c"], "chair": "a"}}
        ser = c.post("/api/series", json=body).json()["id"]
        sid = _until(lambda: c.get(f"/api/series/{ser}").json()["parts"][0].get("session_id"))
        _until(lambda: _state(c, sid).saving)
        assert c.delete(f"/api/series/{ser}").status_code == 200
        time.sleep(1.5)
        assert not list(runs.glob("2*.json")) and not list((runs / "paused").glob("*"))
        assert c.get("/api/sessions").json()["items"] == []


# ------------------------------------------------------------ F10 «Продолжить» сразу после паузы

def test_resume_right_after_pause_appears(tmp_path, monkeypatch):
    real = W.save_events

    def slow(*a, **k):
        time.sleep(0.7)
        return real(*a, **k)
    monkeypatch.setattr(W, "save_events", slow)
    c, _ = _client(tmp_path, monkeypatch, delay=0.2)
    with c:
        sid = _start(c)
        _until(lambda: any(e["type"] == "stage" for e in _state(c, sid).events))
        assert c.post(f"/api/sessions/{sid}/cancel").status_code == 200
        _until(lambda: any(e["type"] == "paused" for e in _state(c, sid).events))
        assert _state(c, sid).status == "running"  # журнал ещё дописывается
        assert c.post(f"/api/sessions/{sid}/cancel").status_code == 200  # повторное нажатие ничего не ломает
        r = c.post(f"/api/sessions/{sid}/resume", json={})
        assert r.status_code == 200, r.text
        assert _events(c, sid)[-1]["type"] == "done"
        # то же с «Удалить» сразу после паузы
        sid = _start(c)
        _until(lambda: any(e["type"] == "stage" for e in _state(c, sid).events))
        c.post(f"/api/sessions/{sid}/cancel")
        _until(lambda: any(e["type"] == "paused" for e in _state(c, sid).events))
        assert c.delete(f"/api/sessions/{sid}/paused").status_code == 200
        assert c.get("/api/paused").json()["items"] == []


# ------------------------------------------------------------ F6–F9 настройки, форма и сервер говорят одно и то же

def test_permission_hint_names_existing_container(monkeypatch, tmp_path):
    services = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))["services"]
    text = (ROOT / "council" / "settings.py").read_text(encoding="utf-8")
    names = re.findall(r"docker compose exec -u root (\w+)", text)
    assert names and set(names) <= set(services)


def test_one_budget_limit_everywhere(tmp_path, monkeypatch):
    c, _ = _client(tmp_path, monkeypatch, max_cost_usd=400)
    with c:
        q = {"question": "Как запустить продукт?", "mode": "debate", "mock": True}
        assert c.post("/api/estimate", json={**q, "budget": 400}).status_code == 200
        assert c.post("/api/estimate", json={**q, "budget": S.MAX_BUDGET + 1}).status_code == 422
    base = CouncilConfig(chair="a", members=[{"name": n, "model": f"m/{n}"} for n in "abc"])
    assert S.validate({"max_cost_usd": S.MAX_BUDGET}, base).max_cost_usd == S.MAX_BUDGET
    with pytest.raises(S.SettingsError, match="не больше \\$1000"):
        S.validate({"max_cost_usd": S.MAX_BUDGET + 1}, base)
    with pytest.raises(S.SettingsError):
        S.validate({"max_cost_usd": "много"}, base)
    for f, field in (("index.html", 'id="budget"'), ("settings.js", 'id="sBudget"')):
        tag = next(m for m in re.findall(r"<input[^>]*>", (STATIC / f).read_text(encoding="utf-8")) if field in m)
        assert f'max="{S.MAX_BUDGET:g}"' in tag


def test_quorum_is_never_above_number_of_authors():
    cfg = CouncilConfig(chair="a", quorum_large=10, min_quorum=2,
                        members=[{"name": n, "model": f"m/{n}"} for n in "abcde"])
    c = Council(cfg, MockClient(delay=0))
    assert c._quorum(4, "debate") == 4 and c._quorum(5, "research") == 5 and c._quorum(3, "debate") == 2


def test_zero_rounds_is_a_real_choice(tmp_path, monkeypatch):
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    assert 'id="rounds" type="number" min="0"' in html
    js = (STATIC / "app.js").read_text(encoding="utf-8")
    assert 'Number($("rounds").value) || 1' not in js and "Math.max(1, config.rounds" not in js
    assert js.count("function roundsValue()") == 1 and js.count("roundsValue()") >= 5
    c, runs = _client(tmp_path, monkeypatch, debate_rounds=0)
    with c:
        sid = _start(c)
        stages = [e.get("stage") for e in _events(c, sid) if e["type"] == "stage"]
        assert "critique" not in stages and "revision" not in stages and "verdict" in stages
        assert c.post(f"/api/sessions/{sid}/repeat").json()["request"]["rounds"] == 0
        assert c.post(f"/api/sessions/{sid}/redo", json={}).status_code == 200
        ev = _events(c, sid)
        assert ev[-1]["type"] == "done" and "critique" not in [e.get("stage") for e in ev if e["type"] == "stage"]


# ------------------------------------------------------------ F11 поручения — не условия к варианту

@pytest.mark.parametrize("text,kind", [
    ("Оценивать известность с весом 25%: продажи и отзывы", "task"),
    ("Рассмотреть запасной вариант — собственную марку", "task"),
    ("Поиск начать с Японии, затем расширить на Европу", "task"),
    ("Срок запуска — не более 10 дней", "condition"),
    ("Рассматривать только варианты не дороже 600 000 ₽", "condition"),
    ("Без предоплаты", "condition"),
    ("Вес упаковки — 5 кг", "condition"),
    ("Привести таблицу с ценами", "format"),
])
def test_requirement_kind_by_text(text, kind):
    assert requirement_kind(text) == kind


def test_model_kind_task_and_guard():
    f = Framing.model_validate({"refined_question": "q", "criteria": ["a"], "requirements": [
        {"text": "Поставка из Китая", "kind": "task"}, {"text": "Доказательства — вес 30%", "kind": "condition"},
        {"text": "Цена до 100 ₽", "kind": "condition"}]})
    assert f.requirement_kinds == ["task", "task", "condition"]
    assert [x["id"] for x in C.conditions_of(f.requirements, f.requirement_kinds)] == ["R3"]


def test_user_condition_stays_condition_whatever_the_wording():
    from council.session import merge_user_conditions
    reqs, kinds = merge_user_conditions(["Искать в Японии"], ["task"], ["Оценить только местных поставщиков"])
    assert kinds == ["condition", "task"] and reqs[0] == "Оценить только местных поставщиков"


# ------------------------------------------------------------ F12 отказ вместо ответа

def test_members_without_search_are_told_to_answer():
    seen = {}

    class Spy(MockClient):
        async def complete(self, model, messages, **kw):
            m = kw.get("meta") or {}
            if m.get("stage") in ("proposal", "revision"):
                seen.setdefault(m["stage"], {})[m["member"]] = str(messages[-1]["content"])
            return await super().complete(model, messages, **kw)
    cfg = CouncilConfig(chair="a", members=[{"name": n, "model": f"m/{n}", "web_search": n == "b"} for n in "abcd"])
    asyncio.run(Council(cfg, Spy(delay=0)).run("Как запустить продукт?", mode="debate"))
    for stage in ("proposal", "revision"):
        assert "You have web search" in seen[stage]["b"] and "no web search" not in seen[stage]["b"]
        assert "no web search in this step" in seen[stage]["c"]


def test_short_refusal_is_not_kept_as_separate_option():
    class Fake:
        cfg = type("X", (), {"condition_rules": True})()
        events: list = []

        def _emit(self, *a, **k):
            self.events.append(a)

    def board(orig):
        b = common.Board(question="q", refined="q", criteria=["a"], req=["Срок до 10 дней"], context=None, mode="debate",
                         conds=[{"id": "R1", "text": "Срок до 10 дней"}])
        b.proposals = {"A": Proposal(title="t", summary="план работ по шагам " * 200), "B": Proposal(title="u", summary="другой план")}
        b.initial = {"A": Proposal(title="t0", summary=orig), "B": b.proposals["B"]}
        b.authors, b.switched = {"A": "a", "B": "b"}, {"a"}
        return b
    b = board("Не могу ответить: поиск не предоставлен.")
    common.keep_originals(Fake(), b)
    assert list(b.proposals) == ["A", "B"]
    b = board("иной подход целиком " * 150)
    common.keep_originals(Fake(), b)
    assert list(b.proposals) == ["A", "B", "C"]


def test_limit_message_names_the_real_reason():
    one = type("X", (), {"completion_tokens": 66_786})()
    full = type("X", (), {"completion_tokens": 123_972})()
    assert "собственный предел" in _limit_text(one, 123_972) and "66786" in _limit_text(one, 123_972)
    assert _limit_text(full, 123_972) == "упёрся в лимит 123972 токенов"
