"""«Отбор» по досье: досье одним поиском на компанию, группы «подходят / под вопросом / нет», проверка ссылок,
отчёт, Excel, советник по режиму и передача финалистов в «Дебаты»."""
import asyncio

from council import selection as S
from council.mock import MockClient, mock_pages
from council.modes import selection as M
from council.session import Council
from tests.test_council import make_cfg


def _council(start="find", **sel):
    cfg = make_cfg().model_copy(update={"mode": "selection"})
    cfg.selection.start = start
    for k, v in sel.items():
        setattr(cfg.selection, k, v)
    return Council(cfg, MockClient(delay=0), link_checker=mock_pages)


def test_dossier_is_default_and_groups_by_fit():
    c = _council()
    assert c.cfg.selection.method == "dossier"
    r = asyncio.run(c.run("Найти контрактных производителей софтгелей", mode="selection"))
    sel = r.selection
    assert sel["method"] == "dossier" and sel["table"] == {} and sel["ranking"] == []
    names = {o["id"]: o["name"].split(" / ")[0] for o in sel["objects"]}
    g = {k: {names[i] for i in v} for k, v in sel["groups"].items()}
    assert g["unfit"] == {"Demo Plant 8"}                      # перепродавец
    assert "Demo Plant 5" in g["maybe"] and "Demo Plant 1" in g["fit"]  # «частично» — под вопросом
    assert sel["dossier_stats"]["dead"] == 0 and sel["dossier_stats"]["checked"] == len(g["fit"])
    stages = {x["stage"] for x in r.transcript}
    assert "dossier" in stages and not stages & {"screen", "expert", "fill", "dispute", "sources"}
    md = r.verdict.final_answer
    assert "### Подходят (" in md and "### Не подходят (1)" in md and "Обсудить финалистов советом" in md


def test_dossier_dead_links_and_memory_go_to_maybe():
    e = {"id": "O1", "name": "Acme Co", "dossier": {"fit": "yes", "memory": True}}
    assert M.dossier_group(e) == "maybe"
    e = {"id": "O1", "name": "Acme Co", "dossier": {"fit": "yes"}, "link": "dead"}
    assert M.dossier_group(e) == "maybe"
    assert M.dossier_group({"id": "O1", "name": "X", "seed": True, "dossier": {"fit": "no"}}) == "maybe"  # ваш список
    assert M.dossier_group({"id": "O1", "name": "X", "dossier": {"fit": "no"}}) == "unfit"

    c = _council()
    ents = [{"id": "O1", "name": "Demo Plant 3", "dossier": {"fit": "yes", "sources": ["https://plant3.example.com/about"]}},
            {"id": "O2", "name": "Ghost Ltd", "dossier": {"fit": "yes", "sources": ["https://ghost.invalid/x"]}},
            {"id": "O3", "name": "Other Name", "dossier": {"fit": "yes", "sources": ["https://plant4.example.com/about"]}}]
    n = asyncio.run(M.check_dossier_links(c, ents))
    assert n == {"checked": 3, "dead": 1, "no_name": 1}
    assert [e["link"] for e in ents] == ["ok", "dead", "no_name"]


def test_dossier_schema_is_forgiving():
    d = S.Dossiers.model_validate({"companies": [{"n": "2.", "name": "A", "fit": "Да", "memory": "true",
                                                  "sources": [{"url": "https://a.com"}, "javascript:x", "https://a.com"]}]})
    it = d.items[0]
    assert it.n == 2 and it.fit == "yes" and it.memory and it.sources == ["https://a.com"]
    assert S.Dossier.model_validate({"fit": "likely"}).fit == "partly"
    assert S.Dossier.model_validate({"fit": "??"}).fit == "unknown"


def test_dossier_check_mode_keeps_your_list_and_estimate():
    c = _council("check")
    r = asyncio.run(c.run("Проверить заводы:\n| 1 | Demo Plant 2 |\n| 2 | Demo Plant 8 |\n| 3 | Demo Plant 5 |",
                          mode="selection"))
    g = r.selection["groups"]
    assert not g["unfit"] and len(g["fit"]) + len(g["maybe"]) == 3  # ваш список не выбрасывается

    from council.estimate import Price, estimate_selection
    cfg = make_cfg()
    pricing = {m.model: Price(prompt=1e-6, completion=2e-6) for m in cfg.active_members}
    pricing["perplexity/sonar-pro"] = Price(prompt=3e-6, completion=1.5e-5, request=0.006)
    est = estimate_selection(cfg, pricing, objects=0)
    names = [m.name for m in est.members]
    assert "досье" in names and "поиск сайтов" not in names
    cfg.selection.method = "table"
    assert "досье" not in [m.name for m in estimate_selection(cfg, pricing, objects=0).members]


def test_dossier_reports_xlsx_and_finalists():
    from io import BytesIO

    from openpyxl import load_workbook

    from council.reports.view import View
    from council.reports.xlsx import selection_xlsx

    c = _council()
    r = asyncio.run(c.run("Найти контрактных производителей софтгелей", mode="selection"))
    d = r.to_dict()
    v = View(d)
    f = v.selection_facts
    assert f["k_first"] == "Итог" and f["first"].startswith("подходят ")
    wb = load_workbook(BytesIO(selection_xlsx(d)))
    ws = wb["Досье"]
    groups = [row[0].value for row in ws.iter_rows(min_row=2)]
    assert groups.count("Не подходят") == 1 and "Подходят" in groups
    txt = S.finalists_text(r.selection)
    assert "## Подходят" in txt and "Demo Plant 8" not in txt  # не подходящие — только если выбраны вручную


def test_advisor_explains_when_selection_then_debate():
    from council.advisor import MODE_ROLES
    assert "Обсудить финалистов" in MODE_ROLES["selection"] and "Подробное обсуждение" in MODE_ROLES["selection"]
