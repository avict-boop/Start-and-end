"""Аудит, этап У5 «Мелочи»: B-02 шкала 0–100, B-04 «ответ председателя не прошёл проверку», G-02 председатель —
адвокат дьявола, G-03 подсказка кворума, G-04 поиск у всех, B-05 совет из двух, A-04 внутренние адреса, A-05 CSP,
H-02 версия Python."""
import asyncio
import base64
import hashlib
import json
import re
import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from council import links
from council.client import Completion
from council.decision import summarize
from council.mock import MockClient
from council.schemas import CritiqueSet
from council.session import Council
from council.voting import normalize_critique, scale_warnings
from council.web.app import APP_CSP, create_app
from tests.test_council import make_cfg

ROOT = Path(__file__).resolve().parents[1]


def run(coro):
    return asyncio.run(coro)


# ------------------------------------------------------------ B-02 шкала 0–100

def crit_set(scores_by_label):
    return CritiqueSet.model_validate({"reviews": [{"label": l, "scores": s} for l, s in scores_by_label.items()]})


def test_scores_on_100_scale_are_divided_by_ten_with_a_note():
    cs = normalize_critique(crit_set({"A": {"Цена": 75, "Риск": 40}, "B": {"Цена": 5, "Риск": 100}}),
                            ["A", "B"], ["Цена", "Риск"])
    got = {r.label: r.scores for r in cs.reviews}
    assert got == {"A": {"Цена": 7.5, "Риск": 4.0}, "B": {"Цена": 1.0, "Риск": 10.0}}   # 5/100 → не ниже 1
    assert "0–100" in cs.scale_note
    assert scale_warnings({"b": cs, "c": crit_set({})}) == [("b", cs.scale_note)]


def test_regular_scores_are_untouched_and_nonsense_still_rejected():
    cs = normalize_critique(crit_set({"A": {"Цена": 7}}), ["A"], ["Цена"])
    assert cs.reviews[0].scores == {"Цена": 7} and cs.scale_note == ""
    with pytest.raises(ValueError, match="вне диапазона"):
        normalize_critique(crit_set({"A": {"Цена": 150}}), ["A"], ["Цена"])
    with pytest.raises(ValueError, match="вне диапазона"):
        normalize_critique(crit_set({"A": {"Цена": 0}}), ["A"], ["Цена"])


class Hundred(MockClient):
    """Участник b оценивает по шкале 0–100."""

    async def complete(self, model, messages, **kw):
        res = await super().complete(model, messages, **kw)
        if model == "m/b" and (kw.get("meta") or {}).get("stage") == "critique":
            out = json.loads(res.text)
            for r in out["reviews"]:
                r["scores"] = {k: v * 10 for k, v in r["scores"].items()}
            res = Completion(text=json.dumps(out, ensure_ascii=False), prompt_tokens=10, completion_tokens=10,
                             cost=0.001, model=model)
        return res


def test_member_on_100_scale_stays_in_critique_with_one_request():
    events = []
    cli = Hundred(delay=0)
    c = Council(make_cfg(), cli, seed=1, on_event=lambda e, **d: events.append((e, d)))
    res = run(c.run("Вопрос?"))
    assert sum(1 for x in cli.calls if x["model"] == "m/b" and x["meta"].get("stage") == "critique") == 1
    assert "b" in res.critiques
    assert all(1 <= v <= 10 for r in res.critiques["b"].reviews for v in r.scores.values())
    assert any(e == "warning" and d.get("member") == "b" and "0–100" in d["text"] for e, d in events)


# ------------------------------------------------------------ B-04 ответ председателя отклонён проверкой

class WrongWinner(MockClient):
    """Председатель отвечает, но называет несуществующий вариант — ответ не проходит проверку."""

    async def complete(self, model, messages, **kw):
        if (kw.get("meta") or {}).get("stage") == "verdict":
            self.calls.append({"model": model, "meta": kw.get("meta") or {}})
            out = {"winner": "Z", "final_answer": "Итог: вариант Z.", "why": "так лучше"}
            return Completion(text=json.dumps(out, ensure_ascii=False), prompt_tokens=10, completion_tokens=10,
                              cost=0.001, model=model)
        return await super().complete(model, messages, **kw)


def test_rejected_chair_answer_is_not_called_silence():
    res = run(Council(make_cfg(), WrongWinner(delay=0), seed=1).run("Вопрос?"))
    v = res.verdict
    assert v.why.startswith("Ответ председателя не прошёл проверку (")
    assert "Председатель не ответил" not in v.why
    assert v.unfinished == "ответ председателя не прошёл проверку"
    reasons = " ".join(summarize(res.to_dict()).get("reasons") or [])
    assert "Председатель не ответил" not in reasons


def test_silent_chair_is_still_reported_as_silent():
    res = run(Council(make_cfg(), MockClient(delay=0, fail_models={"m/a"}), seed=1).run("Вопрос?"))
    assert res.verdict.why.startswith("Председатель не ответил")
    assert res.verdict.unfinished.startswith("председатель не ответил")


def test_research_fallback_names_the_rejection():
    from council import research as R
    v = R.fallback_verdict("A", {}, None, ["q"], head="Ответ председателя не прошёл проверку (пустой итог)")
    assert v.why.startswith("Ответ председателя не прошёл проверку") and "не прошёл проверку" in v.final_answer
    assert v.unfinished == "ответ председателя не прошёл проверку"


def test_stats_count_rejected_chair_as_fallback(tmp_path):
    """В статистике председателя такой итог — «итог по голосованию», а не его самостоятельное решение."""
    from council.archive import Archive
    from council.stats import compute
    res = run(Council(make_cfg(), WrongWinner(delay=0), seed=1).run("Вопрос?"))
    d = {**res.to_dict(), "request": {"chair": "a"}}
    (tmp_path / "20260101-000000-vopros.json").write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    row = next(r for r in compute(Archive(tmp_path))["chairs"] if r["name"] == "a")
    assert row["fallbacks"] == 1 and row["decisions"] == 0


# ------------------------------------------------------------ G-02, G-04, B-05 состав совета

def setup_warnings(cfg, mode="debate"):
    events = []
    Council(cfg, MockClient(delay=0), on_event=lambda e, **d: events.append((e, d)))._setup_warnings(mode)
    return [d["text"] for e, d in events if e == "warning"]


def test_chair_as_devil_advocate_warns():
    warns = setup_warnings(make_cfg(devil_advocate="a"))
    assert any("адвокат дьявола" in w for w in warns)
    assert not setup_warnings(make_cfg(devil_advocate="b"))


def test_web_search_for_everyone_warns_about_cost():
    cfg = make_cfg(members=[{"name": n, "model": f"m/{n}", "web_search": True} for n in "abcd"])
    assert any("поиск в интернете включён у всех" in w for w in setup_warnings(cfg))
    cfg = make_cfg(members=[{"name": n, "model": f"m/{n}", "web_search": n in "ab"} for n in "abcd"])
    assert not setup_warnings(cfg)


def test_two_member_council_warns_that_result_is_preliminary():
    cfg = make_cfg(members=[{"name": n, "model": f"m/{n}"} for n in "ab"])
    assert any("2 участника" in w and "Предварительным" in w for w in setup_warnings(cfg))
    assert not setup_warnings(cfg, "evaluate")       # варианты дал человек — голосуют за все
    assert not setup_warnings(make_cfg(devil_advocate="a"), "selection")


def test_setup_warning_reaches_session_events():
    events = []
    run(Council(make_cfg(devil_advocate="a"), MockClient(delay=0), seed=1,
                on_event=lambda e, **d: events.append((e, d))).run("Вопрос?"))
    assert any(e == "warning" and d.get("stage") == "setup" for e, d in events)


def test_quorum_hint_mentions_large_quorum():
    js = (ROOT / "council" / "web" / "static" / "settings.js").read_text(encoding="utf-8")
    hint = re.search(r'id="sQuorum"[^\n]*', js).group(0)
    assert "Кворума при 4+ авторах" in hint


# ------------------------------------------------------------ A-04 внутренние адреса

@pytest.mark.parametrize("ip", ["100.64.1.1", "10.0.0.1", "192.168.1.1", "127.0.0.1", "169.254.169.254",
                                "192.0.2.5", "::1", "::ffff:127.0.0.1", "fe80::1%eth0", "0.0.0.0", "224.0.1.1"])
def test_non_public_addresses_are_internal(ip):
    assert links._bad_ip(ip)


@pytest.mark.parametrize("ip", ["8.8.8.8", "93.184.216.34", "2001:4860:4860::8888"])
def test_public_addresses_are_allowed(ip):
    assert not links._bad_ip(ip)


class _Hits(BaseHTTPRequestHandler):
    hits = 0

    def do_GET(self):  # noqa: N802
        type(self).hits += 1
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(b"<html><body>secret</body></html>")

    def log_message(self, *a):
        pass


@pytest.fixture
def local_server(monkeypatch):
    for v in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(v, raising=False)
    _Hits.hits = 0
    srv = HTTPServer(("127.0.0.1", 0), _Hits)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1]
    srv.shutdown()


def test_connection_goes_only_to_the_checked_address(local_server, monkeypatch):
    """Имя при проверке было публичным, а при подключении «перепривязано» к 127.0.0.1 (DNS rebinding)."""
    async def looks_public(url):
        return False

    real = socket.getaddrinfo

    def rebinding(host, *a, **k):
        if host == "rebind.example":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 0))]
        return real(host, *a, **k)

    monkeypatch.setattr(links, "is_internal", looks_public)
    monkeypatch.setattr(socket, "getaddrinfo", rebinding)
    got = run(links.check_links([f"http://rebind.example:{local_server}/x"], texts=True, browser=False))
    assert got[f"http://rebind.example:{local_server}/x"]["status"] == "refused"
    assert _Hits.hits == 0


def test_pinned_transport_still_fetches_when_address_is_allowed(local_server, monkeypatch):
    async def looks_public(url):
        return False

    monkeypatch.setattr(links, "is_internal", looks_public)
    monkeypatch.setattr(links, "_bad_ip", lambda ip: False)   # «публичный» адрес — тот же локальный сервер
    url = f"http://127.0.0.1:{local_server}/x"
    got = run(links.check_links([url], texts=True, browser=False))
    assert got[url]["status"] == "ok" and "secret" in got[url]["text"] and _Hits.hits == 1


# ------------------------------------------------------------ A-05 CSP

@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    cfg = {"chair": "a", "runs_dir": str(tmp_path / "runs"),
           "members": [{"name": n, "model": f"m/{n}"} for n in "abc"]}
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    with TestClient(create_app(path, mock_delay=0)) as c:
        yield c


def test_pages_carry_content_security_policy(client):
    r = client.get("/")
    assert r.headers["content-security-policy"] == APP_CSP
    assert "script-src 'self'" in APP_CSP and "unsafe-eval" not in APP_CSP and "object-src 'none'" in APP_CSP
    assert "content-security-policy" not in client.get("/api/config").headers   # JSON — без CSP страниц
    index = (ROOT / "council" / "web" / "static" / "index.html").read_text(encoding="utf-8")
    assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", index)                  # встроенных скриптов нет
    assert not re.search(r"\son[a-z]+=", index)                                   # и обработчиков в разметке


def test_html_report_runs_only_its_own_script(client):
    sid = client.post("/api/sessions", json={"question": "Вопрос?", "mock": True}).json()["id"]
    with client.stream("GET", f"/api/sessions/{sid}/events") as r:
        for _ in r.iter_lines():
            pass
    r = client.get(f"/api/sessions/{sid}/report?format=html")
    assert r.status_code == 200
    csp = r.headers["content-security-policy"]
    assert "default-src 'none'" in csp
    scripts = re.findall(r"<script>(.*?)</script>", r.text, flags=re.S)
    assert len(scripts) == 1
    digest = base64.b64encode(hashlib.sha256(scripts[0].encode("utf-8")).digest()).decode()
    assert f"'sha256-{digest}'" in csp
    assert "onclick" not in r.text and "data-print" in r.text


# ------------------------------------------------------------ H-02

def test_package_requires_python_312():
    assert 'requires-python = ">=3.12"' in (ROOT / "pyproject.toml").read_text(encoding="utf-8")
