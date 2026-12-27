"""Этап Б аудита 10.12: деньги, поток ответа, отчёты, статистика, настройки, сеть — правильный результат."""

import asyncio
import io
import json

import httpx
import pytest

from council.client import OpenRouterClient
from council.config import CouncilConfig
from council.mock import MockClient
from council.schemas import Proposal
from council.session import BudgetExceeded, Council


def cfg(**kw):
    return CouncilConfig.model_validate({"chair": "a", "members": [{"name": n, "model": f"m/{n}"} for n in "abcd"], **kw})


def _run(handler, **kw):
    async def go():
        client = OpenRouterClient("test", transport=httpx.MockTransport(handler), max_retries=1, retry_base_delay=0)
        try:
            return await client.complete("test/model", [], temperature=0, max_tokens=50, **kw)
        finally:
            await client.aclose()
    return asyncio.run(go())


def _sse(*chunks, done=True):
    body = "".join("data: " + json.dumps(c) + "\n\n" for c in chunks) + ("data: [DONE]\n\n" if done else "")
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body)


def test_stream_eof_without_finish_is_retried():
    n = 0

    def handler(req):
        nonlocal n
        n += 1
        if n == 1:
            return _sse({"id": "g1", "choices": [{"delta": {"content": '{"answer":"ye'}}]}, done=False)
        return _sse({"id": "g2", "choices": [{"delta": {"content": '{"answer":"yes"}'}, "finish_reason": "stop"}],
                     "usage": {"prompt_tokens": 5, "completion_tokens": 3, "cost": 0.01}})

    comp = _run(handler)
    assert n == 2 and comp.text == '{"answer":"yes"}' and comp.finish_reason == "stop"
    assert comp.cost == pytest.approx(0.01) and comp.cost_unknown == 1


def test_usage_before_stream_error_is_counted():
    n = 0

    def handler(req):
        nonlocal n
        n += 1
        if n == 1:
            return _sse({"id": "g1", "choices": [{"delta": {"content": "partial"}}],
                         "usage": {"prompt_tokens": 100, "completion_tokens": 50, "cost": 0.30}},
                        {"error": {"code": 500, "message": "interrupted"}}, done=False)
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                                         "usage": {"prompt_tokens": 10, "completion_tokens": 5, "cost": 0.10}})

    comp = _run(handler)
    assert n == 2 and comp.cost == pytest.approx(0.40) and comp.prompt_tokens == 110


def test_paid_inner_retry_is_in_metrics():
    from council.costs import stage_costs
    n = 0

    def handler(req):
        nonlocal n
        n += 1
        if n == 1:
            return httpx.Response(200, json={"choices": [{"message": {"content": ""}, "finish_reason": "length"}],
                                             "usage": {"prompt_tokens": 100, "completion_tokens": 100, "cost": 0.30}})
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"title":"t","summary":"s"}'},
                                                      "finish_reason": "stop"}],
                                         "usage": {"prompt_tokens": 10, "completion_tokens": 5, "cost": 0.10}})

    async def go():
        client = OpenRouterClient("test", transport=httpx.MockTransport(handler), max_retries=1, retry_base_delay=0)
        try:
            c = Council(cfg(max_cost_usd=5), client)
            await c._ask(c.cfg.members[0], "proposal", "q", Proposal)
            return c, stage_costs(c.transcript)
        finally:
            await client.aclose()

    c, m = asyncio.run(go())
    assert c.total_cost == pytest.approx(0.40)
    assert m["stages"][0]["requests"] == 2 and m["stages"][0]["extra"] == 1
    assert m["extra_cost"] == pytest.approx(0.30)


def test_budget_gate_rechecks_before_send():
    config = cfg(max_cost_usd=1.0, max_concurrency=5, budget_reserve=True)
    c = Council(config, MockClient(delay=0.02))
    c.stats["a"].cost = 0.81
    c._budget_warned = True
    c._call_estimate = lambda *a, **k: 0.06
    original = c._complete

    async def counted(member, *a, **k):
        r = await original(member, *a, **k)
        r.cost = 0.06
        return r

    c._complete = counted

    async def go():
        return await asyncio.gather(*(c._ask(m, "proposal", "q", Proposal) for m in config.members),
                                    return_exceptions=True)

    res = asyncio.run(go())
    assert any(isinstance(x, BudgetExceeded) for x in res)
    assert c.total_cost <= 1.0 + 1e-9


def test_zero_concurrency_rejected():
    from council.settings import validate
    with pytest.raises(Exception):
        validate({"max_concurrency": 0}, cfg())


def test_decision_reports_show_rejection_in_every_format():
    from docx import Document
    from council.reports import samples
    from council.reports.docx import render_decision_docx
    from council.reports.html import render_decision_html
    from council.reports.md import render_decision_md
    from council.reports.view import View
    data = samples.quick_short()
    data["verdict"].update(acceptable=False, decisive_defects=["Every option violates the required condition"])
    v = View(data)
    word = "\n".join(p.text for p in Document(io.BytesIO(render_decision_docx(v))).paragraphs)
    for text in (render_decision_md(v), render_decision_html(v), word):
        assert "Ни один вариант не подходит" in text


def _session(acceptable=True, mock=False):
    return {"question": "q", "mode": "debate", "request": {"mock": mock}, "authors": {"A": "analyst"},
            "verdict": {"winner": "A", "acceptable": acceptable}, "stats": {"analyst": {"cost": 0.25}},
            "transcript": [{"member": "analyst", "model": "synthetic/model"}]}


def test_rejected_answer_is_not_a_win_and_demo_not_in_history():
    from council.model_notes import history
    from council.stats import compute
    assert history([_session(acceptable=False)])["synthetic/model"]["wins"] == 0
    assert "synthetic/model" not in history([_session(mock=True)])

    class Archive:
        def stems(self):
            return ["demo"]

        def load(self, stem):
            return _session(mock=True)

    st = compute(Archive())
    assert st["demo_only"] is True and st["demo_sessions"] == 1  # настоящих нет — показываем демо с пометкой

    class Mixed(Archive):
        def stems(self):
            return ["demo", "real"]

        def load(self, stem):
            return _session(mock=stem == "demo")

    st = compute(Mixed())
    assert st["sessions"] == 1 and st["total_cost"] == 0.25 and st["demo_sessions"] == 1 and not st["demo_only"]


def test_search_probe_without_citations_is_not_ok(tmp_path, monkeypatch):
    import yaml
    from fastapi.testclient import TestClient
    import council.web.app as web
    from council.client import Completion

    class NoSearch:
        def __init__(self, *a, **k):
            pass

        async def complete(self, *a, **k):
            return Completion(text='{"answer":"memory"}', model="test/model", citations=[])

        async def aclose(self):
            pass

    monkeypatch.setenv("OPENROUTER_API_KEY", "TEST_ONLY")
    monkeypatch.setattr(web, "OpenRouterClient", NoSearch)
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(cfg(runs_dir=str(tmp_path / "runs")).model_dump()), encoding="utf-8")
    client = TestClient(web.create_app(path, password=""))
    try:
        r = client.post("/api/search-test", json={"model": "test/model"}).json()
    finally:
        client.close()
    assert r["ok"] is False and r["answered"] is True


def test_browser_blocks_navigation_to_internal_address(monkeypatch):
    from council import browser, links

    class Page:
        url = ""

        async def goto(self, url, **kw):
            self.url = "http://127.0.0.1:8000/internal"
            return type("R", (), {"status": 200})()

        async def wait_for_load_state(self, *a, **k):
            pass

        async def content(self):
            return "<html><body>PRIVATE</body></html>"

    class Context:
        def __init__(self):
            self.page, self.routes = Page(), []

        async def new_page(self):
            return self.page

        async def route(self, *a, **k):
            self.routes.append(a)

        async def close(self):
            pass

    ctx = Context()

    class Browser:
        async def new_context(self, **kw):
            return ctx

    async def get_browser(limit):
        monkeypatch.setitem(browser._state, "sem", asyncio.Semaphore(1))
        return Browser()

    monkeypatch.setattr(browser, "available", lambda: True)
    monkeypatch.setattr(browser, "_browser", get_browser)
    r = asyncio.run(links._via_browser("https://93.184.216.34/", {"status": "blocked", "code": 403}, None))
    assert r.get("text") != "private" and r["status"] == "blocked"
    assert ctx.routes
