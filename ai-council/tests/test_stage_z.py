"""Этап З (повторный аудит 13.12, третья очередь): журнал прогона — версия программы, настройки без секретов,
отпечаток входов, фактическая модель, этап, длительность, ошибки, оплаченные попытки, причина остановки; при
повторе — только совместимые ответы; смена весов «Отбора» не повторяет поиск в интернете."""
import asyncio
import io
import json
import random
import zipfile

import pytest

from council import runlog
from council import selection as S
from council.attachments import load_attachment, save_files
from council.checkpoint import Checkpoint, Journal
from council.mock import MockClient, mock_pages
from council.modes import selection as M
from council.session import BudgetExceeded, Council
from tests.test_council import make_cfg

Q = "Какой язык выбрать для бэкенда?"


class Counting(MockClient):
    """Демо-клиент, который считает обращения к моделям: (этап, был ли поиск в интернете)."""

    def __init__(self, jitter: float = 0.0, seed: int = 0):
        super().__init__(delay=0)
        self.seen: list[tuple[str, bool]] = []
        self.jitter = jitter
        self.rnd = random.Random(seed)

    async def complete(self, model, messages, **kw):
        self.seen.append(((kw.get("meta") or {}).get("stage", ""), bool(kw.get("web_search"))))
        if self.jitter:  # ответы приходят вразнобой — как у настоящих моделей
            await asyncio.sleep(self.rnd.random() * self.jitter)
        return await super().complete(model, messages, **kw)


def _doc(text: str, name: str = "zadanie.txt"):
    return load_attachment(text.encode("utf-8"), name, name)


def _council(journal=None, client=None, **over):
    # зерно перемешивания — как у настоящего продолжения (оно хранится в состоянии заседания)
    return Council(make_cfg(**over), client or Counting(), journal=journal, seed=7)


# ------------------------------------------------------------------------------------------------ журнал прогона

def test_run_log_in_result_and_transcript():
    c = _council()
    r = asyncio.run(c.run(Q, attachments=[_doc("Нагрузка 10 000 запросов в секунду.")]))
    run = r.to_dict()["run"]
    assert run["program"]["version"] and run["settings_hash"] and run["inputs"]["all"]
    assert run["inputs"]["files"][0]["name"] == "zadanie.txt" and run["inputs"]["files"][0]["sha"]
    assert run["finish"]["reason"] == "done" and run["input_changes"] == [] and len(run["runs"]) == 1
    st = {s["stage"]: s for s in run["stages"]}
    assert {"framing", "proposal", "vote", "verdict"} <= set(st)
    assert st["proposal"]["models"] == ["m/a", "m/b", "m/c", "m/d"] and st["proposal"]["paid"] == 4
    assert run["totals"]["attempts"] == len(r.transcript) and run["totals"]["errors"] == 0
    e = r.transcript[0]  # каждое обращение: фактическая модель, длительность, отпечаток запроса
    assert {"model", "requested", "duration_s", "input", "stage", "cost"} <= set(e) and len(e["input"]) == 16
    text = runlog.text(run)
    assert "Журнал прогона" in text and "Итог: заседание завершено" in text and "proposal: 4 · 4 · 0 · 4" in text


def test_settings_snapshot_has_no_secrets():
    snap = runlog.settings({"api_key": "sk-or-v1-0123456789abcdef", "telegram": {"token": "123456789:" + "A" * 30},
                            "note": "ключ sk-or-v1-abcdefabcdefabcdef в тексте", "max_tokens": 100,
                            "key_reserve": True, "auth_header": "Bearer abcdefghijkl"})
    raw = json.dumps(snap, ensure_ascii=False)
    assert "0123456789abcdef" not in raw and "AAAA" not in raw and "abcdefabcdef" not in raw
    assert "abcdefghijkl" not in raw
    assert snap["max_tokens"] == 100 and snap["key_reserve"] is True  # «токены» как число — не секрет
    real = runlog.settings(make_cfg())
    assert real["members"][0]["model"] == "m/a"  # настройки заседания — полностью, кроме секретов


def test_program_version_from_service_file_or_git(tmp_path):
    (tmp_path / "control").mkdir()
    (tmp_path / "control" / "version.json").write_text(json.dumps(
        {"commit": "c" * 40, "label": "2026.12.14 · ccccccc", "source": "stable"}), encoding="utf-8")
    p = runlog.program(tmp_path)
    assert p["commit"] == "c" * 40 and runlog.program_label(p) == "2026.12.14 · ccccccc"
    bare = runlog.program(tmp_path / "nowhere")
    assert bare["version"] and runlog.program_label(bare)


def test_stop_reason_recorded_and_kept_after_resume(tmp_path):
    jp = tmp_path / "journal.jsonl"
    c = _council(Journal(jp), max_cost_usd=0.006)
    with pytest.raises(BudgetExceeded):
        asyncio.run(c.run(Q))
    j = Journal(jp)
    assert j.stops and j.stops[-1]["reason"] == "budget" and j.stops[-1]["stage"]
    assert j.stops[-1]["text"] == "достигнут лимит бюджета заседания" and j.stops[-1]["spent"] > 0
    assert c.run_log(stopped=True)["finish"]["reason"] == "budget"
    c2 = _council(j, max_cost_usd=1.0)  # продолжение с большим бюджетом
    r = asyncio.run(c2.run(Q))
    run = r.run
    assert [s["reason"] for s in run["stops"]] == ["budget"] and run["finish"]["reason"] == "done"
    assert len(run["runs"]) == 2 and "max_cost_usd" in run["runs"][1]["settings_changed"]
    assert c2.replayed > 0  # оплаченное до паузы — из журнала
    assert "достигнут лимит бюджета заседания" in runlog.text(run)


def test_failed_record_and_diagnostics_have_run_log(tmp_path):
    from council.diagnostics import bundle, save_failed
    runs = tmp_path / "runs"
    jp = runs / "paused" / "s1" / "journal.jsonl"
    jp.parent.mkdir(parents=True)
    c = _council(Journal(jp), max_cost_usd=0.006)
    with pytest.raises(BudgetExceeded):
        asyncio.run(c.run(Q))
    z = zipfile.ZipFile(io.BytesIO(bundle(runs, stem="s1")))
    txt = z.read("session/run.txt").decode("utf-8")  # заседание на паузе: из его журнала
    assert "Журнал прогона" in txt and "достигнут лимит бюджета заседания" in txt and "Этапы" in txt
    save_failed(runs, "s1", question=Q, status="error", error="x", transcript=c.transcript, run=c.run_log(stopped=True))
    data = json.loads((runs / "failed" / "s1.json").read_text(encoding="utf-8"))
    assert data["run"]["finish"]["reason"] == "budget" and data["run"]["inputs"]["all"]


# ------------------------------------------------------------------------------------------------ совместимость

def test_changed_file_answers_are_not_reused(tmp_path, monkeypatch):
    jp = tmp_path / "journal.jsonl"
    asyncio.run(_council(Journal(jp)).run(Q, attachments=[_doc("Нагрузка 10 000 запросов в секунду.")]))
    # тот же файл — всё из сохранённого, моделям не платим
    cl = Counting()
    c = _council(Journal(jp), cl)
    asyncio.run(c.run(Q, attachments=[_doc("Нагрузка 10 000 запросов в секунду.")]))
    assert cl.seen == [] and c.input_changes == []
    # программа обновилась (тексты запросов другие), данные те же — ответы по номеру обращения годятся
    from council import prompts
    orig = prompts.system
    monkeypatch.setattr(prompts, "system", lambda *a, **k: orig(*a, **k) + "\n(новая версия)")
    cl = Counting()
    asyncio.run(_council(Journal(jp), cl).run(Q, attachments=[_doc("Нагрузка 10 000 запросов в секунду.")]))
    assert cl.seen == []
    # файл задания изменился — прежние ответы не подставляются: спрашиваем заново
    events: list[tuple[str, dict]] = []
    cl = Counting()
    c = Council(make_cfg(), cl, journal=Journal(jp), seed=7, on_event=lambda ev, **d: events.append((ev, d)))
    r = asyncio.run(c.run(Q, attachments=[_doc("Нагрузка 50 запросов в секунду.")]))
    assert c.input_changes == ["файл «zadanie.txt» изменён"] and c.replayed == 0 and len(cl.seen) == 18
    assert len(r.transcript) == 36  # прежние оплаченные ответы остаются в счёте и стенограмме, но не подставляются
    assert {s for s, _ in cl.seen} >= {"framing", "proposal", "vote", "verdict"}
    assert any(ev == "warning" and "файл «zadanie.txt» изменён" in d.get("text", "") for ev, d in events)
    assert r.run["input_changes"] == ["файл «zadanie.txt» изменён"]
    # и при следующем продолжении старые ответы не возвращаются: годятся только полученные на новом файле
    cl = Counting()
    c = _council(Journal(jp), cl)
    asyncio.run(c.run(Q, attachments=[_doc("Нагрузка 50 запросов в секунду.")]))
    assert cl.seen == [] and c.input_changes == []


def test_changes_are_described_for_people():
    a = runlog.inputs("Задача", context="данные", attachments=[_doc("один")])
    assert runlog.changes(a, runlog.inputs("Задача", context="данные", attachments=[_doc("один")])) == []
    b = runlog.inputs("Задача 2", context="другие", conditions=["цена до 10"], attachments=[_doc("два", "b.txt")])
    assert runlog.changes(a, b) == ["изменилось задание", "изменились исходные данные",
                                    "изменились обязательные условия", "нет файла «zadanie.txt»", "новый файл «b.txt»"]
    old = runlog.inputs_from_meta([{"name": "zadanie.txt", "size": len("один".encode())}])  # старая запись: только имена и размеры
    assert runlog.changes(old, a) == [] and runlog.changes(old, runlog.inputs("Задача")) == ["нет файла «zadanie.txt»"]
    assert runlog.changes(runlog.inputs_from_meta([{"name": "zadanie.txt", "size": 1}]), a) == ["файл «zadanie.txt» изменён"]
    assert runlog.changes(None, a) == []  # сравнить не с чем (заседание до этапа З) — как раньше


def _archive(tmp_path, keep_run: bool, keep_files: bool):
    runs = tmp_path / "runs"
    runs.mkdir()
    atts = [_doc("Нагрузка 10 000 запросов в секунду.")]
    r = asyncio.run(Council(make_cfg(), Counting(), session_id="s1").run(Q, attachments=atts))
    data = r.to_dict()
    data["request"] = {"mode": "debate", "rounds": 1}
    if not keep_run:  # запись до этапа З
        data.pop("run")
    if keep_files:
        save_files(atts, runs / "s1.files")
    return runs, data


def test_redo_from_archive_reuses_only_compatible(tmp_path):
    runs, data = _archive(tmp_path, keep_run=True, keep_files=True)
    cp = Checkpoint.from_archive(runs, "s1", data, make_cfg(), budget=5, vision={})
    cl = Counting()
    c = Council(cp.config(), cl, journal=Journal(cp.journal_path), seed=cp.spec["seed"], labels=cp.spec.get("labels"))
    r = asyncio.run(c.run(data["question"], attachments=cp.attachments(), **cp.run_args()))
    assert cl.seen == [] and c.input_changes == []  # «Доделать» без изменений ничего не оплачивает
    assert r.run["runs"][0]["from"] == "archive" and len(r.run["runs"]) == 2


def test_redo_old_archive_without_files_asks_again(tmp_path):
    runs, data = _archive(tmp_path, keep_run=False, keep_files=False)
    cp = Checkpoint.from_archive(runs, "s1", data, make_cfg(), budget=5, vision={})
    cl = Counting()
    c = Council(cp.config(), cl, journal=Journal(cp.journal_path), seed=cp.spec["seed"], labels=cp.spec.get("labels"))
    asyncio.run(c.run(data["question"], attachments=cp.attachments(), **cp.run_args()))
    # файла задания больше нет — ответы, данные на нём, не подставляются
    assert c.input_changes == ["нет файла «zadanie.txt»"] and len(cl.seen) > 0


# ------------------------------------------------------------------------------------------------ веса «Отбора»

def _sel(tmp_path, method: str, journal, weights, client):
    cfg = make_cfg().model_copy(update={"mode": "selection", "runs_dir": str(tmp_path / "runs")})
    cfg.selection.start = "find"
    cfg.selection.method = method
    cfg.selection.review = ["frame"]
    c = Council(cfg, client, link_checker=mock_pages, journal=journal)
    c.review_enabled = True
    c.review_decisions = {"frame": {"weights": weights}}
    return c, asyncio.run(c.run("Найти контрактных производителей софтгелей", mode="selection"))


@pytest.mark.parametrize("method", ["dossier", "table"])
def test_weight_change_does_not_repeat_web_search(tmp_path, method):
    """Пауза → «Вернуться: остановка «рамка» — поправить признаки и веса» → другие веса → продолжить: поиск
    в интернете не повторяется (ни кандидатов, ни отсева, ни источников, ни досье). Заново — только то, что от весов
    зависит по смыслу: вывод председателя и споры по ячейкам, ставшим значимыми. Реестр рынка уже пополнен прежним
    заседанием с тем же заданием — его записи тоже не должны менять запросы."""
    _sel(tmp_path, method, Journal(None), {}, Counting())  # прежнее заседание: реестр рынка не пуст
    jp = tmp_path / "journal.jsonl"
    _, r1 = _sel(tmp_path, method, Journal(jp), {}, Counting())
    plan = M.REWIND["frame_gate"]
    Journal(jp).rewind(plan["forget"], plan["strict"])
    cl = Counting()
    _, r2 = _sel(tmp_path, method, Journal(jp), {"A1": 6, "A2": 0, "A3": 9, "A5": 10}, cl)
    assert not [s for s, web in cl.seen if web], cl.seen
    assert {s for s, _ in cl.seen} <= {"conclusion", "dispute", "verdict"}
    assert r2.selection["attributes"][1]["weight"] == 0 and r2.selection["attributes"][4]["weight"] == 10
    if method == "table":  # веса подействовали: ранг пересчитан
        assert [x["object"] for x in r2.selection["ranking"]] != [x["object"] for x in r1.selection["ranking"]]


def test_search_order_does_not_depend_on_who_answers_first(tmp_path):
    """Находки поиска складываются по плану, а не по порядку ответов: иначе при продолжении (ответы из журнала
    приходят сразу) у компаний получались другие названия и запросы расходились с сохранёнными."""
    out = []
    for seed in (1, 2):
        cfg = make_cfg().model_copy(update={"mode": "selection", "runs_dir": str(tmp_path / f"runs{seed}")})
        cfg.selection.start = "find"
        cfg.selection.method = "table"
        c = Council(cfg, Counting(jitter=0.02, seed=seed), link_checker=mock_pages)
        r = asyncio.run(c.run("Найти контрактных производителей софтгелей", mode="selection"))
        out.append([(o["name"], o.get("names")) for o in r.selection["objects"]])
    assert out[0] == out[1]


def test_web_search_prompts_do_not_depend_on_weights():
    attrs = [S.Attribute(id="A1", name="Мощность", kind="number", weight=5, screen=True, knockout="нет фабрики"),
             S.Attribute(id="A2", name="Цена", kind="number", weight=0)]
    f1 = S.SelectionFrame(refined_question="Заводы", object_kind="завод", attributes=attrs)
    f2 = f1.model_copy(update={"attributes": [a.model_copy(update={"weight": w}) for a, w in zip(attrs, (1, 9))]})
    objs = [{"id": "O1", "name": "Acme", "names": ["Acme", "艾克美"], "website": "https://acme.example", "location": ""}]
    for build in (lambda f: S.dossier_prompt(f, objs), lambda f: S.discover_prompt(f, "реестры", 5),
                  lambda f: S.screen_prompt(f, [a for a in f.attributes if a.screen], objs),
                  lambda f: S.sources_prompt(f, objs[0], f.attributes, 4), lambda f: S.list_sources_prompt(f, 3)):
        assert build(f1) == build(f2)


def test_rerank_uses_no_models():
    from tests.test_selection import _council as table_council
    c = table_council("find")
    r = asyncio.run(c.run("Найти контрактных производителей софтгелей", mode="selection"))
    sel = r.selection
    ids = [a["id"] for a in sel["attributes"] if a["kind"] in ("number", "bool", "list", "date")]
    out = M.rerank(sel, {ids[0]: 10, **{i: 0 for i in ids[1:]}})  # без совета и клиента — только расчёт
    assert out["weights"][ids[0]] == 10 and out["ranking"]
