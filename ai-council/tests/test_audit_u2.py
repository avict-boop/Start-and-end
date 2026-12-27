"""Аудит, этап У2 «Числа и факты»: D-01…D-03 («Отбор»), C-01а, C-02, C-03 («Исследование»)."""
import pytest

from council import research as R
from council import selection as S
from council.modes.common import new_numbers


# ------------------------------------------------------------ D-01 числа в ячейках «Отбора»

@pytest.mark.parametrize("text,want", [
    ("5k отзывов", 5000), ("2M", 2e6), ("3B руб", 3e9), ("5 K", 5000), ("2,5M", 2.5e6),
    ("30, 60, 90 шт", 90), ("30,60,90", 90), ("11 000, 12 000 т", 12000),
    ("в 2023 г. 50 т/год", 50), ("2023 год: 50 т", 50), ("за 2023 год 1,5 млрд", 1.5e9), ("в 2023 2000 т", 2000),
    # прежнее поведение не сломано
    ("2000 тонн, 3 линии", 2000), ("11 000 т/год", 11000), ("1,9 млрд", 1.9e9), ("38–40", 39),
    ("242 774,46万", 2427744600), ("25亿粒", 2.5e9), ("1,234,567", 1234567), ("1 000 000", 1e6),
    ("12 345,6", 12345.6), ("100 т (2023)", 100), ("2023", 2023),
    ("5 m", 5), ("5 kg", 5), ("10 MW", 10),  # метры, килограммы, мегаватты — не множители
])
def test_parse_number(text, want):
    assert S.parse_number(text) == pytest.approx(want)


def _cap(knockout):
    return S.Attribute(id="cap", name="Мощность", kind="number", unit="т/год", knockout=knockout, better="more")


def test_official_5k_is_not_excluded_and_year_is_not_taken_as_value():
    a = _cap("менее 500 т/год")
    ok = S.gate_status(a, {"value": "5k т/год", "status": "official"})
    assert ok[0] == "pass"  # раньше «5k» читалось как 5 → «не подходит»
    bad = S.gate_status(a, {"value": "в 2023 г. 50 т/год", "status": "official"})
    assert bad[0] == "fail"  # раньше 2023 → «подходит»


# ------------------------------------------------------------ D-02 да/нет

@pytest.mark.parametrize("text,want", [
    ("Не только своя фабрика, но и контрактное производство", True), ("Не менее двух фабрик", True),
    ("нет", False), ("не имеет фабрики", False), ("да", True), ("нет данных", None),
])
def test_parse_bool(text, want):
    assert S.parse_bool(text) is want


# ------------------------------------------------------------ D-03 правила «до» / «от»

def test_rules_up_to_and_from():
    upto = _cap("до 500 т/год")
    assert S.knockout_hit(upto, {"value": "400 т/год", "status": "official"}) is True
    assert S.knockout_hit(upto, {"value": "600 т/год", "status": "official"}) is False
    frm = _cap("от 1000 т/год")
    assert S.knockout_hit(frm, {"value": "1200 т/год", "status": "official"}) is True
    assert S.knockout_hit(frm, {"value": "800 т/год", "status": "official"}) is False


def test_unparsed_rule_is_reported():
    words = _cap("меньше полутысячи")
    assert S.knockout_hit(words, {"value": "400 т/год", "status": "official"}) is None
    flag = S.Attribute(id="own", name="Своя фабрика", kind="bool", knockout="нет")
    assert [a.id for a in S.unparsed_rules([words, _cap("менее 500"), flag])] == ["cap"]


# ------------------------------------------------------------ C-01а, C-03 проверка «известно»

LEDGER = {
    "evidence": [{"id": "E1", "url": "https://a.example/1", "verdict": "supports"},
                 {"id": "E2", "url": "https://b.example/2", "verdict": "supports"}],
    "claims": [
        {"id": "A-C1", "text": "Выручка компании «Альфа» за 2023 год — 1,5 млрд ₽", "scope": "РФ, 2023",
         "status": "confirmed", "evidence": ["E1"], "evidence_status": {"E1": "supports"}},
        {"id": "A-C2", "text": "Доля рынка «Альфы» выросла на 15%", "scope": "2022–2023",
         "status": "confirmed", "evidence": ["E2"], "evidence_status": {"E2": "supports"}},
    ],
}


def _passes(statement, claim_ids, ev_ids, *, require_claims=True, **kw):
    v = R.ResearchVerdict(winner="A", final_answer="Итог.", why="x", coverage_audit=[],
                          known=[R.KnownItem(statement=statement, evidence_ids=ev_ids, claim_ids=claim_ids, **kw)])
    docs = {"план.docx": "Раздел 2. Бюджет проекта 600 000 рублей, срок 3 месяца."} if "doc_quote" in kw else ""
    out = R.check_verdict(v, ledger=LEDGER, n_subq=0, strict=False, require_claims=require_claims, docs_text=docs)
    return bool(out.known), (out.unknown[-1].how_to_check if out.unknown else "")


@pytest.mark.parametrize("statement,claims,evs", [
    ("Выручка «Альфы» за 2023 год — 1,5 млн ₽", ["A-C1"], ["E1"]),    # млрд → млн
    ("Выручка «Альфы» за 2023 год — 1,5 трлн ₽", ["A-C1"], ["E1"]),   # млрд → трлн
    ("Выручка «Альфы» за 2023 год — $1,5 млрд", ["A-C1"], ["E1"]),    # ₽ → $
    ("Выручка «Альфы» за 2023 год — 1,5 ₽", ["A-C1"], ["E1"]),        # множитель потерян
    ("Доля рынка «Альфы» выросла на 15 п.п.", ["A-C2"], ["E2"]),      # % → п.п.
    ("Выручка «Альфы» за 2023 год — 15 млрд ₽", ["A-C1", "A-C2"], ["E1", "E2"]),  # число из другого утверждения
])
def test_known_rejects_changed_scale_currency_or_percent(statement, claims, evs):
    ok, why = _passes(statement, claims, evs)
    assert not ok and "множителем, валютой" in why


@pytest.mark.parametrize("statement,claims,evs,kw", [
    ("Выручка «Альфы» за 2023 год — 1,5 млрд ₽", ["A-C1"], ["E1"], {}),
    ("Выручка «Альфы» за 2023 год — 1,5 млрд рублей", ["A-C1"], ["E1"], {}),
    ("Доля рынка «Альфы» выросла на 15 процентов", ["A-C2"], ["E2"], {}),
    ("Бюджет проекта — 600 000 ₽", [], ["DOC"], {"doc_quote": "бюджет проекта 600 000", "doc_ref": "план.docx"}),
])
def test_known_accepts_faithful_retelling(statement, claims, evs, kw):
    assert _passes(statement, claims, evs, **kw)[0]


def test_numbers_checked_without_claim_ids():
    """require_claim_ids выключено: число сверяется с подтверждёнными утверждениями названного источника (C-03)."""
    assert not _passes("Выручка «Альфы» — 7 млрд ₽", [], ["E1"], require_claims=False)[0]
    assert _passes("Выручка «Альфы» — 1,5 млрд ₽", [], ["E1"], require_claims=False)[0]
    assert _passes("Источник подтверждает рост выручки «Альфы»", [], ["E1"], require_claims=False)[0]


# ------------------------------------------------------------ C-02 новые числа в тексте итога

def test_new_numbers_with_units_in_research_answer():
    answer = "Рынок вырастет до 48 млрд ₽ к 2027 году, маржа 37 %. Выручка «Альфы» — 1,5 млрд ₽ [E1], доля +15%."
    sources = [str(LEDGER)]
    assert new_numbers(answer, sources, units=True) == ["48", "37"]
    assert new_numbers(answer, sources) == []  # «Дебаты»: прежнее правило (от 100) не изменилось
    assert new_numbers("маржа 37 % (добавлено председателем)", sources, units=True) == []
