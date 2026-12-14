"""Этап К1 (проба): «Путь к решению» — под итогом «Дебатов» что решили и почему, простым списком.

Блок строится на клиенте только из состояния заседания: проверяем подключение (файл, раздел скрыт по умолчанию,
служебный работник, старая карта и её шрифт убраны), что из архива приходят все нужные данные, и логику на самом
модуле (node, если он есть): основа ответа и статус — с экрана решения; противоречие условиям не превращается в
победу; варианты по местам; главное замечание; какие мысли вошли в ответ."""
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

def test_path_is_wired_hidden_and_off_by_default():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    sec = re.search(r'<details id="pathSec"[^>]*>', html).group(0)
    assert " hidden" in sec  # без переключателя экран как раньше
    assert html.index("pathSec") > html.index('id="verdictSec"')  # под итогом
    assert html.index("/static/decision-path.js") < html.index("/static/app.js")
    js = (STATIC / "decision-path.js").read_text(encoding="utf-8")
    assert 'localStorage.getItem(FLAG) === "on"' in js  # включается только явно, на устройстве
    assert "innerHTML" not in js  # текст моделей — только через textContent
    assert "fetch(" not in js and "XMLHttpRequest" not in js  # ничего не запрашивает у сервера
    assert 'id="pathPref"' in (STATIC / "settings.js").read_text(encoding="utf-8")


def test_old_map_is_gone_and_path_is_served_and_cached(tmp_path):
    # прежняя «Карта идей» убрана целиком: модуль, рисунки, шрифт заголовков и его стили
    assert not (STATIC / "idea-map.js").exists()
    assert not (STATIC / "fonts" / "manrope-700.woff2").exists() and not (STATIC / "fonts" / "OFL-Manrope.txt").exists()
    css = (STATIC / "style.css").read_text(encoding="utf-8")
    assert "Manrope" not in css and "#ideaMapSec" not in css and "#pathSec" in css
    for f in ("index.html", "app.js", "settings.js"):
        assert "IdeaMap" not in (STATIC / f).read_text(encoding="utf-8") and "ideaMapSec" not in (STATIC / f).read_text(encoding="utf-8")
    with TestClient(create_app(_cfg(tmp_path), mock_delay=0, password="")) as c:
        page = c.get("/").text
        assert re.search(r'/static/decision-path\.js\?v=[0-9a-f]{10}"', page) and "idea-map.js" not in page
        shell = json.loads(c.get("/sw.js").text.split("const SHELL = ")[1].split(";\n")[0])
        assert any(u.startswith("/static/decision-path.js?v=") for u in shell)


# ------------------------------------------------------------------------------- данные из архива для блока

def test_archive_gives_the_path_everything_it_needs():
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


# ---------------------------------------------------------------------------------- логика блока (node)

NODE = shutil.which("node")
HARNESS = r"""
const vm = require("vm"), fs = require("fs");
const store = {};
const ctx = { console, localStorage: { getItem: (k) => store[k] ?? null, setItem: (k, v) => { store[k] = String(v); } },
  document: { documentElement: { dataset: {} } } };
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(process.argv[2], "utf8"), ctx);
const M = ctx.window.DecisionPath;
const cases = JSON.parse(fs.readFileSync(0, "utf8"));
const out = {};
for (const [k, s] of Object.entries(cases)) {
  const g = M.adapt(s);
  out[k] = g && JSON.parse(JSON.stringify(g));
}
const before = ctx.document.documentElement.dataset.decisionPath;
M.setFlag(true);
out.flag = [before, M.flagOn(), ctx.document.documentElement.dataset.decisionPath, store.ideaMap];
process.stdout.write(JSON.stringify(out));
"""

TITLES = {"A": "Общий журнал решений", "B": "Один день встреч", "C": "Две короткие встречи", "D": "Всё в переписке"}
TALLY = [{"label": l, "first_places": f, "ballots": 4} for l, f in (("C", 3), ("A", 1), ("B", 0), ("D", 0))]


def _state(**kw):
    s = {
        "id": "s1", "mode": "debate", "question": "Как сократить совещания?", "done": True, "error": None, "paused": None,
        "proposals": {l: {"title": t, "summary": ""} for l, t in TITLES.items()},
        "authors": {l: f"m{l.lower()}" for l in TITLES}, "revised": {"A": True}, "kept": {},
        "tally": TALLY, "coLeaders": [], "ballots": {m: {"ranking": ["C", "A", "B", "D"]} for m in "wxyz"},
        "critiques": {
            "r1": {"reviews": [{"label": "C", "scores": {"x": 7}, "weaknesses": ["Решения забудут без записи итогов", " "]},
                               {"label": "B", "scores": {"x": 3}, "weaknesses": ["Долго ждать ответа"]},
                               {"label": "Z", "scores": {"x": 1}, "weaknesses": ["чужая метка"]}]},
            "r2": {"reviews": [{"label": "C", "scores": {"x": 4},
                                "weaknesses": ["Слишком дорого", "Без записи итогов решения забудут через неделю"]}]},
            "r3": {"reviews": [{"label": "C", "scores": {"x": 9}, "weaknesses": ["VIOLATES R1: встреч больше часа"]}]},
        },
        "conditions": {"items": [{"id": "R1", "text": "Не дольше часа в неделю"}],
                       "options": {l: {"status": "pass", "items": {"R1": {"status": "pass"}}} for l in TITLES}},
        "verdict": {"winner": "C", "final_answer": "Две короткие встречи.", "why": "лучший", "acceptable": True},
        "decision": {"kind": "council", "status": "final", "leader": ["C"], "head": "C «Две короткие встречи»",
                     "reasons": [], "changes": [{"kind": "pair", "text": "Одно прямое сравнение C и A"}]},
        "ideas": [{"id": "I1", "label": "A", "idea": "Журнал решений", "decision": "included", "reason": "сохраняется ответственный"},
                  {"id": "I2", "label": "B", "idea": "Один день", "decision": "rejected", "reason": "долго"},
                  {"id": "I4", "label": "B", "idea": "Четверг", "decision": "not_addressed"},
                  {"id": "I3", "label": "D", "idea": "Дубль", "decision": "included"},
                  {"id": "I3", "label": "D", "idea": "Дубль 2", "decision": "included"}],
    }
    s.update(kw)
    return s


def _run(tmp_path, cases):
    p = tmp_path / "h.js"
    p.write_text(HARNESS, encoding="utf-8")
    run = subprocess.run([NODE, str(p), str(STATIC / "decision-path.js")], input=json.dumps(cases, ensure_ascii=False),
                         capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)


def rows(g):
    return {r["label"]: r for r in g["rows"]}


@pytest.mark.skipif(not NODE, reason="нет node")
def test_path_tells_what_was_decided_and_why(tmp_path):
    o = _run(tmp_path, {"final": _state()})
    g = o["final"]
    assert g["status"] == "final" and g["head"] == ["ok", "Окончательный итог"] and g["basis"] == "C"
    assert g["answer"] == "Две короткие встречи"
    # варианты — по местам голосования; у каждого — сколько судей поставили его первым
    assert [r["label"] for r in g["rows"]] == ["C", "A", "B", "D"] and [r["place"] for r in g["rows"]] == [1, 2, 3, 4]
    r = rows(g)
    assert r["C"]["votes"] == "первым поставили 3 из 4 судей" and r["C"]["author"] == "mc"
    assert r["C"]["role"] == ["ok", "Выбран — основа ответа"] and r["B"]["role"] == ["plain", "Проиграл по голосам"]
    assert r["C"]["cond"]["state"] == "pass"
    # мысль из A вошла в ответ — и в шапке, и у самого A; одинаковые номера мыслей у D — к варианту не привязаны
    assert g["inputs"] == [{"label": "A", "title": TITLES["A"], "text": "Журнал решений", "reason": "сохраняется ответственный"}]
    assert [x["text"] for x in r["A"]["ideasIn"]] == ["Журнал решений"] and r["D"]["ideasIn"] == []
    assert g["unattached"] == 2
    assert [(x["text"], x["decision"]) for x in r["B"]["ideasOut"]] == [("Один день", "rejected"), ("Четверг", "not_addressed")]
    # главное замечание: нарушение условия — первым, остальные — по кнопке; пустые и чужие метки не считаются
    assert r["C"]["main"]["reviewer"] == "r3" and r["C"]["main"]["text"].startswith("нарушает R1 «Не дольше часа в неделю»")
    assert len(r["C"]["objections"]) == 4 and len(r["B"]["objections"]) == 1 and r["A"]["main"] is None
    assert g["changes"] == ["Одно прямое сравнение C и A"]
    assert g["steps"][0] == "4 варианта" and "голосовали 4 судьи" in g["steps"] and "доработано 1" in g["steps"]
    assert r["A"]["revised"] and o["flag"] == ["off", True, "on", "on"]


@pytest.mark.skipif(not NODE, reason="нет node")
def test_main_objection_is_the_one_others_repeat(tmp_path):
    s = _state()
    s["critiques"]["r3"]["reviews"][0]["weaknesses"] = ["Слишком формально"]
    g = _run(tmp_path, {"x": s})["x"]
    m = rows(g)["C"]["main"]
    # «решения забудут… записи итогов» повторил другой рецензент — оно главное, а не первое попавшееся;
    # из двух похожих — у более строгого рецензента (r2 оценил вариант ниже)
    assert m["reviewer"] == "r2" and m["echo"] == 1 and "забудут" in m["text"]


@pytest.mark.skipif(not NODE, reason="нет node")
def test_path_never_turns_a_violation_into_a_win(tmp_path):
    fail = _state()
    fail["conditions"]["options"]["C"] = {"status": "fail", "items": {"R1": {"status": "fail", "quotes": ["две встречи по часу"]}}}
    cond = _state()
    cond["conditions"]["options"]["C"] = {"status": "unknown", "items": {"R1": {"status": "unknown"}}}
    off = _state()  # правила по условиям выключены в настройках (Р3): нарушение — для сведения, выбор по голосам
    off["conditions"] = {**fail["conditions"], "options": dict(fail["conditions"]["options"]), "enforced": False}
    o = _run(tmp_path, {
        "fail": fail, "cond": cond, "off": off,
        "none": _state(decision=None, verdict={"winner": "C", "acceptable": False, "final_answer": "Подходящих нет",
                                               "decisive_defects": ["все дольше часа"]}),
        "tie": _state(decision={"kind": "council", "status": "preliminary", "leader": ["A", "C"], "head": "",
                                "reasons": ["Председатель не ответил, а по голосам A и C не различить."]}, coLeaders=["C", "A"]),
        "old": _state(decision=None, verdict={"winner": "B", "why": "Председатель не ответил", "acceptable": True},
                      kept={"D": "A"}),
        "nolead": _state(decision={"kind": "council", "status": "final", "leader": [], "head": ""}),
        "research": _state(mode="research"), "paused": _state(paused={"reason": "budget"}), "running": _state(done=False),
    })
    x = o["fail"]
    assert x["status"] == "inconsistent" and x["basis"] is None and x["head"] == ["bad", "Расхождение в данных"]
    assert "нарушает обязательное условие" in x["answer"] and x["inputs"] == []
    r = rows(x)
    assert r["C"]["role"][0] == "bad" and r["C"]["cond"]["text"] == "«Не дольше часа в неделю» — нет: «две встречи по часу»"
    assert r["A"]["role"] == ["plain", "Не выбран"]  # никто не выбран — «проиграл» не пишем
    assert o["nolead"]["status"] == "inconsistent" and "не указана" in o["nolead"]["answer"]

    f = o["off"]
    assert f["status"] == "final" and f["basis"] == "C" and rows(f)["C"]["role"] == ["ok", "Выбран — основа ответа"]
    assert rows(f)["C"]["cond"]["state"] == "fail" and "нет" in rows(f)["C"]["cond"]["text"]  # нарушение видно

    c = o["cond"]
    assert c["head"] == ["warn", "Условный выбор"] and c["basis"] == "C" and rows(c)["C"]["role"][1].startswith("Выбран условно")
    assert c["reasons"] and "не подтверждено" in c["reasons"][0]

    n = o["none"]
    assert n["status"] == "none_fit" and n["basis"] is None and n["reasons"] == ["все дольше часа"]
    assert {r["role"][1] for r in n["rows"]} == {"Не рекомендован"}

    t = o["tie"]
    assert t["tie"] and t["head"] == ["warn", "Ничья — выбор не сделан"] and "поровну" in t["answer"]
    assert rows(t)["A"]["role"][1] == rows(t)["C"]["role"][1] == "Делит первое место — выбор не сделан"
    assert rows(t)["C"]["votes"].endswith("поровну с A")

    old = o["old"]  # старое заседание без экрана решения: по записи итога; председатель не ответил — предварительный
    assert old["status"] == "preliminary" and old["basis"] == "B" and old["head"] == ["warn", "Предварительный итог"]
    assert rows(old)["D"]["keptFrom"] == "A" and rows(old)["C"]["role"][1] == "Выше по голосам, но председатель выбрал B"
    assert "председатель не ответил" in old["steps"]

    assert o["research"] is None and o["paused"] is None and o["running"] is None  # только готовые «Дебаты»
