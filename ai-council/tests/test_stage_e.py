"""Этап Е (аудит 13.12): обязательные условия и исходные данные на форме, «что поняла программа», каждое поле формы
действует в своём режиме (T2: досье не обещает табличных этапов), настройки по смыслу и с отметкой отличий."""
from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from council.config import CouncilConfig
from council.mock import MockClient
from council.session import AREA_LINE, Council, clean_conditions, merge_user_conditions

STATIC = Path(__file__).resolve().parents[1] / "council" / "web" / "static"
CONDS = ["бюджет не более 50 000 ₽", "  - только с гарантией 2 года", "Бюджет не более 50 000 ₽"]


def make_cfg(**over):
    data = {"chair": "a", "members": [{"name": n, "model": f"m/{n}"} for n in "abcd"], "json_retries": 1,
            "chair_proposes": True}
    data.update(over)
    return CouncilConfig.model_validate(data)


def run(coro):
    return asyncio.run(coro)


class Seen(MockClient):
    """Демо-клиент, который запоминает, что ушло моделям."""

    def __init__(self):
        super().__init__(delay=0)
        self.seen: list[tuple[str, str]] = []

    async def complete(self, model, messages, **kw):
        self.seen.append(((kw.get("meta") or {}).get("stage", ""), "\n".join(m["content"] for m in messages
                                                                              if isinstance(m["content"], str))))
        return await super().complete(model, messages, **kw)


# ------------------------------------------------------------------ условия с формы


def test_conditions_are_cleaned_one_per_line():
    assert clean_conditions(CONDS) == ["бюджет не более 50 000 ₽", "только с гарантией 2 года"]
    assert clean_conditions(["1) первое\n2. второе", "", "• третье"]) == ["первое", "второе", "третье"]
    assert clean_conditions(None) == [] and len(clean_conditions([f"условие {i}" for i in range(50)])) == 30


def test_user_conditions_go_first_verbatim_and_replace_the_chairs_copy():
    reqs, kinds = merge_user_conditions(["Ответ на русском", "Бюджет не более 50 000 ₽"], ["format", "condition"],
                                        ["бюджет не более 50 000 ₽", "только с гарантией"])
    assert reqs == ["бюджет не более 50 000 ₽", "только с гарантией", "Ответ на русском"]
    assert kinds == ["condition", "condition", "format"]


@pytest.mark.parametrize("mode", ["debate", "quick", "creative", "research"])
def test_every_mode_keeps_the_users_conditions(mode):
    evs = []
    c = Seen()
    res = run(Council(make_cfg(), c, seed=1, on_event=lambda e, **d: evs.append((e, d)))
              .run("Какой ноутбук купить для работы?", mode=mode, conditions=CONDS))
    want = ["бюджет не более 50 000 ₽", "только с гарантией 2 года"]
    assert res.user_conditions == want and res.requirements[:2] == want
    assert next(d for e, d in evs if e == "framing")["user_conditions"] == want
    authors = [t for st, t in c.seen if st == "proposal"]
    assert authors and all("только с гарантией 2 года" in t for t in authors)  # до каждого автора — дословно
    d = res.to_dict()
    assert d["user_conditions"] == want
    from council.web.app import events_from_result
    assert next(e for e in events_from_result(d, "s1") if e["type"] == "framing")["user_conditions"] == want


def test_conditions_get_their_own_status_per_variant():
    d = run(Council(make_cfg(), MockClient(delay=0), seed=1).run("Какой ноутбук купить?", conditions=CONDS)).to_dict()
    items = d["conditions"]["items"]
    assert [i["text"] for i in items[:2]] == ["бюджет не более 50 000 ₽", "только с гарантией 2 года"]
    assert items[0]["id"] == "R1" and items[1]["id"] == "R2"


def test_report_marks_your_conditions():
    from council.reports.view import View
    from council.reports import samples
    d = samples.full_debate()
    d = {**d, "requirements": ["бюджет не более 50 000 ₽", *d.get("requirements", [])],
         "requirement_kinds": ["condition", *d.get("requirement_kinds", [])],
         "user_conditions": ["бюджет не более 50 000 ₽"]}
    assert View(d).requirement_items[0] == "бюджет не более 50 000 ₽ — ваше условие"


def test_selection_frame_cannot_drop_user_conditions():
    from council import selection as S
    p = S.frame_prompt("Найти заводы", None, None, [], "auto", 8, conditions=["производство в Китае"])
    assert "Mandatory conditions set by the user" in p and "- производство в Китае" in p
    f = S.SelectionFrame(object_kind="завод", inclusion=["Производит БАД", "Производство в  китае"],
                         attributes=[{"name": "Мощность", "kind": "number"}])
    kept = S.keep_user_conditions(f, ["производство в Китае"])
    assert kept.inclusion == ["производство в Китае", "Производит БАД"]  # первым и дословно, без дубля
    assert S.keep_user_conditions(f, []).inclusion == f.inclusion


def test_selection_session_passes_conditions_and_area_to_the_search():
    c = Seen()
    res = run(Council(make_cfg(), c, seed=1).run("Найти контрактных производителей БАД", mode="selection",
                                                 conditions=["производство в Китае"], search_area="Китай, выставки"))
    frame = next(t for st, t in c.seen if st == "frame")
    assert "производство в Китае" in frame and "Китай, выставки" in frame  # «где искать» — в контексте задания
    disc = [t for st, t in c.seen if st == "discover"]
    assert disc and all("Search area set by the user (search within it first): Китай, выставки" in t for t in disc)
    assert res.selection["frame"]["inclusion"][0] == "производство в Китае"
    assert res.requirements == ["производство в Китае"] and res.user_conditions == ["производство в Китае"]


def test_search_area_goes_into_the_context_of_every_mode():
    c = Seen()
    run(Council(make_cfg(), c, seed=1).run("Какие цены на рынке?", mode="quick", search_area="  Россия,   маркетплейсы "))
    props = [t for st, t in c.seen if st == "proposal"]
    assert props and all(f"{AREA_LINE}: Россия, маркетплейсы" in t for t in props)


def test_cli_has_condition_and_search_area():
    src = (Path(__file__).resolve().parents[1] / "council" / "cli.py").read_text(encoding="utf-8")
    assert '"--condition", action="append"' in src and '"--search-area"' in src
    assert 'conditions=getattr(args, "condition", None)' in src and 'search_area=getattr(args, "search_area", "")' in src


# ------------------------------------------------------------------ «что поняла программа»


def test_preview_finds_table_objects_and_condition_like_phrases():
    from council.preview import condition_hints, understood
    q = ("Какой ноутбук купить? Бюджет до 80 000 ₽. Только с гарантией. Хочу лёгкий.\n"
         "| № | Модель |\n|---|---|\n| 1 | Lenovo X1 |\n| 2 | MacBook Air |\n| 3 | Dell XPS |")
    u = understood(q, "Вес не более 1,5 кг", ["только с гарантией"], [], mode="debate", search_area=" Китай ")
    assert u["objects"] == ["Lenovo X1", "MacBook Air", "Dell XPS"] and u["objects_total"] == 3
    assert u["conditions"] == ["только с гарантией"] and u["search_area"] == "Китай"
    assert "Бюджет до 80 000 ₽" in u["hints"] and "Вес не более 1,5 кг" in u["hints"]
    assert not any("гарантией" in h for h in u["hints"])  # уже ваше условие — не подсказываем
    assert "Хочу лёгкий" not in u["hints"]
    assert condition_hints("Расскажи про историю Рима") == []
    assert understood(q, None, [], [], mode="evaluate")["hints"] == []


# ------------------------------------------------------------------ сайт: запрос, паспорт, оценка, настройки


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    cfg = {"chair": "a", "runs_dir": str(tmp_path / "runs"),
           "members": [{"name": n, "model": f"m/{n}"} for n in "abc"]}
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    with TestClient(create_app_(path)) as c:
        c.runs = Path(cfg["runs_dir"])
        yield c


def create_app_(path):
    from council.web.app import create_app
    return create_app(path, mock_delay=0)


def read_events(client, sid):
    out = []
    with client.stream("GET", f"/api/sessions/{sid}/events") as r:
        for line in r.iter_lines():
            if line.startswith("data: "):
                out.append(json.loads(line[6:]))
    return out


def test_web_session_keeps_conditions_and_area_in_the_request(client):
    sid = client.post("/api/sessions", json={"question": "Какой ноутбук купить?", "mock": True, "mode": "quick",
                                             "conditions": ["- вес до 1,5 кг", "вес до 1,5 кг", "без Windows Home"],
                                             "search_area": "Россия"}).json()["id"]
    evs = read_events(client, sid)
    fr = next(e for e in evs if e["type"] == "framing")
    assert fr["user_conditions"] == ["вес до 1,5 кг", "без Windows Home"]
    req = client.get(f"/api/sessions/{sid}/request").json()
    assert req["conditions"] == ["вес до 1,5 кг", "без Windows Home"] and req["search_area"] == "Россия"
    data = json.loads((client.runs / f"{sid}.json").read_text(encoding="utf-8"))
    assert data["user_conditions"] == ["вес до 1,5 кг", "без Windows Home"]


def test_checkpoint_passes_conditions_to_the_run(tmp_path):
    from council.checkpoint import Checkpoint
    cp = Checkpoint.create(tmp_path, "s1", cfg=make_cfg(), question="Вопрос?", mode="debate", rounds=1, criteria=None,
                           options=None, context=None, attachments=[], history=[], followup_of="", vision={},
                           request={}, origin="web", conditions=["до 5 кг"], search_area="Китай")
    args = Checkpoint.load(tmp_path, "s1").run_args()
    assert args["conditions"] == ["до 5 кг"] and args["search_area"] == "Китай"
    import inspect
    assert {"conditions", "search_area"} <= set(inspect.signature(Council.run).parameters)
    assert cp.spec["conditions"] == ["до 5 кг"]


def test_finalists_handoff_keeps_conditions():
    src = (Path(__file__).resolve().parents[1] / "council" / "web" / "app.py").read_text(encoding="utf-8")
    fields = re.search(r"HANDOFF_FIELDS = \(([^)]*)\)", src).group(1)
    assert '"conditions"' in fields and '"search_area"' in fields


def test_estimate_returns_what_the_program_understood(client):
    e = client.post("/api/estimate", json={"question": "Сравни:\n| № | Модель |\n|---|---|\n| 1 | Альфа |\n| 2 | Бета |\n"
                                                       "Строго не дороже 100 000 ₽.", "mock": True,
                                           "conditions": ["гарантия 2 года"], "members": ["a", "b"]}).json()
    u = e["understood"]
    assert u["objects"] == ["Альфа", "Бета"] and u["conditions"] == ["гарантия 2 года"]
    assert any("не дороже 100 000" in h for h in u["hints"])


def test_config_tells_the_form_the_selection_method(client):
    assert client.get("/api/config").json()["selection"] == {"method": CouncilConfig.model_fields["selection"]
                                                             .default_factory().method}


def test_settings_have_recommended_values_without_own_members(client):
    r = client.get("/api/settings").json()
    d = r["defaults"]
    assert d and "members" not in d and "branding" not in d
    assert d["research"]["arbitration"] is True and d["max_cost_usd"] == CouncilConfig.model_fields["max_cost_usd"].default


# ------------------------------------------------------------------ каждое поле формы — там, где действует


def field_modes() -> dict[str, list[str]]:
    js = (STATIC / "app.js").read_text(encoding="utf-8")
    body = re.search(r"const FIELD_MODES = \{(.*?)\n\};", js, re.S).group(1)
    return {k: re.findall(r'"(\w+)"', v) for k, v in re.findall(r"(\w+): \[([^\]]*)\]", body)}


def modes_calling(fn: str) -> set[str]:
    root = Path(__file__).resolve().parents[1] / "council" / "modes"
    return {p.stem for p in root.glob("*.py") if fn in p.read_text(encoding="utf-8")}


def test_field_map_matches_the_branch_that_runs():
    fm = field_modes()
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    for fid in fm:
        assert f'id="{fid}"' in html, fid  # у каждого поля карты есть элемент на форме
    assert set(fm["factCheckRow"]) == modes_calling("common.fact_check(")  # проверка фактов — только где вызывается
    assert set(fm["roundsField"]) == {"debate"} and set(fm["optionsField"]) == {"evaluate"}
    assert set(fm["selectionField"]) == {"selection"} and set(fm["depthField"]) == {"research"}
    # «Отбор»: ищет своя модель поиска, вариантов и критики нет — поиск у участников и адвокат дьявола не действуют
    for fid in ("webField", "devilField", "freshField", "compactRow", "chairProposesRow"):
        assert "selection" not in fm[fid], fid
    assert "evaluate" not in fm["webField"] and "evaluate" not in fm["chairProposesRow"]
    # «Компактные варианты» — не в «Креативе» (12–20 идей) и не в исследовании (своя длина варианта)
    assert set(fm["compactRow"]) == {"debate", "quick"}
    js = (STATIC / "app.js").read_text(encoding="utf-8")
    for key, fid in (("rounds", "roundsField"), ("compact", "compactRow"), ("chair_proposes", "chairProposesRow"),
                     ("fact_check", "factCheckRow"), ("devil_advocate", "devilField")):
        assert re.search(rf'{key}: fieldOn\("{fid}"\)', js), key  # скрытое поле не уходит в запрос


def test_dossier_form_hides_table_stages():
    sel = (STATIC / "selection.js").read_text(encoding="utf-8")
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    for fid in ("selTableRow", "selExpertsField", "selRevShortRow", "selDossierNote"):
        assert f'id="{fid}"' in html and fid in sel
    assert 'if (dossier) return out;' in sel  # первая группа, «проверять подробно» и эксперты не уходят в запрос
    # движок: досье уходит из «Отбора» до отсева — эти поля в нём действительно ничего не меняют
    src = (Path(__file__).resolve().parents[1] / "council" / "modes" / "selection.py").read_text(encoding="utf-8")
    body = src[src.index("async def run_dossier"):]
    nxt = re.search(r"\n(?:async )?def ", body[10:])
    body = body[:10 + nxt.start()] if nxt else body
    assert not re.search(r"\bsc\.(top_n|experts|shortlist)\b|selection\.(top_n|experts|shortlist)\b", body)
    assert "shortlist" not in re.findall(r'gate\(c, "(\w+)"', body)  # остановки на коротком списке нет


# ------------------------------------------------------------------ настройки: ни одна не потеряна


def test_settings_sections_all_have_a_tab_and_selectors_exist():
    js = (STATIC / "settings.js").read_text(encoding="utf-8")
    facts = js[js.index('} else if (src === "facts") {'):js.index('} else if (src === "brand") {')]
    titles = re.findall(r"<h2[^>]*>([^<]+)</h2>", facts)
    tabs = re.search(r"const SET_TABS = \{(.*?)\n\};", js, re.S).group(1)
    for t in titles:
        assert f'"{t}"' in tabs, t  # каждый раздел общего шаблона виден на какой-то вкладке
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    for tab in re.findall(r"^\s*(\w+): \{ src:", tabs, re.M):
        assert f'data-tab="{tab}"' in html, tab
    tpl = js[:js.index("этап Е: разделы")]  # шаблоны полей — до кода раскладки
    basic = re.search(r"const SET_BASIC = \[(.*?)\];", js, re.S).group(1)
    deps = re.search(r"const SET_DEPS = \[(.*?)\n\];", js, re.S).group(1)
    for q in re.findall(r"'(\[data-[a-z]+=\"[a-z_]+\"\])'", basic + deps):
        attr, key = re.match(r'\[data-([a-z]+)="([a-z_]+)"\]', q).groups()
        assert re.search(rf'data-{attr}="{key}"|"{key}"', tpl), q  # селектор указывает на настоящее поле
    for q in re.findall(r'"#(\w+)"', basic):
        assert re.search(rf'id="{q}"|\["{q}"|sel\("{q}"', tpl), q
