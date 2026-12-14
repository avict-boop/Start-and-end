"""Этап К1 (карта идей, проба): итог «Дебатов» картой — варианты, возражения и путь к итогу.

Карта строится на клиенте только из состояния заседания: проверяем подключение (файл, шрифт, раздел скрыт по
умолчанию, служебный работник), что из архива приходят все нужные ей данные, и логику итога на самом модуле
(node, если он есть): основа ответа и статус — с экрана решения; противоречие условиям не превращается в победу."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from council.web.app import create_app, events_from_result
from tests.test_stage_g1 import _r06, go

STATIC = Path(__file__).resolve().parents[1] / "council" / "web" / "static"


def _cfg(tmp_path):
    cfg = {"chair": "a", "runs_dir": str(tmp_path / "runs"), "members": [{"name": n, "model": f"m/{n}"} for n in "ab"]}
    (tmp_path / "c.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    return tmp_path / "c.yaml"


# ------------------------------------------------------------------------------------------- подключение

def test_map_is_wired_hidden_and_off_by_default():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    sec = re.search(r'<details id="ideaMapSec"[^>]*>', html).group(0)
    assert " hidden" in sec  # без переключателя экран как раньше
    assert html.index("ideaMapSec") > html.index('id="verdictSec"')  # под итогом
    assert html.index("/static/idea-map.js") < html.index("/static/app.js")
    js = (STATIC / "idea-map.js").read_text(encoding="utf-8")
    assert 'localStorage.getItem(FLAG) === "on"' in js  # включается только явно, на устройстве
    assert "innerHTML" not in js  # текст моделей — только через textContent
    assert "fetch(" not in js and "XMLHttpRequest" not in js  # ничего не запрашивает у сервера
    assert 'id="ideaMapPref"' in (STATIC / "settings.js").read_text(encoding="utf-8")


def test_map_script_font_and_licence_are_served_and_cached(tmp_path):
    assert (STATIC / "fonts" / "manrope-700.woff2").stat().st_size > 5000
    assert "SIL OPEN FONT LICENSE" in (STATIC / "fonts" / "OFL-Manrope.txt").read_text(encoding="utf-8").upper()
    css = (STATIC / "style.css").read_text(encoding="utf-8")
    assert "/static/fonts/manrope-700.woff2" in css and "#ideaMapSec" in css
    with TestClient(create_app(_cfg(tmp_path), mock_delay=0, password="")) as c:
        page = c.get("/").text
        assert re.search(r'/static/idea-map\.js\?v=[0-9a-f]{10}"', page)
        shell = json.loads(c.get("/sw.js").text.split("const SHELL = ")[1].split(";\n")[0])
        assert any(u.startswith("/static/idea-map.js?v=") for u in shell)
        assert c.get("/static/fonts/manrope-700.woff2").status_code == 200


# ------------------------------------------------------------------------------- данные из архива для карты

def test_archive_gives_the_map_everything_it_needs():
    r, _ = go(_r06(), mode="debate", q="Срок доставки строго не более 10 дней", criteria=["Срок"])
    d = r.to_dict()
    ev = events_from_result(d, "x")
    by = {}
    for e in ev:
        by.setdefault(e["type"], []).append(e)
    assert by["start"][0]["mode"] == "debate" and by["proposals"][0]["proposals"]
    assert any(e.get("stage") == "critique" for e in by["member_done"])  # возражения
    assert by["kept_originals"][0]["source"] == r.kept_originals  # «исходная версия X»
    assert by["conditions"][0]["options"]  # условие по каждому варианту
    dec = by["decision"][0]
    assert dec["kind"] == "council" and dec["status"] and dec["leader"]  # основа ответа — с экрана решения
    assert "ideas" in by["verdict"][0]
    assert [e["type"] for e in ev][-1] == "done"


# -------------------------------------------------------------------------------------- логика карты (node)

NODE = shutil.which("node")
HARNESS = r"""
const vm = require("vm"), fs = require("fs");
const store = {};
const ctx = { console, localStorage: { getItem: (k) => store[k] ?? null, setItem: (k, v) => { store[k] = String(v); } },
  document: { documentElement: { dataset: {} } } };
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(process.argv[2], "utf8"), ctx);
const M = ctx.window.IdeaMap;
const cases = JSON.parse(fs.readFileSync(0, "utf8"));
const out = {};
for (const [k, s] of Object.entries(cases)) {
  const g = M.adapt(s);
  out[k] = g && { status: g.status, head: g.head, answer: g.answer, basis: g.basis, tie: g.tie, conditional: g.conditional,
    edges: Object.fromEntries(g.nodes.map((n) => [n.label, n.edge])), unattached: g.unattached.length,
    objections: Object.fromEntries(g.nodes.map((n) => [n.label, n.objections.length])),
    kept: Object.fromEntries(g.nodes.map((n) => [n.label, n.keptFrom])), art: M.pickArt(g.nodes) };
}
const before = ctx.document.documentElement.dataset.ideaMap;
M.setFlag(true);
out.flag = [before, M.flagOn(), ctx.document.documentElement.dataset.ideaMap];
process.stdout.write(JSON.stringify(out));
"""

TITLES = {"A": "Общий журнал решений", "B": "Один день встреч", "C": "Две короткие встречи", "D": "Всё в переписке"}


def _state(**kw):
    s = {
        "id": "s1", "mode": "debate", "question": "Как сократить совещания?", "done": True, "error": None, "paused": None,
        "proposals": {l: {"title": t, "summary": ""} for l, t in TITLES.items()},
        "revised": {}, "kept": {},
        "critiques": {"r1": {"reviews": [{"label": "B", "weaknesses": ["Долго ждать"]},
                                         {"label": "C", "weaknesses": ["Решения забудут", " "]},
                                         {"label": "Z", "weaknesses": ["чужая метка"]}]}},
        "conditions": {"items": ["Не дольше часа в неделю"], "options": {l: {"status": "pass"} for l in TITLES}},
        "verdict": {"winner": "C", "final_answer": "Две короткие встречи.", "why": "лучший", "acceptable": True},
        "decision": {"kind": "council", "status": "final", "leader": ["C"], "head": "C «Две короткие встречи»"},
        "ideas": [{"id": "I1", "label": "A", "idea": "Журнал решений", "decision": "included"},
                  {"id": "I2", "label": "B", "idea": "Один день", "decision": "rejected"},
                  {"id": "I3", "label": "D", "idea": "Дубль", "decision": "included"},
                  {"id": "I3", "label": "D", "idea": "Дубль 2", "decision": "included"}],
    }
    s.update(kw)
    return s


@pytest.mark.skipif(not NODE, reason="нет node")
def test_map_logic_follows_the_decision_screen(tmp_path):
    fail = _state()
    fail["conditions"] = {"items": ["x"], "options": {"A": {"status": "pass"}, "B": {"status": "pass"},
                                                      "C": {"status": "fail"}, "D": {"status": "pass"}}}
    cond = _state()
    cond["conditions"] = {"items": ["x"], "options": {"C": {"status": "unknown"}}}
    cases = {
        "final": _state(),
        "fail": fail,
        "cond": cond,
        "none": _state(decision=None, verdict={"winner": "", "acceptable": False, "final_answer": "Подходящих нет"}),
        "tie": _state(decision={"kind": "council", "status": "preliminary", "leader": ["A", "C"], "head": ""}),
        "old": _state(decision=None, verdict={"winner": "B", "why": "Председатель не ответил", "acceptable": True},
                      kept={"D": "A"}),
        "nolead": _state(decision={"kind": "council", "status": "final", "leader": [], "head": ""}),
        "research": _state(mode="research"),
        "paused": _state(paused={"reason": "budget"}),
        "running": _state(done=False),
    }
    p = tmp_path / "cases.json"
    p.write_text(json.dumps(cases, ensure_ascii=False), encoding="utf-8")
    h = tmp_path / "h.js"
    h.write_text(HARNESS, encoding="utf-8")
    run = subprocess.run([NODE, str(h), str(STATIC / "idea-map.js")], input=p.read_text(encoding="utf-8"),
                         capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert run.returncode == 0, run.stderr
    o = json.loads(run.stdout)

    f = o["final"]
    assert f["status"] == "final" and f["head"] == "Итог совета" and f["basis"] == "C"
    assert f["answer"] == "Две короткие встречи"
    # основа — C; учтённая мысль A ведёт к итогу; отклонённая B и дубль номера D — не привязаны к итогу
    assert f["edges"] == {"A": "idea", "B": "", "C": "base", "D": ""}
    assert f["unattached"] == 2  # одинаковые номера — «источник не установлен», а не угадывание
    assert f["objections"] == {"A": 0, "B": 1, "C": 1, "D": 0}  # пустые и чужие метки не считаются
    # рисунки — по словам названия, без повторов (кроме лампочки)
    assert f["art"] == {"A": "book", "B": "calendar", "C": "chat", "D": "mail"}

    # запись итога противоречит установленному «нет» — карта не рисует победу
    x = o["fail"]
    assert x["status"] == "inconsistent" and x["basis"] is None and x["head"] == "Расхождение в данных"
    assert "нарушает условие" in x["answer"] and set(x["edges"].values()) == {""}
    assert o["nolead"]["status"] == "inconsistent" and "не указана" in o["nolead"]["answer"]

    assert o["cond"]["head"] == "Условный выбор" and o["cond"]["conditional"] and o["cond"]["basis"] == "C"
    assert o["none"]["status"] == "none_fit" and o["none"]["basis"] is None and set(o["none"]["edges"].values()) == {""}
    t = o["tie"]
    assert t["tie"] and t["head"] == "Ничья — выбор не сделан" and t["answer"] == "A и C — поровну по голосам"
    assert t["edges"]["A"] == "tie" and t["edges"]["C"] == "tie"
    # старое заседание без экрана решения: по записи итога, председатель не ответил — предварительный
    old = o["old"]
    assert old["status"] == "preliminary" and old["basis"] == "B" and old["head"] == "Предварительный итог"
    assert old["kept"]["D"] == "A"

    assert o["research"] is None and o["paused"] is None and o["running"] is None  # только готовые «Дебаты»
    assert o["flag"] == ["off", True, "on"]
