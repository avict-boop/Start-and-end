"""Этап Г2 (повторный аудит 13.12): экран решения — статус итога (окончательный, предварительный, подходящих нет,
проверка не завершена), допуск вариантов с причинами и «что может изменить выбор». Одна структура из сохранённого
результата для сайта (вживую и из архива), отчётов и бота."""
from __future__ import annotations

import pytest

from council.client import ProviderError
from council.decision import summarize
from council.reports import samples
from council.reports.docx import render_docx
from council.reports.html import render_html
from council.reports.md import render_md
from council.reports.view import View
from council.telegram.bot import _status_lines
from council.web.app import events_from_result
from tests.test_stage_g1 import OPTS3, _r02, _r03, _r06, _s17, go, ideas_ok


def follows(meta):
    return {"winner": meta["leader"], "final_answer": "Берём.", "why": "лучший из подходящих", "ideas": ideas_ok(meta)}


def down(meta):
    raise ProviderError("недоступен")


def stubborn(meta):
    return {"winner": "A", "final_answer": "Берём Север.", "why": "лучший", "ideas": ideas_ok(meta)}


def dec(r):
    return summarize(r.to_dict())


def texts(d):
    return " ".join([*d["reasons"], *(c["text"] for c in d["changes"])])


# ------------------------------------------------------------------------------------------- статусы итога

def test_final_when_conditions_hold_and_votes_tell_apart():
    r, p = go(_r03(follows, c_mark="yes"), options=OPTS3)
    d = dec(r)
    assert d["status"] == "final" and d["leader"] == ["B"] and d["title"] == "Окончательный результат"
    assert d["evidence"]["pair"] == {"n": 5, "a": 5, "b": 0} and d["evidence"]["voters"] == 5
    rows = {x["label"]: x for x in d["rows"]}
    assert rows["A"]["status"] == "excluded" and "Цена 130" in rows["A"]["issues"][0] and rows["B"]["winner"]
    assert any("A «Север. Цена 130» выше по голосам, но исключён" in c["text"] for c in d["changes"])
    assert any(e == "decision" for e, _ in p.events)  # живое событие для сайта


def test_preliminary_when_the_winners_condition_is_not_confirmed():
    r, _ = go(_r03(follows), options=OPTS3)
    d = dec(r)
    assert d["status"] == "preliminary" and d["leader"] == ["B"]
    assert "У решения не подтверждено: R1" in d["reasons"][0]
    assert any("подтвердится — B остаётся решением; нет — C «Запад. Цена 90»" in c["text"] for c in d["changes"])


def test_02_unfinished_when_chair_is_down_and_fitness_unconfirmed():
    for verdict in (down, stubborn):  # молчит или трижды называет нарушителя
        d = dec(go(_r03(verdict), options=OPTS3)[0])
        assert d["status"] == "unfinished" and d["leader"] == [] and d["head"] == "Решение не принято"
        assert not any(x["winner"] for x in d["rows"])
        assert any(c["kind"] == "action" and "Повторить итог" in c["text"] for c in d["changes"])
    # председатель молчит, но пригодность лидера подтверждена — предварительный, не окончательный
    d = dec(go(_r03(down, c_mark="yes"), options=OPTS3)[0])
    assert d["status"] == "preliminary" and d["leader"] == ["B"]


def test_02_none_fit_even_with_the_chair_down():
    for verdict in (down, follows):
        d = dec(go(_r02(verdict), options=["Север. Цена 130", "Юг. Цена 140"])[0])
        assert d["status"] == "none_fit" and d["leader"] == [] and d["head"] == "Никто не прошёл обязательные условия"
        assert [x["status"] for x in d["rows"]] == ["excluded", "excluded"]


def test_06_kept_original_is_the_only_admitted():
    r, _ = go(_r06(), mode="debate", q="Срок доставки строго не более 10 дней", criteria=["Срок"])
    d = dec(r)
    kept = next(iter(r.kept_originals))
    assert d["status"] == "final" and d["leader"] == [kept]
    assert [x["status"] for x in d["rows"]].count("excluded") == 4
    above = [c for c in d["changes"] if "Выше по голосам, но исключены: A, B, C и D" in c["text"]]
    assert len(above) == 1  # четыре одинаковых нарушителя — одной строкой


def test_03_no_direct_comparison_of_finalists_is_preliminary():
    def reply(stage, member, meta, prompt):
        if stage == "vote":  # каждый судья видит одного чужого — общей пары нет
            return {"ranking": meta["labels"][:1]}
        if stage == "verdict":
            return follows(meta)
    r, _ = go(reply, n=3, mode="quick", q="Как назвать кофейню?")
    d = dec(r)
    assert d["evidence"]["pair"]["n"] == 0 and d["status"] == "preliminary"
    assert "напрямую" in texts(d) and "ни один судья" in texts(d)


def test_10_deviation_is_preliminary_and_names_both():
    d = summarize(samples.tie_deviation())
    assert d["status"] == "preliminary" and d["leader"] == ["C"]
    assert "вопреки голосам (лидеры — A и B): серьёзный риск у лидера — у обоих" in d["reasons"][0]
    assert "risk:" not in texts(d) and ".." not in texts(d)
    assert "deviation" in d["covers"] and "tie" not in d["covers"]  # ничья A–B к выбору C не относится
    assert any(c["kind"] == "pair" and "A выше C у 3 из 3" in c["text"] for c in d["changes"])


def test_research_creative_and_dossier_have_no_screen():
    assert summarize({"mode": "research", "verdict": {"winner": "A"}}) == {}
    assert summarize({"mode": "creative", "verdict": {"winner": "A"}}) == {}
    assert summarize({"mode": "selection", "selection": {"method": "dossier"}}) == {}


def test_broken_archive_has_no_screen_instead_of_an_error():
    # архив странного формата: экран не строится, но ни заседание, ни открытие из архива не падают
    assert summarize({"mode": "debate", "verdict": {"winner": "A"}, "tally": "сломано", "ballots": 5}) == {}
    assert summarize({"mode": "selection", "selection": {"method": "table", "ranking": 7}}) == {}


# ------------------------------------------------------------------------------------------- табличный «Отбор»

def test_s17_table_screen(tmp_path):
    res, _ = _s17(tmp_path / "a", {"LowPrice Trading": ("нет", 10), "Real Manufacturer": ("да", 20)})
    d = dec(res)
    assert d["kind"] == "selection" and d["status"] == "final" and d["head"] == "Real Manufacturer"
    assert d["scope"] == "в вашем списке"
    assert [x["status"] for x in d["rows"]] == ["excluded", "eligible"]
    assert any("LowPrice Trading выше по баллам, но исключён" in c["text"] for c in d["changes"])
    assert not any(c["kind"] == "weight" for c in d["changes"])  # обгон исключённого решение не меняет
    res, _ = _s17(tmp_path / "b", {"Trader One": ("нет", 10), "Trader Two": ("нет", 20)})
    assert dec(res)["status"] == "none_fit"


# ------------------------------------------------------------------------------------------- показ

def test_reports_show_status_changes_and_admission_without_repeats():
    r, _ = go(_r03(follows), options=OPTS3)
    v = View(r.to_dict())
    md = render_md(v)
    assert "**Статус итога: предварительный результат.** У решения не подтверждено" in md
    assert "**Что может изменить выбор:**" in md and "### Допуск вариантов" in md
    assert "| 2 | B «Юг. Цена не указана» | на уточнении — решение |" in md
    # то же самое не повторяется старыми предупреждениями
    assert "**Выбор условный:**" not in md and "Лидер голосования нарушает" not in md
    assert [t for _, t, _ in v.callouts][:2] == ["Лидер голосования нарушает обязательное условие", "Выбор условный"]
    html = render_html(View(r.to_dict()))
    assert "Статус итога: предварительный результат" in html and "<h3>Допуск вариантов</h3>" in html
    assert render_docx(View(r.to_dict()))[:2] == b"PK"
    assert "Статус итога" in render_md(View(r.to_dict()), decision=True)


def test_bot_lines():
    r, _ = go(_r03(down), options=OPTS3)
    lines = _status_lines(View(r.to_dict()))
    assert lines[0].startswith("⛔ <b>Статус итога: проверка не завершена</b>")
    assert "<b>Что может изменить выбор:</b>" in lines


@pytest.mark.parametrize("make", ["live", "archive"])
def test_site_gets_the_same_screen_live_and_from_archive(make):
    r, p = go(_r06(), mode="debate", q="Срок доставки строго не более 10 дней", criteria=["Срок"])
    d = r.to_dict()
    if make == "live":
        ev = [dict(type=e, **x) for e, x in p.events]
    else:  # после перезапуска сервера заседание открывается из архива — события Г1 и решение восстанавливаются
        ev = events_from_result(d, "x")
    by = {e["type"]: e for e in ev}
    assert by["decision"]["status"] == "final" and by["decision"]["leader"] == list(r.kept_originals)
    assert by["conditions"]["options"] and by["kept_originals"]["source"] == r.kept_originals
    fr = next(e for e in ev if e["type"] == "framing" and e.get("requirement_kinds"))
    assert fr["requirement_kinds"] == ["condition"]
    if make == "archive":
        assert [e["type"] for e in ev][-2:] == ["decision", "done"]
