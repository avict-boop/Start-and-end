"""Этап Д2 (повторный аудит 13.12): охват «Исследования» — разбиение сверяется с исходными строками таблицы задания
(R13a), противоречия сводки ищутся во всех частях, группами по предмету (R13b), охват объектов считается по
отличительным словам и только по действительно проверенному (R05, R20), при нехватке лимита проверку получает каждый
объект (R06), лимит сводки тратится на новое, а не на проверенное в частях (R18)."""
from __future__ import annotations

import asyncio
import json
import re

import pytest

from council import research as R
from council import series as SR
from council import splitter as SP
from council.client import ProviderError
from council.config import CouncilConfig
from council.mock import MockClient
from council.modes import research as MR
from council.reports.view import View
from council.session import Council
from tests.test_council import make_cfg


def run(coro):
    return asyncio.run(coro)


def table(names):
    return "Проверь каждую компанию:\n" + "\n".join(f"| {i} | {n} |" for i, n in enumerate(names, 1))


def prop(label, *texts):
    return R.number_claims(label, R.ResearchProposal(title=label, summary="Проверка",
                                                     claims=[dict(text=t) for t in texts]))


def ledger_row(text, status="confirmed", **extra):
    return {"claims": [{"id": "A-C1", "text": text, "status": status, **extra}], "evidence": []}


# --- R13a: разбиение не теряет строк таблицы задания ---

def test_split_keeps_every_row_of_the_task_table():
    plan = run(SP.plan(table([f"Завод {i}" for i in range(1, 251)]), None, None))
    assert len(plan["objects"]) == 250 and plan["checks"]["ok"]  # раньше — 200, и проверка писала «всё распределено»
    assert plan["checks"]["lost_rows"] == 0 and plan["checks"]["source_rows"] == 250
    assert sum(len(p["objects"]) for p in plan["parts"]) == 250


def test_split_over_the_series_limit_names_what_did_not_fit():
    plan = run(SP.plan(table([f"Завод {i}" for i in range(1, 321)]), None, None))
    ch = plan["checks"]
    assert len(plan["objects"]) == SP.MAX_OBJECTS == 300
    assert not ch["ok"] and ch["over_limit"] == 20 and ch["lost_rows"] == 20  # не «в порядке» — 20 строк вне серии
    assert ch["over_examples"][0] == "Завод 301" and "Завод 320" in ch["lost_examples"]
    assert any("две серии" in n and "Завод 301" in n for n in plan["notes"])


class Splitter:
    """Модель разбиения: перечисляет объекты задания сама (как велено), проверка полноты ничего не добавляет."""

    def __init__(self, objects):
        self.objects, self.calls = objects, 0

    async def complete(self, model, messages, **kw):
        self.calls += 1
        body = {"objects": self.objects, "one_session": False} if self.calls == 1 else {"missing": []}
        return type("C", (), {"text": json.dumps(body, ensure_ascii=False)})()


def test_split_adds_table_rows_the_model_did_not_list():
    names = [f"Firm{i:02d} Co" for i in range(1, 15)]
    plan = run(SP.plan(table(names), Splitter(names[:-2]), "m", per_part=8))
    assert plan["checks"]["table_added"] == names[-2:] and set(plan["objects"]) == set(names)
    assert plan["checks"]["ok"] and any("добавлены по таблице" in n for n in plan["notes"])
    # таблица в задании — не список объектов (критерии, цены): её строки в объекты не добавляются
    task = "Сравни Alpha Corp, Beta Corp, Gamma Corp\n| 1 | Цена за кг |\n| 2 | Срок поставки |\n| 3 | Сертификат GMP |"
    plan = run(SP.plan(task, Splitter(["Alpha Corp", "Beta Corp", "Gamma Corp"]), "m", per_part=8))
    assert plan["checks"]["table_added"] == [] and "Цена за кг" not in plan["objects"]
    assert plan["checks"]["lost_rows"] == 0


def test_chair_split_in_session_also_checks_the_source_rows():
    names = [f"Firm{i:02d} Co" for i in range(1, 15)]

    class C(MockClient):
        async def complete(self, model, messages, **kw):
            st = (kw.get("meta") or {}).get("stage")
            comp = await super().complete(model, messages, **kw)
            if st == "framing":
                d = json.loads(comp.text)
                d["objects"] = names[:-3]  # постановка задачи «потеряла» три строки таблицы
                comp.text = json.dumps(d, ensure_ascii=False)
            elif st == "split_audit":
                comp.text = json.dumps({"missing": []})
            return comp

    c = Council(make_cfg(mode="research", research={"auto_split": True, "objects_per_part": 5}), C(delay=0), seed=1)
    c.allow_split = True
    with pytest.raises(SR.SplitRequested) as ei:
        run(c.run(table(names)))
    plan = ei.value.plan
    assert set(plan["objects"]) == set(names) and plan["checks"]["table_added"] == names[-3:]
    assert plan["checks"]["ok"] and plan["checks"]["lost_rows"] == 0
    assert sorted(o for p in plan["parts"] for o in p["objects"]) == sorted(names)


# --- R13b: противоречия сводки — во всех частях ---

def parts_of(n_parts, per, text=lambda p, i: f"Показатель {i} из части {p}"):
    return [(p, {"claims": [{"id": f"A-C{i}", "text": text(p, i), "status": "confirmed"} for i in range(1, per + 1)]})
            for p in range(1, n_parts + 1)]


def test_conflict_search_covers_every_part():
    parts = parts_of(5, 75)  # 375 утверждений: раньше в запрос шли первые 300, и пятая часть не сравнивалась
    batches, scope = R.conflict_batches(parts)
    assert len(batches) == 2 and scope["compared"] == 375 and scope["left"] == 0
    seen = {cid for b in batches for cid, _, _ in b}
    assert {f"P{p}-A-C1" for p in range(1, 6)} <= seen and len(seen) == 375
    assert all(len(b) <= 300 for b in batches)
    assert "P5-A-C1 [" in R.conflicts_prompt(parts, rows=batches[-1]) or "P5-A-C1 [" in R.conflicts_prompt(
        parts, rows=batches[0])
    small = parts_of(2, 10)  # помещается в один запрос — как раньше
    b, sc = R.conflict_batches(small)
    assert len(b) == 1 and sc["compared"] == 20


def test_conflict_batches_keep_claims_about_one_subject_together():
    def text(p, i):
        return ("Объём рынка пробиотиков Китая в 2024 году — {} млрд юаней".format(300 + p) if i == 7
                else f"Компания{p}x{i} выпускает изделие{p}x{i}")
    parts = parts_of(5, 100, text)
    batches, scope = R.conflict_batches(parts)
    where = {cid: k for k, b in enumerate(batches) for cid, _, _ in b}
    assert len({where[f"P{p}-A-C7"] for p in range(1, 6)}) == 1  # один предмет из пяти частей — в одном запросе
    assert scope["grouped"] and scope["no_pair"] <= 500 - 5
    too_many = parts_of(5, 300)  # больше трёх запросов не делаем — остаток назван
    _, sc = R.conflict_batches(too_many)
    assert sc["compared"] == 900 and sc["left"] == 600


class Sess:
    """Заседание сводки серии для summary_checks: председатель отвечает по запросам, один запрос может не ответить."""
    _tag = ""

    def __init__(self, parts, fail=()):
        self.inherited, self.fail = parts, set(fail)
        self.events, self.batches, self.conflict_scope = [], [], {}

    async def _ask(self, member, stage, prompt, model, meta=None):
        k = (meta or {}).get("batch")
        self.batches.append(k)
        if k in self.fail:
            raise ProviderError("нет ответа")
        ids = [i for i in re.findall(r"^- (P\d+-A-C7) \[", prompt, re.M)]
        return R.Conflicts(conflicts=[R.Conflict(ids=ids[:2], question="Какой объём рынка?")] if len(ids) >= 2 else [])

    def _emit(self, kind, **kw):
        self.events.append((kind, kw))


def rc(**over):
    return CouncilConfig.model_validate({"mode": "research", "members": [{"name": n, "model": "t/" + n} for n in "ab"],
                                         "chair": "a",
                                         "research": over}).research


def test_summary_checks_ask_every_batch_and_report_the_scope():
    def text(p, i):
        return ("Объём рынка пробиотиков Китая в 2024 году — {} млрд юаней".format(300 + p) if i == 7
                else f"Компания{p}x{i} выпускает изделие{p}x{i}")
    sess = Sess(parts_of(5, 100, text), fail={2})
    out = run(MR.summary_checks(sess, R, None, [], rc(summary_conflicts=True), {}))
    assert sess.batches == [1, 2]  # каждый запрос — своим вызовом
    conf = [c for c in out if c.get("conflict_of")]
    assert len(conf) == 1 and set(conf[0]["conflict_of"]) <= {f"P{p}-A-C7" for p in range(1, 6)}
    sc = sess.conflict_scope
    assert sc["claims"] == 500 and sc["failed"] > 0 and sc["compared"] == 500 - sc["failed"]
    warn = [kw["text"] for kind, kw in sess.events if kind == "warning"]
    assert warn and "запрос не ответил" in warn[0]
    ev = next(kw for kind, kw in sess.events if kind == "summary_checks")
    assert ev["conflict_scope"]["failed"] == sc["failed"]


# --- R18: лимит сводки — к новому, а не к проверенному в частях ---

def test_summary_limit_is_applied_after_dropping_known_claims():
    proposals = {"A": prop("A", *[f"Показатель {i} единиц" for i in range(1, 12)])}
    known, _ = R.prepare_claims(proposals, {}, 10)
    parts = [(1, {"claims": [dict(c, status="confirmed") for c in known]})]
    every, _ = R.prepare_claims(proposals, {}, 10 ** 6)
    assert [c["id"] for c in every[:10]] == [c["id"] for c in known]  # без предела — тот же порядок важности
    sess = Sess(parts)
    out = run(MR.summary_checks(sess, R, None, every, rc(summary_conflicts=False, arbitration_claims=10), {}))
    assert [c["id"] for c in out] == ["A-C11"]  # раньше предел уходил на 10 известных, и новое не проверялось
    ev = next(kw for kind, kw in sess.events if kind == "summary_checks")
    assert ev["skipped"] == 10 and ev["new"] == 1
    fresh = Sess([(1, {"claims": []})])
    out = run(MR.summary_checks(fresh, R, None, every, rc(summary_conflicts=False, arbitration_claims=4), {}))
    assert len(out) == 4  # нового больше предела — предел соблюдён


def test_summary_session_selects_without_limit_before_dropping_known():
    """Сводка серии в заседании: отбор утверждений идёт без предела, предел — после отбрасывания известного."""
    seen = {}
    real = R.prepare_claims

    def spy(proposals, critiques, limit, **kw):
        seen.setdefault("limits", []).append(limit)
        return real(proposals, critiques, limit, **kw)

    c = Council(make_cfg(mode="research"), MockClient(delay=0), seed=2)
    c.inherited = [(1, {"claims": [{"id": "A-C1", "text": "Рынок БАД — 400 млрд", "status": "confirmed"}]}),
                   (2, {"claims": [{"id": "A-C1", "text": "Рынок БАД — 520 млрд", "status": "confirmed"}]})]
    mp = pytest.MonkeyPatch()
    mp.setattr(R, "prepare_claims", spy)
    try:
        res = run(c.run("Сводка серии: рынок БАД"))
    finally:
        mp.undo()
    assert res.verdict is not None and 10 ** 6 in seen["limits"]


# --- R05, R06, R20: охват объектов ---

def test_object_coverage_tells_similar_names_apart():
    objs = ["Alpha West", "Alpha East"]
    oc = R.object_coverage(objs, ledger_row("Alpha West выпускает капсулы"))
    assert oc["confirmed"] == 1 and oc["checked"] == 1 and oc["missing"] == ["Alpha East"]  # раньше — 2 и 2
    oc = R.object_coverage(objs, ledger_row("Alpha West выпускает капсулы", status="search_unavailable"))
    assert oc["checked"] == 0 and oc["sent"] == 1 and oc["unanswered"] == ["Alpha West"]  # поиск не ответил — не проверено
    assert set(oc["missing"]) == set(objs)
    # объект без своих слов («Alpha») не засчитывается за утверждение о более полном («Alpha West»)
    idx = R.object_index(["Alpha", "Alpha West"])
    assert R.objects_in("Alpha West выпускает", idx) == ["Alpha West"]
    assert R.objects_in("Alpha выпускает", idx) == ["Alpha"]
    # объект, к которому утверждение отнесено при отборе, — главный
    assert R.object_coverage(objs, ledger_row("Alpha выпускает капсулы", object="Alpha East"))["confirmed"] == 1
    # один объект — его слова все свои, как раньше
    assert R.object_coverage(["Alpha West"], ledger_row("Alpha выпускает"))["checked"] == 1


def test_variant_without_facts_about_a_similar_object_is_asked_for_them():
    p = R.ResearchProposal(title="t", summary="текст " * 50, claims=[R.RClaim(text="Alpha West выпускает капсулы")])
    assert R.missing_objects(p, ["Alpha West", "Alpha East"]) == ["Alpha East"]


def test_limited_checks_reach_every_object_first():
    names = ["Alpine", "Balton", "Capera", "Delton"]
    p = prop("A", *[f"{o} выпускает {10 * i + n} изделий" for i, o in enumerate(names) for n in (1, 2)])
    for order in (names, names[::-1]):
        sel, _ = R.prepare_claims({"A": p}, {}, 4, objects=order, facts_per_object=2)
        assert [c["object"] for c in sel] == order  # по факту на каждый, а не два первым двум
    sel, _ = R.prepare_claims({"A": p}, {}, 8, objects=names, facts_per_object=2)
    assert [c["object"] for c in sel] == names * 2  # хватает — вторые факты тоже


def test_report_line_has_counts_out_of_total_and_conflict_scope():
    led = ledger_row("Alpha West выпускает капсулы")
    led["objects"] = R.object_coverage(["Alpha West", "Alpha East"], led)
    line = View({"mode": "research", "research": {"ledger": led}}).ledger_line
    assert "проверены 1 из 2, подтверждены 1 из 2; не проверены: Alpha East" in line and "— все" not in line
    led = ledger_row("Alpha West выпускает капсулы", status="search_unavailable")
    led["objects"] = R.object_coverage(["Alpha West", "Alpha East"], led)
    led["conflict_scope"] = {"claims": 900, "compared": 300, "left": 600}
    line = View({"mode": "research", "research": {"ledger": led}}).ledger_line
    assert "проверены 0 из 2" in line and "(по 1 поиск не ответил)" in line
    assert "на противоречия между частями сравнено 300 из 900 утверждений" in line
    # старый архив (без sent/unanswered) показывается
    old = ledger_row("x")
    old["objects"] = {"total": 2, "checked": 2, "confirmed": 1, "missing": []}
    assert "проверены 2 из 2, подтверждены 1 из 2" in View({"mode": "research", "research": {"ledger": old}}).ledger_line


def test_live_page_receives_object_coverage_without_reopening():
    """Охват считается после проверки — реестр уходит на сайт ещё раз (раньше строка охвата появлялась только после
    повторного открытия заседания)."""
    events = []
    c = Council(make_cfg(mode="research"), MockClient(delay=0), seed=1, on_event=lambda e, **d: events.append((e, d)))
    run(c.run(table(["Alpha West", "Alpha East", "Gamma Foods"])))
    last = [d["ledger"] for e, d in events if e == "ledger"][-1]
    assert last["objects"]["total"] == 3 and "missing" in last["objects"]
