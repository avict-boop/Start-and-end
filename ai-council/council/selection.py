"""Режим «Отбор»: таблица «объекты × признаки» с доказательством в каждой ячейке.

Здесь — всё, что не зависит от заседания: схемы ответов моделей, задания (prompts), склейка дублей кандидатов,
оценка полноты списка, разбор чисел и единиц (万/亿, млн, т/год), поиск цитаты в скачанной странице, уровень
источника, сверка значений двух моделей, ранг по весам, устойчивость ранга, «что выяснить» и текст отчёта.
Порядок этапов — council/modes/selection.py.
"""
from __future__ import annotations

import functools
import hashlib
import math
import re
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, field_validator, model_validator

from .links import plain

from .schemas import to_list, to_text
from .session import CouncilError

CJK = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]")


# ---------------------------------------------------------------------------------------------------- схемы

Kind = Literal["number", "text", "bool", "list", "date"]
Better = Literal["high", "low", "yes", "no", "newer", "older", ""]
STATUSES = ("document", "official", "secondary", "unverified", "none")
STATUS_RU = {"document": "документ", "official": "сайт компании", "secondary": "вторичный источник",
             "unverified": "не подтверждено", "none": "не найдено"}
STATUS_MARK = {"document": "Д", "official": "С", "secondary": "В", "unverified": "?", "none": "—"}
TRUST = {"document": 1.0, "official": 0.8, "secondary": 0.6, "unverified": 0.4, "none": 0.0}


def _txt(v: Any) -> str:
    return to_text(v).strip()


class Attribute(BaseModel):
    """Признак таблицы: что сравниваем у каждого объекта."""

    id: str = ""
    name: str
    kind: Kind = "text"
    unit: str = ""                    # единица, к которой приводим (например «млн капсул/год»)
    evidence: str = ""                # что считается доказательством
    keywords: list[str] = Field(default_factory=list)  # слова для поиска на страницах, в т. ч. на языке источников
    weight: float = Field(default=1.0, ge=0, le=10)    # вес в ранге (0 — только для сведения)
    better: Better = ""               # что лучше: больше, меньше, «да», «нет», новее, старее
    wanted: list[str] = Field(default_factory=list)    # для списка: какие пункты нужны (формы, сертификаты…)
    screen: bool = False              # признак отсева (короткая проверка всех кандидатов)
    knockout: str = ""                # при каком значении кандидат отсеивается

    @field_validator("name", "unit", "evidence", "knockout", "id", mode="before")
    @classmethod
    def _t(cls, v: Any) -> str:
        return _txt(v)

    @field_validator("keywords", "wanted", mode="before")
    @classmethod
    def _l(cls, v: Any) -> list[str]:
        return [x for x in to_list(v) if x.strip()]

    @field_validator("kind", mode="before")
    @classmethod
    def _k(cls, v: Any) -> str:
        v = str(v or "text").lower()
        return {"numeric": "number", "int": "number", "float": "number", "boolean": "bool", "yes/no": "bool",
                "array": "list", "set": "list", "string": "text"}.get(v, v if v in Kind.__args__ else "text")

    @field_validator("better", mode="before")
    @classmethod
    def _b(cls, v: Any) -> str:
        v = str(v or "").lower()
        return {"higher": "high", "more": "high", "max": "high", "lower": "low", "less": "low", "min": "low",
                "true": "yes", "false": "no", "later": "newer", "earlier": "older"}.get(v, v if v in Better.__args__ else "")

    @field_validator("weight", mode="before")
    @classmethod
    def _w(cls, v: Any) -> float:
        try:
            return max(0.0, min(10.0, float(v)))
        except (TypeError, ValueError):
            return 1.0

    @property
    def scorable(self) -> bool:
        return self.kind in ("number", "bool", "list", "date") and self.weight > 0


class SelectionFrame(BaseModel):
    """Рамка отбора: кто кандидат, по каким признакам сравниваем, где искать."""

    refined_question: str = ""
    object_kind: str = "объект"
    inclusion: list[str] = Field(default_factory=list)   # кто считается кандидатом
    exclusion: list[str] = Field(default_factory=list)   # кто точно не подходит
    attributes: list[Attribute] = Field(default_factory=list)
    angles: list[str] = Field(default_factory=list)      # направления поиска кандидатов
    # поиски, которых задание требует явно (по каждой категории, по каждому типу производителя, его примеры запросов):
    # идут все и сразу, без «волн» и без предела числа направлений
    required_angles: list[str] = Field(default_factory=list)
    objects: list[str] = Field(default_factory=list)     # объекты, которые задание даёт как кандидатов на проверку
    # названные в задании, но НЕ кандидаты: конкуренты для сравнения, примеры, исключённые — их не проверяем и не ищем
    benchmarks: list[str] = Field(default_factory=list)
    start: str = ""                                      # что просит задание: find | check | extend (решает председатель)
    shortlist: int = 0                                   # сколько проверять подробно (0 — всех прошедших отсев)
    top_n: int = 0                                       # сколько в «первой группе» (например 12 на переговоры)
    notes: str = ""

    @field_validator("refined_question", "object_kind", "notes", mode="before")
    @classmethod
    def _t(cls, v: Any) -> str:
        return _txt(v)

    @field_validator("inclusion", "exclusion", "angles", "required_angles", "objects", "benchmarks", mode="before")
    @classmethod
    def _l(cls, v: Any) -> list[str]:
        return [x.strip() for x in to_list(v) if x.strip()]

    @field_validator("start", mode="before")
    @classmethod
    def _s(cls, v: Any) -> str:
        t = _txt(v).lower()
        return t if t in ("find", "check", "extend") else ""

    @field_validator("shortlist", "top_n", mode="before")
    @classmethod
    def _n(cls, v: Any) -> int:
        try:
            return max(0, int(v or 0))
        except (TypeError, ValueError):
            return 0

    @model_validator(mode="after")
    def _ids(self) -> SelectionFrame:
        seen: set[str] = set()
        out = []
        for a in self.attributes:
            if not a.name or a.name.lower() in seen:
                continue
            seen.add(a.name.lower())
            out.append(a)
        for i, a in enumerate(out, 1):
            a.id = f"A{i}"
        self.attributes = out[:20]
        return self


class Candidate(BaseModel):
    name: str
    local_name: str = ""
    aliases: list[str] = Field(default_factory=list)
    website: str = ""
    url: str = ""          # страница, где видно, что кандидат подходит
    quote: str = ""        # дословная короткая цитата с этой страницы
    location: str = ""
    why: str = ""
    group: str = ""        # материнская группа / холдинг, если известны (заводы одной группы — один кандидат)

    @field_validator("name", "local_name", "website", "url", "quote", "location", "why", "group", mode="before")
    @classmethod
    def _t(cls, v: Any) -> str:
        return _txt(v)

    @field_validator("name", "local_name", "group")
    @classmethod
    def _clean(cls, v: str) -> str:
        return clean_name(v)

    @field_validator("aliases", mode="before")
    @classmethod
    def _l(cls, v: Any) -> list[str]:
        return [clean_name(x) for x in to_list(v) if clean_name(x).strip()]


class Candidates(BaseModel):
    items: list[Candidate] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _shape(cls, data: Any) -> Any:
        if isinstance(data, list):
            return {"items": data}
        if isinstance(data, dict) and "items" not in data:
            for k in ("candidates", "companies", "objects", "results"):
                if isinstance(data.get(k), list):
                    return {"items": data[k]}
        return data

    @field_validator("items", mode="before")
    @classmethod
    def _items(cls, v: Any) -> list:
        return [x if isinstance(x, (dict, Candidate)) else {"name": str(x)} for x in (v or []) if x]


class ListSource(BaseModel):
    """Готовый список компаний: участники выставки, реестр лицензий, члены ассоциации, рейтинг, каталог площадки."""

    url: str
    title: str = ""
    kind: str = ""
    size: str = ""

    @field_validator("url", "title", "kind", "size", mode="before")
    @classmethod
    def _t(cls, v: Any) -> str:
        return _txt(v)


class ListSources(BaseModel):
    lists: list[ListSource] = Field(default_factory=list)


class NewAngles(BaseModel):
    angles: list[str] = Field(default_factory=list)

    @field_validator("angles", mode="before")
    @classmethod
    def _l(cls, v: Any) -> list[str]:
        return [x for x in to_list(v) if x.strip()]


class ScreenCheck(BaseModel):
    attr: str
    verdict: Literal["pass", "fail", "unclear"] = "unclear"
    value: str = ""
    url: str = ""
    quote: str = ""

    @field_validator("attr", "value", "url", "quote", mode="before")
    @classmethod
    def _t(cls, v: Any) -> str:
        return _txt(v)

    @field_validator("verdict", mode="before")
    @classmethod
    def _v(cls, v: Any) -> str:
        v = str(v or "").lower()
        return {"yes": "pass", "ok": "pass", "passed": "pass", "no": "fail", "failed": "fail", "exclude": "fail"}.get(
            v, v if v in ("pass", "fail", "unclear") else "unclear")


class ScreenRow(BaseModel):
    object: str
    website: str = ""
    checks: list[ScreenCheck] = Field(default_factory=list)
    note: str = ""

    @field_validator("object", "website", "note", mode="before")
    @classmethod
    def _t(cls, v: Any) -> str:
        return _txt(v)


class ScreenBatch(BaseModel):
    rows: list[ScreenRow] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _shape(cls, data: Any) -> Any:
        if isinstance(data, list):
            return {"rows": data}
        if isinstance(data, dict) and "rows" not in data:
            for k in ("objects", "items", "results", "candidates"):
                if isinstance(data.get(k), list):
                    return {"rows": data[k]}
        return data


UNIT_NOT = {"bool", "boolean", "text", "string", "str", "list", "date", "number", "yes/no", "да/нет", "n/a", "na",
            "none", "-", "—", "flag", "boolean flag"}


class Cell(BaseModel):
    attr: str                 # A1, A2… (или название признака — программа сопоставит)
    value: str = ""
    unit: str = ""
    as_of: str = ""           # к какой дате относится
    url: str = ""
    quote: str = ""           # дословная цитата со страницы
    note: str = ""

    @field_validator("attr", "value", "unit", "as_of", "url", "quote", "note", mode="before")
    @classmethod
    def _t(cls, v: Any) -> str:
        return _txt(v)

    @field_validator("value", "unit", "note")
    @classmethod
    def _clean(cls, v: str) -> str:
        """Без разметки: модель иногда присылает значение заголовками и жирным («### annual **bottles:**»), а список —
        строками «- пункт»: в ячейке это «- a - b - c», поэтому пункты сводим через запятую."""
        v = re.sub(r"(?m)^\s*#+\s*", "", v)
        v = re.sub(r"\*\*|__|`", "", v)
        lines = [ln.strip() for ln in v.splitlines() if ln.strip()]
        if sum(1 for ln in lines if re.match(r"[-*•·]\s+", ln)) >= 2:
            v = ", ".join(re.sub(r"^[-*•·]\s+", "", ln).rstrip(",;") for ln in lines)
        return re.sub(r"\s+", " ", v).strip()

    @field_validator("unit")
    @classmethod
    def _unit(cls, v: str) -> str:
        """Тип поля вместо единицы («bool», «text», «да/нет») — не единица: в таблице было «да bool»."""
        return "" if v.lower().strip(" .") in UNIT_NOT else v


class ScreenConfirmItem(BaseModel):
    n: int = 0
    exclude: bool = False
    why: str = ""

    @field_validator("why", mode="before")
    @classmethod
    def _t(cls, v: Any) -> str:
        return _txt(v)


class ScreenConfirm(BaseModel):
    items: list[ScreenConfirmItem] = Field(default_factory=list)


class ExpertItem(BaseModel):
    n: int = 0
    verdict: str = "unknown"  # yes | no | unknown
    knows: str = ""

    @field_validator("verdict", mode="before")
    @classmethod
    def _v(cls, v: Any) -> str:
        t = _txt(v).strip().lower()
        return {"да": "yes", "нет": "no", "true": "yes", "false": "no"}.get(t, t if t in ("yes", "no") else "unknown")

    @field_validator("knows", mode="before")
    @classmethod
    def _t(cls, v: Any) -> str:
        return _txt(v)


class Expert(BaseModel):
    items: list[ExpertItem] = Field(default_factory=list)


EXPERT_BATCH = 80  # кандидатов в одном обращении к эксперту


def expert_prompt(frame: "SelectionFrame", attrs: list["Attribute"], objs: list[dict[str, Any]]) -> str:
    conds = "\n".join(f"- {a.name}" + (f" (excluded if: {a.knockout})" if a.knockout else "") for a in attrs)
    lines = "\n".join(
        f"{i}. {o['name']}" + (f" (also: {'; '.join([n for n in (o.get('names') or []) if n != o['name']][:5])})"
                               if len(o.get("names") or []) > 1 else "")
        + (f" — {o['location']}" if o.get("location") else "") + (f" — {site_of(o['website'])}" if o.get("website") else "")
        for i, o in enumerate(objs, 1))
    return f"""You are an industry expert. From YOUR OWN KNOWLEDGE (no web search), say for each company below whether it
fits the task.

Task: {frame.refined_question}
A candidate is: {frame.object_kind}. Inclusion rules: {'; '.join(frame.inclusion) or '—'}. Exclude: {'; '.join(frame.exclusion) or '—'}.
Conditions:
{conds or '—'}

"verdict":
- "yes" — you know this exact company and it fits all conditions;
- "no" — you know this exact company and it clearly does not fit (e.g. only a trader, only raw materials, not in the
  required country, does not take outside orders);
- "unknown" — you do not know it, are not sure it is the same company (similar names are common), or do not know
  enough. Do NOT guess: "unknown" is a normal answer.
"knows": for yes/no — what exactly you know, up to 25 words in Russian (forms, city, contract manufacturing, group);
company and brand names stay as in the original, not translated. Empty for unknown.

All names given for one number are the SAME company (group, its production subsidiary, brand, Chinese and English
names): judge the company by whichever of these names you know.

Companies:
{lines}

Return JSON: {{"items": [{{"n": 1, "verdict": "yes | no | unknown", "knows": ""}}]}} — every number."""


def expert_votes(o: dict[str, Any]) -> str:
    """«да — DeepSeek, GPT; нет — Qwen; не знает — Claude» (пусто — эксперты не спрашивались)."""
    ex = o.get("expert") or {}
    parts = [f"{w} — {', '.join(ex.get(k) or [])}" for k, w in (("yes", "да"), ("no", "нет"), ("unknown", "не знает"))
             if ex.get(k)]
    return "; ".join(parts)


def agree_label(o: dict[str, Any]) -> str:
    """Кто подтвердил кандидата: эксперт (по памяти) и/или проверка по страницам. Пусто — эксперт не спрашивался."""
    ex = (o.get("expert") or {}).get("verdict")
    if not ex:
        return ""
    res = (o.get("screen") or {}).get("result")
    if ex == "yes":
        return ("подтвердили эксперт и проверка" if res == "pass" else
                "только эксперт; проверка опровергла" if res == "fail" else "только эксперт; проверка не подтвердила")
    if ex == "no":
        return "подтвердила проверка; эксперт — нет" if res == "pass" else "не подтвердили ни эксперт, ни проверка"
    return "подтвердила проверка; эксперт не знает" if res == "pass" else ""


def suits(o: dict[str, Any]) -> bool:
    """Подходит: «да» сказала проверка по страницам или эксперт."""
    return (o.get("screen") or {}).get("result") == "pass" or (o.get("expert") or {}).get("verdict") == "yes"


class Source(BaseModel):
    url: str
    title: str = ""
    kind: str = ""
    why: str = ""

    @field_validator("url", "title", "kind", "why", mode="before")
    @classmethod
    def _t(cls, v: Any) -> str:
        return _txt(v)


class ObjectSources(BaseModel):
    """Поиск по одному объекту: где о нём написано и что удалось найти сразу."""

    website: str = ""
    sources: list[Source] = Field(default_factory=list)
    cells: list[Cell] = Field(default_factory=list)
    note: str = ""

    @field_validator("website", "note", mode="before")
    @classmethod
    def _t(cls, v: Any) -> str:
        return _txt(v)

    @field_validator("sources", mode="before")
    @classmethod
    def _s(cls, v: Any) -> list:
        return [x if isinstance(x, dict) else {"url": str(x)} for x in (v or []) if x]


class ObjectCells(BaseModel):
    """Заполнение ячеек одного объекта по скачанным страницам."""

    cells: list[Cell] = Field(default_factory=list)
    note: str = ""

    @model_validator(mode="before")
    @classmethod
    def _shape(cls, data: Any) -> Any:
        if isinstance(data, list):
            return {"cells": data}
        return data

    @field_validator("note", mode="before")
    @classmethod
    def _t(cls, v: Any) -> str:
        return _txt(v)


class Ruling(BaseModel):
    key: str                  # «A3» — признак спорной ячейки этого объекта
    choice: str = ""          # буква варианта (a, b, c…) или «none»
    reason: str = ""

    @field_validator("key", "choice", "reason", mode="before")
    @classmethod
    def _t(cls, v: Any) -> str:
        return _txt(v)


class Rulings(BaseModel):
    items: list[Ruling] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _shape(cls, data: Any) -> Any:
        if isinstance(data, list):
            return {"items": data}
        if isinstance(data, dict) and "items" not in data:
            for k in ("rulings", "cells", "decisions"):
                if isinstance(data.get(k), list):
                    return {"items": data[k]}
        return data


class Conclusion(BaseModel):
    summary: str
    next_steps: list[str] = Field(default_factory=list)
    risks: list[str] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _shape(cls, data: Any) -> Any:
        if isinstance(data, dict) and not data.get("summary"):
            for k in ("conclusion", "final_answer", "text", "answer"):
                if data.get(k):
                    return {**data, "summary": data[k]}
        return data

    @field_validator("summary", mode="before")
    @classmethod
    def _t(cls, v: Any) -> str:
        return _txt(v)

    @field_validator("next_steps", "risks", mode="before")
    @classmethod
    def _l(cls, v: Any) -> list[str]:
        return [x for x in to_list(v) if x.strip()]


class ReviewNeeded(CouncilError):
    """Остановка «проверьте список»: заседание ждёт решения человека (сайт показывает список для правки)."""

    def __init__(self, gate: str, payload: dict[str, Any]) -> None:
        super().__init__(GATE_TEXT.get(gate, "ждёт вашей проверки"))
        self.gate = gate
        self.payload = payload


BY = " · "  # «направление · модель» — кто и как нашёл кандидата

GATE_TEXT = {"frame": "проверьте признаки и веса — заседание ждёт", "candidates": "проверьте найденных кандидатов — "
             "заседание ждёт", "shortlist": "утвердите короткий список — заседание ждёт"}

SEARCH_SYSTEM = """You search the web for a selection study (a table comparing many objects attribute by attribute).
Report only what the search actually returned: names, pages and VERBATIM quotes copied exactly from the page in its
own language (Chinese stays Chinese). Company names stay in their original spelling (Chinese characters and the
official English name) — never translated into another language. Never invent a company, a page or a quote; if unsure — leave it out. Prefer
primary sources: stock-exchange filings and annual reports, government and certification registries, the company's
own site. Answer with the JSON object requested; free text — in {language}."""


# ---------------------------------------------------------------------------------------------------- имена и дубли

LEGAL = re.compile(
    r"\b(co|corp|corporation|company|ltd|limited|llc|inc|plc|gmbh|group|holdings?|international|intl|"
    r"technology|technologies|tech|biotech|biotechnology|bio|biology|biological|pharma|pharmaceuticals?|health|"
    r"healthcare|nutrition|industry|industrial|science|sciences|manufacturing|products?|the|and)\b")
LEGAL_ZH = re.compile(r"(股份有限公司|有限责任公司|有限公司|集团|控股|科技|生物|医药|制药|健康|保健|食品|技术|实业|"
                      r"发展|工程|营养|药业|股份|株式会社|有限会社|合同会社|주식회사|유한회사)")
# формы собственности других стран (после удаления точек: «S.p.A.» → «s p a»)
LEGAL_INTL = re.compile(  # длинные формы раньше коротких: «S.A.S.» не должно стать «S.A.» + «s»
    r"\b(sp\s*z\s*o\s*o|s\s*a\s*r\s*l|s\s*a\s*s|s\s*p\s*a|s\s*r\s*l|s\s*r\s*o|d\s*o\s*o|gmbh\s*co|"
    r"limitada|ltda|sarl|srl|spa|sas|pjsc|jsc|oyj|asa|aps|kft|zrt|pte|pvt|bhd|sdn|tbk|ohg|cia|cie|"
    r"s\s*a|s\s*l|a\s*ş|a\s*s|b\s*v|n\s*v|ag|kg|ug|oy|ab|kk)\b")
LEGAL_RU = re.compile(r"\b(ооо|оао|зао|пао|ао|нао|ип|тов|пат|ат|група|группа|компания|компанія|холдинг|завод|фабрика)\b")
MARKETPLACES = {"alibaba.com", "1688.com", "made-in-china.com", "globalsources.com", "amazon.com", "tradekey.com",
                "indiamart.com", "linkedin.com", "facebook.com", "youtube.com", "wikipedia.org", "baidu.com",
                "zhihu.com", "qcc.com", "tianyancha.com", "aiqicha.baidu.com", "google.com", "bing.com",
                "crunchbase.com", "zoominfo.com", "dnb.com", "europages.com", "kompass.com", "x.com", "twitter.com"}


# не сайт компании: карточки B2B-площадок, пресс-релизы, новости, каталоги и справочники — то, что компания или
# журналист пишет о ней сам. Одним таким источником формы, заказы со стороны и площадку не подтверждаем
WEAK_SOURCES = MARKETPLACES | {
    "einpresswire.com", "prnewswire.com", "businesswire.com", "globenewswire.com", "openpr.com", "newswire.com",
    "foodtalks.cn", "foodaily.com", "sohu.com", "163.com", "sina.com.cn", "qq.com", "ifeng.com", "toutiao.com",
    "hc360.com", "foodsc.cn", "caitongtong.com", "made-in-china.com", "ec21.com", "ecplaza.net", "tradeindia.com",
    "exportersindia.com", "go4worldbusiness.com", "dhgate.com", "aliexpress.com", "zoominfo.com", "zhihu.com",
    # каталоги и площадки, которые модели вписывают «сайтом» (и опечатки крупных): по ним не склеиваем и не судим
    "madeinchina.com", "alibab.com", "88lan.com", "baiyewang.com.cn", "b2b168.com", "china.cn", "globalsources.com",
    "tradekey.com", "chinabidding.com", "qcc.com", "tianyancha.com", "aiqicha.baidu.com", "11467.com", "kompass.com",
    "europages.com", "dnb.com", "linkedin.com", "facebook.com", "crunchbase.com", "bloomberg.com", "reuters.com"}


def weak_source(url: str) -> bool:
    """Ссылка на площадку, пресс-релиз или новость, а не на сайт компании или документ."""
    d = domain(url)
    return not d or d in WEAK_SOURCES or any(d.endswith("." + w) for w in WEAK_SOURCES)


# признаки посредника: сам не производит — «на заводе партнёра», «импорт/экспорт», «торговая компания»
# производство в планах, строится, будет введено — ещё не производство
PLANNED = re.compile(
    r"计划(?:建设|投资|新建|投产)|拟建|拟投资|在建|建设中|正在建设|筹建|将于.{0,12}(?:投产|建成|竣工)|预计.{0,12}(?:投产|建成|竣工)|"
    r"\bplann(?:ed|ing) (?:to (?:build|construct|launch|open)|production|plant|facilit|line)|under construction|"
    r"will be (?:completed|built|commissioned|put into (?:operation|production))|expected to (?:start|begin|commence) "
    r"(?:production|operation)|строится|в стадии строительства|планиру\w* (?:запуск|построить|ввести)|будет (?:построен|введен)", re.I)


# Только то, что говорит «сами не производим». НЕ признаки: «经销商» (у крупного завода — сеть дилеров),
# «Manufacturer/Factory & Trading Company» (метка Alibaba у заводов) — 17.11 так ушли BioGrowing и Timage
INTERMEDIARY = re.compile(
    r"partner (?:facilit|factor|manufactur)|contract(?:ed)? (?:to|with) (?:a |our )?(?:partner|third)|"
    r"(?<!factory & )(?<!manufacturer & )(?<!factory and )\btrading company only|sourcing agent|we source (?:from|our)|"
    r"we (?:do not|don't) (?:own|have) (?:a |our own )?factory|贸易有限公司|代工厂(?:为|是)合作|无自有工厂|"
    r"торгов(?:ая|ый) компан|импорт[её]р|дистрибьютор", re.I)


# торговцы по названию: «贸易有限公司», «进出口», «Trading», «Import & Export» — сами не производят
TRADER_NAME = re.compile(r"贸易|进出口|商贸|经贸|国际贸易|\btrading\b|import\s*(?:&|and)\s*export|\bimp\.?\s*&\s*exp\b", re.I)


def trader_name(e: dict[str, Any]) -> str:
    """Название, по которому видно торговую компанию (или пусто)."""
    return next((x for x in e.get("names") or [e.get("name") or ""] if TRADER_NAME.search(x or "")), "")


# частые традиционные иероглифы → упрощённые: «威海百合生物技術» и «威海百合生物技术», «仙樂» и «仙乐» — одна
# компания (17.11 обе пары шли отдельными строками)
_T2S = str.maketrans("術樂業藥醫營養東廣華國際開發興實製劑產廠團億長門龍鳳寶葉臺灣蘇蘭麗陽貿進務體種農質優電網訊豐慶紅綠為樓衛連鎮輕鐵銀關圖書協會濟環飲貨費資車馬瑤潤鈣鋅鎂維補膠漢達貝嶺聖爾圓陝遼魯雲貴歐匯偉創傑鴻莊齊啟錦參靈瑪堅驗檢測頓碩現時寧萬與應來點線從問號個們對學經機專區縣鄉麥糧魚腸鹽礦純淨潔濱島嶼遠運選適邁鄭鄧劉楊張陳黃趙吳孫錢鄒謝韓馮鍾盧蔣瀋綜結構據統標準層臨範縮擁護療瘋癒醬飼稱穀",
                     "术乐业药医营养东广华国际开发兴实制剂产厂团亿长门龙凤宝叶台湾苏兰丽阳贸进务体种农质优电网讯丰庆红绿为楼卫连镇轻铁银关图书协会济环饮货费资车马瑶润钙锌镁维补胶汉达贝岭圣尔圆陕辽鲁云贵欧汇伟创杰鸿庄齐启锦参灵玛坚验检测顿硕现时宁万与应来点线从问号个们对学经机专区县乡麦粮鱼肠盐矿纯净洁滨岛屿远运选适迈郑邓刘杨张陈黄赵吴孙钱邹谢韩冯钟卢蒋沈综结构据统标准层临范缩拥护疗疯愈酱饲称谷")


# пометка модели в скобках по-русски: «(английское название не из источника)», «(предположительно; …)»
_NOTE = re.compile(r"\s*[（(][^()（）]*[а-яё][^()（）]*[)）]", re.I)


def clean_name(x: str) -> str:
    """Название без пометок модели (по-русски в скобках): они мешали склейке и отображению."""
    if not x:
        return x
    # «(через 均瑶润盈 / …)» — не пометка, а связь группы с заводом: её оставляем (по ней имя берётся у завода)
    t = _NOTE.sub(lambda m: m.group(0) if re.search(r"через|дочерн", m.group(0), re.I) else "", x)
    return re.sub(r"\s{2,}", " ", t).strip(" ;,—-")


# не компания: страницы ведомств и проектов, отчёты, рекламные строки товара, описания вместо названия
_JUNK_CJK = re.compile(r"项目|报告表|公示|公告|环境局|管理局|政府|通知|名单|关于|某")
_JUNK_LAT = re.compile(r"^(?:oem/?odm\b|private label\b|a |an |the |top \d+|list of|best |how to)|"
                       r"\b(?:manufacturers? in|suppliers? in|powder|capsules?|tablets?|softgels?)\b.*\d", re.I)
_COMPANY = re.compile(r"公司|集团|工厂|厂\b|\b(?:co|ltd|inc|corp|llc|gmbh|limited|group|a\.?ş|şti)\b", re.I)


def is_junk_name(x: str) -> bool:
    """Строка — не название компании (её не берём в кандидаты)."""
    t = (x or "").strip()
    if not t or t.startswith(("http://", "https://")) or len(t) > 120:
        return True
    if CJK.search(t) and _JUNK_CJK.search(t) and "公司" not in t:
        return True
    return bool(not CJK.search(t) and _JUNK_LAT.search(t) and not _COMPANY.search(t))


def norm_name(s: str) -> str:
    """Имя для сравнения: без регистра, знаков, форм собственности и общих слов («биотех», «有限公司»)."""
    t = (s or "").translate(_T2S).lower().replace("ё", "е")
    t = re.sub(r"[（(].*?[)）]", " ", t)
    t = LEGAL_ZH.sub(" ", t)
    t = re.sub(r"[^\w\s]", " ", t)
    t = LEGAL.sub(" ", t)
    t = LEGAL_RU.sub(" ", t)
    t = LEGAL_INTL.sub(" ", t)
    return re.sub(r"\s+", "", t)


def domain(url: str) -> str:
    """Сайт ссылки без www и поддоменов (yuwangpharma.com, gd-caxin.com, cninfo.com.cn)."""
    u = (url or "").strip()
    if u and "://" not in u:
        u = "http://" + u
    host = (urlsplit(u).hostname or "").lower().removeprefix("www.")
    parts = host.split(".")
    if len(parts) >= 3 and len(parts[-1]) == 2 and parts[-2] in ("com", "net", "org", "co", "gov", "edu", "ac", "or"):
        return ".".join(parts[-3:])
    return ".".join(parts[-2:]) if len(parts) >= 2 else host


# общие хостинги: у каждой компании свой поддомен — сравниваем целиком (a.wixsite.com ≠ b.wixsite.com)
SHARED_HOSTS = {"example.com", "wixsite.com", "github.io", "blogspot.com", "wordpress.com", "weebly.com",
                "jimdo.com", "tilda.ws", "site123.me", "webnode.com", "en.alibaba.com", "cn.made-in-china.com"}


def site_of(url: str) -> str:
    """Сайт компании для склейки дублей: домен без www и поддоменов; площадки — пусто; общие хостинги — весь хост."""
    d = domain(url)
    if not d or d in MARKETPLACES:
        return ""
    if d in SHARED_HOSTS:
        u = url if "://" in url else "http://" + url
        return (urlsplit(u).hostname or "").lower().removeprefix("www.")
    return d


# провинции и крупные города: «威海百合» и «百合（威海）» — одно ядро «百合» в одном городе
CN_PLACES = ("内蒙古", "黑龙江", "北京", "天津", "上海", "重庆", "河北", "山西", "辽宁", "吉林", "江苏", "浙江", "安徽",
             "福建", "江西", "山东", "河南", "湖北", "湖南", "广东", "海南", "四川", "贵州", "云南", "陕西", "甘肃", "青海",
             "广西", "西藏", "宁夏", "新疆", "广州", "深圳", "杭州", "南京", "苏州", "威海", "青岛", "济南", "武汉", "成都",
             "西安", "郑州", "长沙", "合肥", "厦门", "福州", "宁波", "无锡", "常州", "珠海", "佛山", "东莞", "中山", "汕头",
             "烟台", "潍坊", "德州", "禹城", "石家庄", "哈尔滨", "长春", "沈阳", "大连", "昆明", "南宁", "海口", "兰州",
             "银川", "太原", "南昌", "贵阳", "温州", "绍兴", "嘉兴", "湖州", "金华", "台州", "泰州", "扬州", "南通", "徐州",
             "连云港", "盐城", "淄博", "临沂", "日照", "泰安", "荆州", "宜昌", "襄阳", "株洲", "湘潭", "江门", "惠州",
             "肇庆", "清远", "揭阳", "漳州", "泉州", "莆田", "赣州", "九江", "保定", "廊坊", "唐山", "邯郸", "洛阳", "新乡")


def cn_core_city(name: str, location: str = "") -> tuple[str, str]:
    """(ядро, город) китайского названия: «威海百合生物技术有限公司» → («百合», «威海»). Город — из названия или,
    если там нет, из «location». Не китайское — ("", "")."""
    raw = re.sub(r"[（(]([^)）]*)[)）]", r" \1 ", name or "")
    if not CJK.search(raw):
        return "", ""
    city = next((p for p in CN_PLACES if p in raw), "")
    core = norm_name(raw)
    for p in sorted(CN_PLACES, key=len, reverse=True):
        core = core.replace(p, "")
    core = re.sub(r"[省市县区]", "", core)
    if not city:
        city = next((p for p in CN_PLACES if p in (location or "")), "")
    return core, city


def site_brand(site: str) -> str:
    """Сайт без доменной зоны для склейки: biogrowing.cn и biogrowing.com — одна компания (16.11 BioGrowing
    оказался тремя кандидатами). Короткие имена (до 5 знаков) и общие хостинги — целиком: abc.cn ≠ abc.com."""
    if not site or site.count(".") > 2 or any(site.endswith(h) for h in SHARED_HOSTS):
        return site
    label = site.split(".")[0]
    return f"~{label}" if len(label) >= 5 else site


def _name_key_ok(n: str) -> bool:
    """Имя годится для склейки: латиница и кириллица — от 3 знаков, иероглифы — от 2 (仙乐 после «健康科技股份有限公司»)."""
    return len(n) >= (2 if CJK.search(n) else 3)


def _sure(x: str) -> str:
    """Название с «?» — догадка модели (16.11 «浙江胡庆余堂中药材有限公司?» приклеилось к Huisong): не берём."""
    return "" if "?" in (x or "") or "？" in (x or "") else x


# «Hubei Junyao Healthy Beverage (через 均瑶润盈)», «… via its subsidiary …» — это группа, а кандидат — дочерняя
VIA = re.compile(r"\bчерез\b|\bvia\b|\bthrough\b|по линии|дочерн|subsidiar|通过|旗下", re.I)


ARTICLE = re.compile(r"/(?:19|20)\d{2}/\d{1,2}/|/(?:news|article|articles|press|blog|post|posts|story)/|\.s?html?$.*\d{5,}", re.I)


def site_like(url: str) -> bool:
    """Адрес похож на сайт компании, а не на статью: без даты и разделов «news/article/blog» в пути. Статья на
    чужом сайте («goaheadlines.org/2025/06/14/…biogrowing…») — не сайт компании (21.11 такой «сайт» не дал
    склеить дубль BioGrowing)."""
    path = re.sub(r"^https?://[^/]+", "", url or "")
    return not ARTICLE.search(path)


def _major_site(cs: list["Candidate"], foreign: set[str]) -> str:
    """Свой сайт, указанный в большинстве находок; при равенстве — первый. Площадки и новости — только если своего нет."""
    own = [c.website for c in cs if site_of(c.website) and not weak_source(c.website) and site_like(c.website)
           and site_brand(site_of(c.website)) not in foreign]
    if own:
        votes: dict[str, int] = {}
        for w in own:
            votes[site_brand(site_of(w))] = votes.get(site_brand(site_of(w)), 0) + 1
        best = max(votes, key=lambda b: (votes[b], -[site_brand(site_of(w)) for w in own].index(b)))
        # из вариантов адреса этого сайта — самый короткий (главная, а не глубокая страница)
        return min((w for w in own if site_brand(site_of(w)) == best), key=len)
    return next((c.website for c in cs if site_of(c.website) and site_brand(site_of(c.website)) not in foreign), "")


def display_name(cs: list["Candidate"]) -> str:
    """Имя объекта на экране: самое частое латинское (по нему вы ищете) и китайское рядом — «BioGrowing Co., Ltd. /
    均瑶润盈生物科技（上海）有限公司». Раньше бралось самое частое короткое, и выходило только китайское — нужный завод
    в списке было не узнать. Название группы «через дочернюю» и название, указанное у других как их группа, — не имя
    кандидата, если есть другие (19.11 BioGrowing назывался «湖北均瑶大健康饮品» — материнской компанией напитков,
    и отсев с экспертами его не узнали)."""
    groups = {norm_name(c.group) for c in cs if c.group} | {norm_name(VIA.split(c.name)[0]) for c in cs if VIA.search(c.name)}
    plain = [c for c in cs if not VIA.search(c.name) and norm_name(c.name) not in groups]
    if plain and len(plain) < len(cs):
        cs = plain + [c.model_copy(update={"name": ""}) for c in cs if c not in plain]

    def best(xs: list[str]) -> str:
        return max(xs, key=lambda x: (sum(1 for y in xs if y == x), -len(x))) if xs else ""
    def pick(xs: list[str]) -> str:
        # «через дочернюю» — никогда; название группы — только если других нет (Prinova: бренд и есть группа)
        xs = [x for x in xs if not VIA.search(x)]
        return best([x for x in xs if norm_name(x) not in groups]) or best(xs)
    lat = pick([x.split(" / ")[0].strip() for c in cs for x in [_sure(c.name)] if x.strip() and not CJK.search(x.split(" / ")[0])])
    loc = pick([x.strip() for c in cs for x in [_sure(c.local_name), _sure(c.name)] if x.strip() and CJK.search(x) and " / " not in x])
    if lat and loc and norm_name(loc) not in norm_name(lat):
        return f"{lat} / {loc}"
    return lat or loc or best([c.name for c in cs])


def group_hints(entities: list[dict[str, Any]], limit: int = 30) -> list[dict[str, Any]]:
    """Кандидаты, возможно, из одной группы: одна и та же материнская группа у нескольких или группа одного — это
    другой кандидат (Biogrowing и материнская 均瑶健康 шли отдельными, 16.11). Только подсказка: склеивает человек."""
    by_name: dict[str, str] = {}
    for e in entities:
        for x in e.get("names") or [e["name"]]:
            n = norm_name(x)
            if _name_key_ok(n):
                by_name.setdefault(n, e["id"])
    groups: dict[str, set[str]] = {}
    title: dict[str, str] = {}
    for e in entities:
        g = norm_name(re.sub(r"[（(].*?[)）]", " ", e.get("group") or ""))
        if not _name_key_ok(g):
            continue
        title.setdefault(g, e.get("group") or "")
        groups.setdefault(g, set()).add(e["id"])
        if g in by_name:
            groups[g].add(by_name[g])
    out = [{"group": title[g], "ids": sorted(ids, key=lambda i: int(i[1:]) if i[1:].isdigit() else 0)}
           for g, ids in groups.items() if len(ids) >= 2]
    return out[:limit]


LEGAL_FORMS = re.compile(r"\b(?:co|company|ltd|limited|inc|incorporated|corp|corporation|llc|plc|gmbh|sa|as|a\.?s|"
                         r"ltd\.?\s*şti|şti|san|tic|ve)\b\.?|股份有限公司|有限责任公司|有限公司|集团有限公司", re.I)


def full_name_key(x: str) -> str:
    """Название целиком без форм собственности и знаков: «By-health Co., Ltd.» и «By-Health» → «byhealth»;
    отраслевые слова (health, bio, pharma) остаются — по ним и различаются компании."""
    t = LEGAL_FORMS.sub(" ", (x or "").translate(_T2S).lower())
    return re.sub(r"[\W_]+", "", t)


def merge_by_site(entities: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """Карточки с одним и тем же СВОИМ сайтом — одна компания (сайт найден уже после склейки по названиям:
    «Shandong Focusfreda» и «山东福瑞达生物» с сайтом focusfreda.com). Сайт, общий для трёх и более карточек, — не
    сайт компании (каталог, выставка), по нему не склеиваем. Первой в группе — карточка, найденная чаще."""
    by: dict[str, list[dict[str, Any]]] = {}
    for e in entities:
        w = e.get("website") or ""
        b = site_brand(site_of(w) or "")
        if b and not weak_source(w) and site_like(w):
            by.setdefault(b, []).append(e)
    groups = []
    for b, es in by.items():
        def keys(e: dict[str, Any]) -> set[str]:
            return {k for x in e.get("names") or [e["name"]] for k in [norm_name(x)] if _name_key_ok(k)}
        # двое — склеиваем; трое — только если у каждой есть общее название с другой из группы (иначе это похоже на
        # каталог, указанный «сайтом» у разных компаний)
        # разные доменные зоны (nutraplant.com и nutraplant.net) — лишь намёк на одну компанию: склеиваем, только если
        # и названия совпадают (аудит 10.12, E07: завод и посторонний дистрибьютор слились в одну карточку)
        zones = {site_of(e.get("website") or "") for e in es}
        if len(zones) > 1 and not all(any(keys(a) & keys(b) for b in es if b is not a) for a in es):
            continue
        if len(es) == 2 or (len(es) == 3 and all(any(keys(a) & keys(b) for b in es if b is not a) for a in es)):
            es = sorted(es, key=lambda e: (-len(e.get("angles") or []), not e.get("seed")))
            groups.append([e["id"] for e in es])
    if not groups:
        return entities, 0
    return merge_entities(entities, groups), sum(len(g) - 1 for g in groups)


def merge_entities(entities: list[dict[str, Any]], merge: list[list[str]]) -> list[dict[str, Any]]:
    """Склеить кандидатов по решению человека: первый в группе вбирает названия, страницы и находки остальных."""
    by_id = {e["id"]: e for e in entities}
    gone: set[str] = set()
    for ids in merge or []:
        ids = [i for i in dict.fromkeys(ids) if i in by_id and i not in gone]
        if len(ids) < 2:
            continue
        head = by_id[ids[0]]
        for i in ids[1:]:
            e = by_id[i]
            head["names"] = list(dict.fromkeys([*(head.get("names") or [head["name"]]), *(e.get("names") or [e["name"]])]))
            head["urls"] = list(dict.fromkeys([*(head.get("urls") or []), *(e.get("urls") or [])]))[:10]
            head["angles"] = sorted(set(head.get("angles") or []) | set(e.get("angles") or []))
            head["website"] = head.get("website") or e.get("website") or ""
            head["seed"] = bool(head.get("seed") or e.get("seed"))
            head["merged"] = True
            if e.get("dossier"):  # досье склеенной карточки не теряем; разные выводы — противоречие, не «подходит»
                if not head.get("dossier"):
                    head["dossier"] = e["dossier"]
                else:
                    head.setdefault("other_dossiers", []).append({"name": e["name"], **e["dossier"]})
                    if (e["dossier"].get("fit") or "unknown") != (head["dossier"].get("fit") or "unknown"):
                        head["dossier_conflict"] = True
            gone.add(i)
    return [e for e in entities if e["id"] not in gone]


def merge_candidates(found: list[tuple[str, Candidate]], seeds: list[str] | None = None) -> list[dict[str, Any]]:
    """Склейка дублей: одно и то же имя (без форм собственности), имя-псевдоним или один сайт компании — один объект.
    found — (направление поиска, кандидат). seeds — объекты, которые дал человек (направление «ваш список»)."""
    items: list[dict[str, Any]] = []
    for s in seeds or []:
        if s.strip():
            items.append({"angle": "ваш список", "c": Candidate(name=s.strip())})
    for angle, c in found:
        if c.name.strip() and not is_junk_name(c.name):
            items.append({"angle": angle, "c": c})
    parent = list(range(len(items)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[max(ra, rb)] = min(ra, rb)

    # сначала склейка по именам; затем по официальному сайту — один сайт у двух названий (английское и китайское)
    # — одна компания. Но сайт, указанный у трёх и более РАЗНЫХ компаний, — чужой (отраслевые СМИ, выставка,
    # ассоциация, реестр: модель вписала его как «сайт»), по нему не склеиваем и в карточку не берём
    # у кого какой СВОЙ сайт (не площадка, не новость; не «сайт», указанный у трёх и более разных названий): две
    # группы с разными своими сайтами по имени не склеиваются — одна находка с перепутанным названием иначе сшивала
    # две компании (19.11 Perplexity выдал «BioGrowing / 百合生物科技», и BioGrowing склеился с Weihai Baihe)
    # «общий» сайт (выставка, СМИ, реестр) — у трёх и более РАЗНЫХ компаний; разные компании считаем по склейке
    # названий (без проверки сайтов): «BioGrowing», «均瑶润盈», «均瑤潤盈», «博瑞生物» — написания одной (21.11 из-за
    # пяти написаний biogrowing.cn сочли сайтом выставки, защита не сработала и BioGrowing снова сшился с Baihe)
    pre = list(range(len(items)))

    def pfind(i: int) -> int:
        while pre[i] != i:
            pre[i] = pre[pre[i]]
            i = pre[i]
        return i
    first: dict[str, int] = {}
    for i, it in enumerate(items):
        c = it["c"]
        for x in [c.name, c.local_name, *c.aliases]:
            for v in ([x, *[p.strip() for p in x.split(" / ")]] if x and _sure(x) else []):
                k = norm_name(v)
                if _name_key_ok(k):
                    if k in first:
                        a, b = pfind(i), pfind(first[k])
                        if a != b:
                            pre[max(a, b)] = min(a, b)
                    else:
                        first[k] = i
    brand_names: dict[str, set[int]] = {}
    for i, it in enumerate(items):
        b = site_brand(site_of(it["c"].website) or "")
        if b and not weak_source(it["c"].website):
            brand_names.setdefault(b, set()).add(pfind(i))
    root_sites: dict[int, set[str]] = {}
    for i, it in enumerate(items):
        b = site_brand(site_of(it["c"].website) or "")
        root_sites[i] = ({b} if b and not weak_source(it["c"].website) and site_like(it["c"].website)
                         and len(brand_names.get(b, ())) < 3 else set())

    members: dict[int, list[int]] = {i: [i] for i in range(len(items))}

    def join(a: int, b: int, force: bool = False) -> bool:
        ra, rb = find(a), find(b)
        if ra == rb:
            return True
        sa, sb = root_sites.get(ra, set()), root_sites.get(rb, set())
        if sa and sb and not (sa & sb) and not force:
            return False
        lo, hi = min(ra, rb), max(ra, rb)
        parent[hi] = lo
        root_sites[lo] = sa | sb
        members[lo] = members.pop(lo, [lo]) + members.pop(hi, [hi])
        return True

    def variants(x: str) -> list[str]:
        """Название и его части: «威海百合… / Weihai Baihe …» — оба; «Weihai Baihe … (Biohigh)» — и без скобок."""
        out = [x, *[p.strip() for p in x.split(" / ")]]
        out += [re.sub(r"\s*[（(][^)）]*[)）]\s*", " ", v).strip() for v in list(out)]
        return list(dict.fromkeys(v for v in out if v))

    def legal_keys(c: "Candidate") -> set[str]:
        return {f"L:{re.sub(r'[\s（）()]', '', v.translate(_T2S))}" for x in [c.name, c.local_name, *c.aliases] if _sure(x)
                for v in variants(x) if CJK.search(v) and "公司" in v and len(v) >= 8 and not re.search(r"[A-Za-z]", v)}
    item_legal = [legal_keys(it["c"]) for it in items]

    item_keys: dict[int, set[str]] = {}

    def share(k: str, r: int, cur: int, cur_keys: set[str]) -> float:
        """Доля находок карточки r, у которых есть ключ k (у настоящей компании её полное название — у большинства;
        у ошибочной находки-мостика чужое имя — у меньшинства)."""
        ms = members.get(r, [r])
        return sum(1 for j in ms if k in (cur_keys if j == cur else item_keys.get(j, set()))) / len(ms)

    def carriers(k: str, r: int, cur: int, cur_keys: set[str]) -> int:
        """Сколько находок карточки r несут ключ k: две и больше — это не случайная ошибочная находка."""
        return sum(1 for j in members.get(r, [r]) if k in (cur_keys if j == cur else item_keys.get(j, set())))

    by_key: dict[str, list[int]] = {}
    for i, it in enumerate(items):
        c = it["c"]
        keys = {f"n:{norm_name(v)}" for x in [c.name, c.local_name, *c.aliases] if _sure(x)
                for v in variants(x) if _name_key_ok(norm_name(v))}
        # название целиком (как написано, без знаков): две находки «By-Health» — одна компания, хотя после снятия
        # общих слов остаётся «by» (20.11 две такие карточки не склеились)
        keys |= {f"x:{full}" for x in [c.name, c.local_name, *c.aliases] if _sure(x)
                 for v in variants(x) for full in [full_name_key(v)] if len(full) >= 6}
        for x in [c.name, c.local_name, *c.aliases]:  # одно ядро названия в одном городе — одна компания
            if not _sure(x):
                continue
            core, city = cn_core_city(x, c.location)
            if city and len(core) >= 2:
                keys.add(f"c:{core}@{city}")
        # полное китайское юридическое название, совпавшее до знака («南京泽朗生物科技有限公司» с двумя сайтами), —
        # одна компания и при разных сайтах: в Китае оно уникально
        # при разных сайтах — только если обе стороны сами и есть эта компания (все их находки с этим юрназванием),
        # а не карточка другой компании, к которой ошибочная находка приписала чужое юрназвание
        for k in sorted(item_legal[i]):
            if k in by_key:
                h = by_key[k][0]
                if not join(i, h):
                    pure = all(sum(k in item_legal[j] for j in members.get(r, [r])) / len(members.get(r, [r])) > 0.5
                               for r in (find(i), find(h)))
                    if pure:
                        join(i, h, force=True)
            else:
                by_key[k] = [i]
        for k in sorted(keys):
            holders = by_key.setdefault(k, [])
            # длинное латинское название целиком («Anhui Kangbote Health Food») — одна компания и при двух сайтах;
            # короткое ядро («百合», «ytbio») при разных сайтах не склеивает — через него ошибочная находка сшивала
            # чужие компании
            # (китайское название целиком сюда не входит: ошибочная находка часто пишет точное юрназвание ЧУЖОЙ
            # компании — для него правило «обе стороны сами эта компания» выше)
            strong = not CJK.search(k) and ((k.startswith("n:") and len(k) >= 14) or (k.startswith("x:") and len(k) >= 10))
            done = False
            for h in holders:
                if join(i, h):
                    done = True
                elif strong and all(share(k, r, i, keys) > 0.5 or carriers(k, r, i, keys) >= 2 for r in (find(i), find(h))):
                    # при разных сайтах — только если обе стороны сами и есть эта компания (у всех их находок это
                    # название), а не карточка другой компании, к которой ошибочная находка приписала чужое имя
                    done = join(i, h, force=True) or done
            if not done:
                holders.append(i)
        item_keys[i] = keys
    site_groups: dict[str, set[int]] = {}
    for i, it in enumerate(items):
        site = site_brand(site_of(it["c"].website) or "")
        if site:
            site_groups.setdefault(site, set()).add(find(i))
    # чужой — у трёх и более групп после склейки, если это и по названиям разные компании (см. brand_names)
    foreign = {st for st, g in site_groups.items() if len(g) >= 3 and len(brand_names.get(st, g)) >= 3}
    def name_keys(r: int) -> set[str]:
        return {k for j in members.get(r, [r]) for k in item_keys.get(j, set()) if not k.startswith("c:")}

    by_site: dict[str, list[int]] = {}
    for i, it in enumerate(items):
        site = site_brand(site_of(it["c"].website) or "")
        # статья на новостном сайте или карточка площадки — не сайт компании: две компании из статей одного издания
        # иначе склеивались в одну карточку
        if site and site not in foreign and not weak_source(it["c"].website) and site_like(it["c"].website):
            full = site_of(it["c"].website)
            for h in by_site.get(site, []):
                # тот же сайт — одна компания; разные доменные зоны (nutraplant.com и nutraplant.net) — только при
                # общем названии, как и в поздней склейке merge_by_site (аудит 13.12, S05)
                if site_of(items[h]["c"].website) == full or name_keys(find(i)) & name_keys(find(h)):
                    join(i, h)
                    break
            by_site.setdefault(site, []).append(i)
    groups: dict[int, list[int]] = {}
    for i in range(len(items)):
        groups.setdefault(find(i), []).append(i)
    out = []
    for n, (root, idx) in enumerate(sorted(groups.items()), 1):
        cs = [items[i]["c"] for i in idx]
        angles = sorted({items[i]["angle"] for i in idx})
        seed = next((c.name for i, c in zip(idx, cs) if items[i]["angle"] == "ваш список"), "")
        names = list(dict.fromkeys(x for c in cs for x in [c.name, c.local_name, *c.aliases] if x))
        main = seed or display_name(cs)
        ev = next((c for c in cs if c.url and c.quote), None)
        out.append({
            "id": f"O{n}", "name": main, "names": names,
            # свой сайт важнее карточки площадки или новости: иначе после склейки оставалась карточка Alibaba,
            # а сайт компании терялся
            # сайт — тот, что указан в большинстве находок (не площадка и не общий): 21.11 у Sirio стоял сайт
            # другой фармкомпании из одной находки, и отсев читал чужой сайт
            "website": _major_site(cs, foreign),
            "location": next((c.location for c in cs if c.location), ""),
            "group": re.sub(r"\s*[（(][^)）]*[)）]", "", next((c.group for c in cs if c.group), "")).strip(),
            "angles": angles, "seed": bool(seed),
            "url": ev.url if ev else next((c.url for c in cs if c.url), ""),
            "urls": list(dict.fromkeys(c.url for c in cs if c.url.startswith(("http://", "https://"))))[:6],
            "quote": ev.quote if ev else "", "why": next((c.why for c in cs if c.why), ""),
            "merged": len(set(norm_name(c.name) for c in cs)) > 1,
        })
    return out


def completeness(entities: list[dict[str, Any]], n_angles: int) -> dict[str, Any]:
    """Насколько список полон — по «повторным поимкам» (оценка Chao1): если разные направления поиска находят одних и
    тех же, неизвестных осталось мало; если почти каждый найден одним направлением — список далёк от полного."""
    counts = [len([a for a in e["angles"] if a != "ваш список"]) for e in entities]
    counts = [c for c in counts if c > 0]
    s_obs = len(counts)
    if not s_obs or n_angles < 2:
        return {"found": s_obs, "estimate": None, "share": None}
    f1 = sum(1 for c in counts if c == 1)
    f2 = sum(1 for c in counts if c == 2)
    est = s_obs + (f1 * f1 / (2 * f2) if f2 else f1 * (f1 - 1) / 2)
    est = max(est, s_obs)
    return {"found": s_obs, "estimate": round(est), "share": round(s_obs / est, 2) if est else None,
            "singletons": f1, "doubles": f2}


def is_knockout(a: Attribute) -> bool:
    """Есть ли у признака отсева правило исключения (иначе это предпочтение, а не условие)."""
    k = (a.knockout or "").strip().lower()
    return bool(k) and k not in ("-", "—", "none", "n/a", "нет данных", "не найдено")


def _screen_rule(a: Attribute) -> str:
    if is_knockout(a):
        return f"excluded if: {a.knockout}"
    return "a PREFERENCE, not a requirement — never \"fail\": \"pass\" if the page confirms it, else \"unclear\""


def accepted_checks(checks: list[ScreenCheck]) -> list[ScreenCheck]:
    """Оценки признаков, как их принимает программа: «подходит» по карточке площадки, пресс-релизу или новости и
    «подходит» по проекту («планирует», «строится») — «не выяснено». По ним и строится всё дальше: карточка,
    «требуют проверки», «почти подтверждённые» (раньше там стояли исходные «подходит», а итог был «не выяснено»)."""
    out = []
    for c in checks:
        if c.verdict == "pass" and ((c.url and weak_source(c.url)) or PLANNED.search(f"{c.value} {c.quote}")):
            out.append(c.model_copy(update={"verdict": "unclear"}))
        else:
            out.append(c)
    return out


def screen_decide(checks: list[ScreenCheck], attrs: list[Attribute]) -> tuple[str, str]:
    """Отсев: кандидат исключается только при явном «не подходит» хотя бы по одному признаку отсева — с дословной
    цитатой источника (отсутствие сведений — «нет данных», «не найдено» — не повод исключать); все «подходит» —
    проходит; иначе — сомнительный (не выбрасывается). Найдена ли цитата на странице, проверяет программа после."""
    want = {a.id for a in attrs if a.screen}
    # признак отсева без правила исключения — «предпочтение»: исключить по нему нельзя, подтверждённый только
    # поднимает кандидата в списке (16.11 трое исключены за «сырьё закупает», а по заданию это не условие)
    hard = {a.id for a in attrs if a.screen and is_knockout(a)}
    got = {c.attr: c for c in checks if c.attr in want}
    # «подходит» только с опорой на сайт компании или документ: карточка B2B-площадки, пресс-релиз, новость или
    # —  не подтверждение (16.11 так «подходили» Alibaba-карточки и платный пресс-релиз)
    weak = [c for c in got.values() if c.verdict == "pass" and c.url and weak_source(c.url)]
    for c in weak:
        got[c.attr] = c.model_copy(update={"verdict": "unclear"})
    # признаки посредника в ответе — кандидат не «подходит», пока это не прояснено (Junzhao: «partner facility»)
    # итог отсева согласован с проверками по условиям: понизить «подходит» можно только дословной цитатой со
    # страницы (не пересказом модели) — 17.11 BioGrowing прошёл все пять проверок и стал «не выяснено» по «value»
    middleman = next((c for c in checks if len(c.quote.strip()) >= 8 and INTERMEDIARY.search(c.quote)), None)
    # 5. проект — не производство: «планирует», «строится», «будет введена» (17.11 晨光: линии только в планах)
    planned = [c for c in got.values() if c.verdict == "pass" and PLANNED.search(f"{c.value} {c.quote}")]
    for c in planned:
        got[c.attr] = c.model_copy(update={"verdict": "unclear"})
    fails = [c for c in got.values() if c.attr in hard and c.verdict == "fail" and len(c.quote.strip()) >= 8
             and not UNKNOWN.search(c.value or "") and not UNKNOWN.search(c.quote)]
    if fails:
        names = {a.id: a.name for a in attrs}
        return "fail", "; ".join(f"{names.get(c.attr, c.attr)}: {c.value or c.quote}"[:200] for c in fails)
    need = hard or want  # подходит — подтверждены все условия (а нет условий — все отмеченные признаки)
    if middleman is not None:
        src = f" ({domain(middleman.url)})" if middleman.url and domain(middleman.url) else ""
        return "unclear", f"не выяснено: признаки посредника — «{middleman.quote[:120]}»{src}"
    if need and all(got.get(a) and got[a].verdict == "pass" for a in need):
        return "pass", ""
    unclear = [a.name for a in attrs if a.id in need and not (got.get(a.id) and got[a.id].verdict == "pass")]
    why = "не выяснено: " + ", ".join(unclear)
    if weak and any(c.attr in need for c in weak):
        why += " (подтверждено только площадкой, новостью или пресс-релизом)"
    if planned and any(c.attr in need for c in planned):
        why += " (в источнике — проект или строительство, а не действующее производство)"
    return "unclear", why


# ---------------------------------------------------------------------------------------------------- числа и единицы

SCALE = [
    (r"亿", 1e8), (r"万", 1e4), (r"千", 1e3),
    (r"млрд|миллиард\w*|billion|bn\b", 1e9), (r"млн|миллион\w*|million|mln\b|mio\b", 1e6),
    (r"тыс\.?|тысяч\w*|thousand", 1e3),
]
# «5k», «2M», «3B» — с учётом регистра: «5 m» — скорее метры, а «M»/«B» — миллионы и миллиарды (аудит D-01: раньше
# суффиксы не срабатывали вовсе — «5k отзывов» читалось как 5)
SCALE_CASE = [(r"[kK]\b", 1e3), (r"M\b|mn\b", 1e6), (r"B\b", 1e9)]
NUM = re.compile(r"[-+]?\d[\d\s  ,.'’]*")
YEAR_AFTER = re.compile(r"\s*(?:г\.|гг?\b|год\w*|years?\b|年)", re.I)
YEAR_BEFORE = re.compile(r"(?:^|[\s(])(?:в|во|за|с|на|к|по|in|since|by|as\s+of|of)\s*$", re.I)


TOKEN = re.compile(r"[-+]?\d[\d,.'’]*")


def _grouped(raw: str) -> bool:
    """Пробелы в числе — разряды («11 000», «242 774,46»): после первой группы (1–3 цифры) — ровно по три цифры.
    «2023 2000» — два числа, а не 20 232 000."""
    for item in re.split(r"\s*[,;]\s+", raw.strip()):
        toks = item.split()
        if len(toks) > 1 and not (re.fullmatch(r"[-+]?\d{1,3}", toks[0])
                                  and all(re.fullmatch(r"\d{3}(?:[.,]\d*)?", x) for x in toks[1:])):
            return False
    return True


def _number_at(t: str, pos: int) -> re.Match | None:
    m = NUM.search(t, pos)
    if m and not _grouped(m.group(0)):
        m = TOKEN.match(t, m.start())
    return m


def _is_year(t: str, m: re.Match) -> bool:
    """«в 2023 г. 50 т/год» — 2023 тут год, а не значение (аудит D-01): пропускаем, если дальше есть ещё число."""
    raw = m.group(0).strip()
    if not re.fullmatch(r"(19|20)\d\d", raw) or not NUM.search(t, m.end()):
        return False
    return bool(YEAR_AFTER.match(t, m.end()) or YEAR_BEFORE.search(t[:m.start()])
                or re.match(r"\s*[:)]", t[m.end():]))


@functools.lru_cache(maxsize=65536)
def parse_number(text: str) -> float | None:
    """Первое число в тексте с учётом множителей: «25亿粒» → 2.5e9, «242 774,46万» → 2.4277446e9,
    «11 000 т/год» → 11000, «1,9 млрд» → 1.9e9, «5k» → 5000. Диапазон «38–40» → середина; перечисление
    «30, 60, 90» — наибольшее; год перед значением («в 2023 г. 50 т») пропускается. Не нашлось — None."""
    t = (text or "").replace(" ", " ").replace(" ", " ")
    m = _number_at(t, 0)
    while m and _is_year(t, m):
        m = _number_at(t, m.end())
    if not m:
        return None
    raw = m.group(0).strip()
    rng = re.match(r"\s*[-–—~～]\s*(\d[\d\s,.]*)", t[m.end():])
    # «2,428 млрд» — запятая дробная (по-русски с множителем тысячи не пишут); «242,774.46万» — разряды
    ru_scale = re.match(r"\s*(млрд|млн|тыс|миллиард|миллион|тысяч)", t[m.end():].lower())
    items = [x for x in re.split(r"\s*[,;]\s+", raw) if x.strip(" ,.")]
    if len(items) > 1:  # «30, 60, 90 шт» — перечисление, а не разряды (было 306 090)
        vals = [v for v in (_num(x, decimal_comma=bool(ru_scale)) for x in items) if v is not None]
        val = max(vals) if vals else None
    else:
        val = _num(raw, decimal_comma=bool(ru_scale))
    if val is None:
        return None
    end = m.end()
    if rng:
        hi = _num(rng.group(1), decimal_comma=bool(ru_scale))
        if hi is not None and hi >= val:
            val = (val + hi) / 2
        end += rng.end()
    raw_tail = t[end:end + 14]
    tail = raw_tail.lower()
    for pat, mult in SCALE:
        if re.match(r"\s*(" + pat + ")", tail):
            return val * mult
    for pat, mult in SCALE_CASE:
        if re.match(r"\s*(" + pat + ")", raw_tail):
            return val * mult
    return val


def _num(raw: str, decimal_comma: bool = False) -> float | None:
    s = re.sub(r"[\s'’]", "", raw).strip(".,")
    if decimal_comma and s.count(",") == 1 and "." not in s:
        s = s.replace(",", ".")
    if not s:
        return None
    if "," in s and "." in s:  # 1,234.5 или 1.234,5 — разделитель дроби — последний
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "," in s:
        parts = s.split(",")
        if len(parts) > 2 and any(len(x) != 3 for x in parts[1:]) and all(x.isdigit() for x in parts):
            return float(max(int(x) for x in parts))  # «30,60,90» — перечисление, а не разряды
        s = s.replace(",", "") if len(parts) > 2 or (len(parts[-1]) == 3 and len(parts[0]) <= 3 and parts[0] != "0") \
            else s.replace(",", ".")
    elif s.count(".") > 1:
        s = s.replace(".", "")
    try:
        return float(s)
    except ValueError:
        return None


UNIT_KIND = [
    # 05.12: «422 млрд иен/год» (выручка LION) не узнавалась как деньги и легла в колонку «число отзывов» — шкала
    # стала 0…4,2·10¹¹, у остальных 0, LION — первый
    ("money", r"юан|yuan|rmb|cny|¥|\$|usd|руб|rub|eur|€|元|долл|dollar|иен|йен|\byen\b|jpy|円|\bвон\b|\bwon\b|krw|₩|"
              r"원\b|лир[аы]?\b|lira|\btry\b|₺|\btl\b|фунт|£|gbp|рупи|inr|₹|twd|ntd|台币|hkd|франк|chf|злот|pln"),
    ("reviews", r"отзыв|review|クチコミ|口コミ|レビュー|리뷰|후기|评价|评论|оцен(?:ок|ки|ка)"),
    ("people", r"клиент|покупател|customer|пользовател|\busers?\b|подписчик|follower|фолловер|顧客|お客様|顾客|用户|"
               r"고객|팔로워"),
    ("place", r"\bместо\b|\bместа\b|место в|\d\s*位|\brank(?:ed)?\s*#?\s*\d|№\s*\d|순위"),
    ("mass", r"тонн|\bт\b|\btons?\b|\bt/|吨|\bкг\b|\bkg\b|килограмм"),
    ("volume", r"литр|\bл\b|\blit|升|\bm3\b|м3|куб"),
    ("area", r"м²|м2|\bm2\b|sq\.? ?m|平方米|кв\.? ?м|акр|\bmu\b|亩"),
    ("count", r"капсул|таблет|\bшт|pcs|pieces|units?\b|粒|片|袋|盒|瓶|упак|\bуп\b|bottle|флакон|\bcaps|tablet|softgel|"
              r"саше|sachet|стик|stick|пакет|доз|dose|件"),
]
UNIT_PERIOD = [("day", r"сут|в день|/день|per day|/day|daily|日产|每天|每日|/日"),
               ("month", r"в месяц|/мес|per month|/month|monthly|每月|月产"),
               ("half", r"полугод|half[- ]year|半年"),
               ("year", r"в год|/год|годов|per year|/year|annual|yearly|年产|/年|每年|p\.?a\.?")]


def unit_class(text: str) -> tuple[str | None, str | None]:
    """Вид величины (штуки, тонны, деньги, объём, площадь) и период (сутки, месяц, полугодие, год) по тексту
    значения и единицы. Не распознано — None."""
    t = (text or "").lower()
    kind = next((k for k, pat in UNIT_KIND if re.search(pat, t)), None)
    period = next((k for k, pat in UNIT_PERIOD if re.search(pat, t)), None)
    return kind, period


MASS_KG = re.compile(r"\bкг\b|\bkg\b|килограмм|公斤|千克")
MASS_T = re.compile(r"тонн|\bт\b|\btons?\b|\bt/|\bt\b|吨")


def mass_factor(text: str) -> float | None:
    """Множитель к килограммам: тонны — 1000, кг — 1; не масса или не распознано — None (аудит 10.12, E08:
    «1 т/год» проигрывал «500 кг/год», а «100 кг» и «100 т» считались совпадающими)."""
    t = (text or "").lower()
    if MASS_KG.search(t):
        return 1.0
    if MASS_T.search(t):
        return 1000.0
    return None


def column_kind(attr: "Attribute", cells: list[dict[str, Any]]) -> str | None:
    """Вид величины колонки: у признака, а если он не распознан — самый частый среди ячеек (если он у большинства
    распознанных). Иначе в одну шкалу шли отзывы, цены, подписчики и выручка."""
    want = unit_class(f"{attr.unit} {attr.name}")[0]
    if want or attr.kind != "number":
        return want
    kinds = [k for c in cells if c and (c.get("value") or "").strip()
             for k in [unit_class(f"{c.get('value', '')} {c.get('unit', '')}")[0]] if k]
    if not kinds:
        return None
    top = max(set(kinds), key=kinds.count)
    return top if kinds.count(top) * 2 > len(kinds) else None


def comparable(attr: "Attribute", cell: dict[str, Any], kind: str | None = None) -> bool:
    """Число ячейки можно сравнивать с другими в колонке: вид величины и период — как у признака (если оба
    распознаны). «120 млн юаней/год» в колонке «млн капсул/год» или «1 亿粒/сутки» — несопоставимо. kind — вид
    величины колонки (column_kind), если у признака он не распознан."""
    if attr.kind != "number":
        return True
    want = unit_class(f"{attr.unit} {attr.name}")
    if not want[0] and kind:
        want = (kind, want[1])
    got = unit_class(f"{cell.get('value', '')} {cell.get('unit', '')}")
    if want[0] and got[0] and want[0] != got[0]:
        return False
    if want[1] and got[1] and want[1] != got[1]:
        return False
    return True


def number_of(cell: dict[str, Any]) -> float | None:
    return parse_number(f"{cell.get('value', '')} {cell.get('unit', '')}".strip())


YES = re.compile(r"^\s*(да|есть|имеется|yes|true|y\b|有|是|подтвержд|available|certified)", re.I)
# «Не только своя фабрика, но и…», «Не менее двух фабрик» — это «да», а не «нет» (аудит D-02)
NOT_ONLY = re.compile(r"^\s*(не\s+только|не\s+менее|не\s+меньше|не\s+лишь|not\s+only|at\s+least|no\s+less\s+than|"
                      r"no\s+fewer\s+than)\b", re.I)
NO = re.compile(r"^\s*(нет|отсутств|no\b|false|n\b|无|否|не\s)", re.I)
# «нет данных», «не найдено», «n/a» — это «неизвестно», а не «нет»
UNKNOWN = re.compile(r"нет\s+данных|нет\s+сведений|не\s+найден|не\s+указан|не\s+раскрыт|неизвест|не\s+выяснен|"
                     r"\bn/?a\b|unknown|not\s+(found|disclosed|available|stated)|未知|不详", re.I)


def parse_bool(text: str) -> bool | None:
    if UNKNOWN.search(text or ""):
        return None
    if YES.search(text or "") or NOT_ONLY.search(text or ""):
        return True
    if NO.search(text or ""):
        return False
    return None


@functools.lru_cache(maxsize=65536)
def parse_date(text: str) -> float | None:
    """Дата как число (год + доля): 15.03.2026, 2026-03-15, 2026年3月, «март 2026», просто год."""
    t = text or ""
    m = re.search(r"(\d{4})[-./年](\d{1,2})(?:[-./月](\d{1,2}))?", t)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3) or 1)
        return y + (mo - 1) / 12 + (d - 1) / 365
    m = re.search(r"(\d{1,2})[./](\d{1,2})[./](\d{4})", t)
    if m:
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        return y + (mo - 1) / 12 + (d - 1) / 365
    m = re.search(r"\b(19|20)\d{2}\b", t)
    return float(m.group(0)) if m else None


def list_items(text: str) -> list[str]:
    return [x.strip() for x in re.split(r"[,;/、，；\n]|\s+и\s+|\s+and\s+", text or "") if x.strip()]


def values_agree(a: dict[str, Any], b: dict[str, Any], kind: str) -> bool:
    """Совпадают ли два значения ячейки (после приведения): числа — в пределах 2%, да/нет, даты — до месяца,
    списки — общая часть не меньше половины, текст — одинаковый после упрощения или одно содержит другое."""
    va, vb = (a.get("value") or "").strip(), (b.get("value") or "").strip()
    if not va or not vb:
        return False
    if kind == "number":
        x, y = number_of(a), number_of(b)
        if x is None or y is None:
            return plain(va) == plain(vb)
        fa = mass_factor(f"{va} {a.get('unit', '')}")
        fb = mass_factor(f"{vb} {b.get('unit', '')}")
        if fa and fb:
            x, y = x * fa, y * fb
        return abs(x - y) <= 0.02 * max(abs(x), abs(y), 1e-9)
    if kind == "bool":
        return parse_bool(va) is not None and parse_bool(va) == parse_bool(vb)
    if kind == "date":
        x, y = parse_date(va), parse_date(vb)
        return x is not None and y is not None and abs(x - y) < 1 / 12
    if kind == "list":
        sa, sb = {plain(i) for i in list_items(va)}, {plain(i) for i in list_items(vb)}
        return bool(sa and sb) and len(sa & sb) >= 0.5 * min(len(sa), len(sb))
    pa, pb = plain(va), plain(vb)
    return pa == pb or (min(len(pa), len(pb)) >= 4 and (pa in pb or pb in pa))


# ---------------------------------------------------------------------------------------------------- цитаты и источники

def find_quote(text: str, quote: str) -> int:
    """Где цитата в тексте страницы (уже упрощённом — links.plain). Дословно или почти (≥80% кусков по 10 знаков
    подряд, для китайского и опечаток в пробелах). Не нашлась — -1."""
    q = plain(quote)
    if len(q) < 6 or not text:
        return -1
    i = text.find(q)
    if i >= 0:
        return i
    q2 = re.sub(r"\s+", "", q)
    t2 = re.sub(r"\s+", "", text)
    if len(q2) >= 6 and q2 in t2:
        return max(0, text.find(q2[:6]))
    step = 10
    chunks = [q2[k:k + step] for k in range(0, max(1, len(q2) - step + 1), step)] or [q2]
    hits = [t2.find(c) for c in chunks]
    ok = [h for h in hits if h >= 0]
    if len(ok) >= 0.8 * len(chunks) and len(chunks) >= 2 and max(ok) - min(ok) < len(q2) * 3:
        return max(0, text.find(chunks[hits.index(ok[0])][:6]))
    return -1


def numbers_in(text: str) -> list[float]:
    """Все числа текста с множителями (万/亿, млн, billion…)."""
    t = text or ""
    out = []
    # с начала каждой группы цифр: «в 2024, 500 млн» — и 2024, и 500 млн (одно регулярное выражение склеило бы их)
    for m in re.finditer(r"(?<![\d.,])\d", t):
        v = parse_number(t[m.start():m.start() + 60])
        if v is not None:
            out.append(v)
    return out


NEGATION = re.compile(
    r"\b(?:not|never|without|cannot|neither|nor)\b|n['’]t\b|\bno\b(?![.\s]*\d)|(?<![\w-])(?:не|нет|без|ни)(?![\w-])"
    r"|不是|并非|并未|未获|未取得|未通过|没有|不具备|不提供|不接受|无(?:资质|认证|生产|工厂)", re.I)


def quote_supports(attr: Attribute, value: str, unit: str, quote: str) -> bool:
    """Цитата действительно опора значения: не обрывок из пары слов («softgel» есть на любой странице завода), а для
    чисел и дат — то же число (с учётом 万/亿, млн) или тот же год есть в самой цитате."""
    q = re.sub(r"\s+", "", plain(quote))
    if len(q) < (4 if CJK.search(q) else 12):
        return False
    if attr.kind == "number":
        v = parse_number(f"{value} {unit}".strip())
        if v is None:
            return True
        return any(abs(n - v) <= 0.02 * max(abs(n), abs(v), 1e-9) for n in numbers_in(quote))
    if attr.kind == "date":
        v = parse_date(value)
        if v is None:
            return True
        years = {int(y) for y in re.findall(r"(?<!\d)((?:19|20)\d{2})(?!\d)", quote)}
        return int(v) in years
    if attr.kind == "bool" and parse_bool(value) is True and NEGATION.search(quote):
        return False  # «да», а в цитате отрицание: модель могла прочитать «не сертифицирован» как «да» (аудит F03)
    return True


def context_at(text: str, pos: int, width: int = 260) -> str:
    if pos < 0:
        return ""
    a = max(0, pos - width)
    return ("…" if a else "") + text[a:pos + width].strip() + ("…" if pos + width < len(text) else "")


DOC_SITES = ("cninfo.com.cn", "szse.cn", "sse.com.cn", "hkexnews.hk", "hkex.com.hk", "bse.cn", "neeq.com.cn",
             "sec.gov", "nsf.org", "samr.gov.cn", "nmpa.gov.cn", "gov.cn", "fda.gov", "ema.europa.eu", "brcgs.com",
             "fssc.com", "fssc22000.com", "iso.org", "sgs.com", "tuv.com", "intertek.com", "bureauveritas.com",
             "eaeunion.org", "fsa.gov.ru", "gov.ru", "europa.eu", "who.int", "usp.org")


def source_kind(url: str, website: str = "") -> str:
    """Уровень источника по адресу: document — биржевые отчёты, госреестры, сертификационные базы; official — сайт
    самой компании; secondary — остальное (новости, каталоги, площадки)."""
    d = domain(url)
    host = (urlsplit(url if "://" in url else "http://" + url).hostname or "").lower()
    if any(host == s or host.endswith("." + s) for s in DOC_SITES) or d.endswith(".gov") or ".gov." in host:
        return "document"
    if website and d and d == domain(website):
        return "official"
    return "secondary"


def excerpts(text: str, words: list[str], budget: int = 9000, window: int = 700) -> str:
    """Куски страницы, где больше всего слов признаков и названия объекта (целиком страницы моделям не отдаём —
    дорого): окна по window знаков, лучшие по числу совпадений, в порядке страницы, всего не больше budget."""
    if not text:
        return ""
    if len(text) <= budget:
        return text
    ws = [plain(w) for w in words if len(plain(w)) >= 2]
    wins = []
    for k in range(0, len(text), window // 2):
        chunk = text[k:k + window]
        score = sum(chunk.count(w) for w in ws) + (1 if re.search(r"\d", chunk) else 0) * 0.1
        if score > 0.1:
            wins.append((score, k))
    if not wins:
        return text[:budget]
    wins.sort(key=lambda x: -x[0])
    picked: list[int] = []
    used = 0
    for _, k in wins:
        if any(abs(k - p) < window for p in picked):
            continue
        picked.append(k)
        used += window
        if used >= budget:
            break
    return "\n…\n".join(text[k:k + window] for k in sorted(picked))


def drop_repeats(texts: list[tuple[str, str]], chunk: int = 240, share: float = 0.6) -> tuple[list[tuple[str, str]], int]:
    """Убирает из отрывков страниц одного объекта куски, которые уже были на предыдущих страницах (меню, подвал,
    «о компании», баннеры повторяются на каждой странице сайта). Первое появление остаётся — сведения не теряются.
    Возвращает (отрывки, сколько знаков убрано)."""
    seen: set[str] = set()
    out: list[tuple[str, str]] = []
    removed = 0

    def shingles(s: str) -> set[str]:
        w = s.split()
        return {" ".join(w[i:i + 6]) for i in range(max(1, len(w) - 5))} if w else set()

    for url, text in texts:
        parts, keep = re.split(r"(\n…\n)", text), []
        for part in parts:
            if part == "\n…\n":
                keep.append(part)
                continue
            words, buf, pieces = part.split(" "), [], []
            for w in words:  # куски по ~chunk знаков по границам слов
                buf.append(w)
                if sum(len(x) + 1 for x in buf) >= chunk:
                    pieces.append(" ".join(buf))
                    buf = []
            if buf:
                pieces.append(" ".join(buf))
            for p in pieces:
                sh = shingles(p)
                if sh and len(p) >= 60 and len(sh & seen) >= share * len(sh):
                    removed += len(p) + 1
                    continue
                seen |= sh
                keep.append(p)
        joined = re.sub(r"(\n…\n)+", "\n…\n", " ".join(keep).replace(" \n…\n ", "\n…\n")).strip()
        if joined.strip("…\n "):
            out.append((url, joined))
    return out, removed


def sha(text: str) -> str:
    return hashlib.sha1((text or "").encode("utf-8", "ignore")).hexdigest()[:16]


def match_attr(key: str, attrs: list[Attribute]) -> Attribute | None:
    k = (key or "").strip()
    for a in attrs:
        if a.id.lower() == k.lower():
            return a
    pk = plain(k)
    for a in attrs:
        if plain(a.name) == pk or (len(pk) >= 4 and (pk in plain(a.name) or plain(a.name) in pk)):
            return a
    m = re.match(r"^a?(\d+)$", k.lower())
    if m and 0 < int(m.group(1)) <= len(attrs):
        return attrs[int(m.group(1)) - 1]
    return None


def resolve_cell(attr: Attribute, options: list[dict[str, Any]]) -> dict[str, Any]:
    """Итог ячейки по вариантам (поиск и две модели): каждый вариант — значение, ссылка, цитата и найдена ли цитата
    на странице (found) с уровнем источника (kind).
      — проверенные варианты (цитата найдена) согласны между собой → подтверждено, уровень — лучшего источника;
      — проверенные расходятся → спор (решает совет);
      — проверенных нет: непроверенные согласны или он один → «не подтверждено»; расходятся → спор;
      — значений нет → «не найдено»."""
    opts = [o for o in options if (o.get("value") or "").strip()]
    if not opts:
        return {"status": "none", "value": "", "options": options}
    if attr.kind == "bool":  # «True», «true», «да — заявлен собственный завод…» → «да» / «нет»
        for o in opts:
            b = parse_bool(o["value"])
            if b is not None:
                o["value"] = "да" if b else "нет"
    verified = [o for o in opts if o.get("found")]
    pool = verified or opts
    rank = {"document": 0, "official": 1, "secondary": 2}
    if attr.kind in ("text", "list"):
        # текст и списки не спорят: разные слова об одном и том же — не противоречие. Текст — лучший источник;
        # список — объединение пунктов (из проверенных вариантов, а если таких нет — из всех)
        best = sorted(pool, key=lambda o: (rank.get(o.get("kind", ""), 3), -len(o.get("quote") or "")))[0]
        value = best["value"]
        if attr.kind == "list":
            items: list[str] = []
            seen: set[str] = set()
            for o in sorted(pool, key=lambda o: rank.get(o.get("kind", ""), 3)):
                for it in list_items(o["value"]):
                    k = plain(it)
                    if k and k not in seen:
                        seen.add(k)
                        items.append(it)
            value = ", ".join(items)[:600]
        return {"status": best.get("kind", "secondary") if verified else "unverified", "value": value,
                "unit": best.get("unit", ""), "as_of": best.get("as_of", ""), "url": best.get("url", ""),
                "quote": best.get("quote", ""), "context": best.get("context", ""),
                "agree": len(pool), "of": len(opts), "options": opts, "merged": attr.kind == "list" and len(pool) > 1}
    groups: list[list[dict[str, Any]]] = []
    for o in pool:
        for g in groups:
            if values_agree(g[0], o, attr.kind):
                g.append(o)
                break
        else:
            groups.append([o])
    if len(groups) > 1:
        # документ (отчёт, реестр, сертификат) против сайта или вторичного источника — документ надёжнее, судьи не
        # нужны. Проверенная цитата обязательна у обоих; равные по уровню источники по-прежнему решает совет
        if verified:
            top = [g for g in groups if any(o.get("kind") == "document" for o in g)]
            if len(top) == 1:
                g = top[0]
                best = next(o for o in g if o.get("kind") == "document")
                return {"status": "document", "value": best["value"], "unit": best.get("unit", ""),
                        "as_of": best.get("as_of", ""), "url": best.get("url", ""), "quote": best.get("quote", ""),
                        "context": best.get("context", ""), "agree": len(g), "of": len(opts), "options": opts,
                        "auto": "выбран документ: он надёжнее сайта и вторичных источников"}
        return {"status": "disputed", "value": "", "options": opts}
    g = groups[0]
    best = sorted(g, key=lambda o: rank.get(o.get("kind", ""), 3))[0]
    status = best.get("kind", "secondary") if verified else "unverified"
    return {"status": status, "value": best["value"], "unit": best.get("unit", ""), "as_of": best.get("as_of", ""),
            "url": best.get("url", ""), "quote": best.get("quote", ""), "context": best.get("context", ""),
            "agree": len(g), "of": len(opts), "options": opts}


# ---------------------------------------------------------------------------------------------------- ранг

def _cell_value(attr: Attribute, cell: dict[str, Any], kind: str | None = None) -> Any:
    """Разобранное значение ячейки для сравнения: число, дата (год с долей), да/нет, пункты списка; нет — None."""
    if not cell or cell.get("status") in (None, "none", "disputed") or not (cell.get("value") or "").strip():
        return None
    v = cell["value"]
    if attr.kind == "number":  # другая величина или период («млн юаней», «в сутки») в ранг не идёт
        # «0 отзывов найдено / нет данных», «число отзывов не найдено» — неизвестно, а не ноль
        if UNKNOWN.search(f"{v} {cell.get('unit', '')}"):
            return None
        if not comparable(attr, cell, kind):
            return None
        x = parse_number(f"{v} {cell.get('unit', '')}")
        f = mass_factor(f"{v} {cell.get('unit', '')}")
        if x is not None and f is not None:  # масса — в единицах признака (или в кг), чтобы т и кг шли в одну шкалу
            x = x * f / (mass_factor(f"{attr.unit} {attr.name}") or 1.0)
        return x
    if attr.kind == "date":
        return parse_date(v)
    if attr.kind == "bool":
        return parse_bool(v)
    if attr.kind == "list":
        return [plain(i) for i in list_items(v)] or None
    return None


def _col_stats(attr: Attribute, values: list[Any]) -> tuple[float, float] | int | None:
    """Что нужно знать о столбце для оценки ячейки: (мин, макс) чисел и дат, наибольшая длина списка."""
    vals = [x for x in values if x is not None]
    if not vals:
        return None
    if attr.kind in ("number", "date"):
        return (min(vals), max(vals))
    if attr.kind == "list":
        return max(len(x) for x in vals)
    return None


def _score(attr: Attribute, x: Any, stats: Any) -> float | None:
    if x is None:
        return None
    if attr.kind == "bool":
        return float(x if attr.better != "no" else not x)
    if attr.kind == "list":
        if attr.wanted:
            want = [plain(w) for w in attr.wanted]
            return sum(1 for w in want if any(w in i or i in w for i in x)) / len(want)
        return len(x) / stats if stats else None
    if attr.kind in ("number", "date"):
        if not stats:
            return None
        lo, hi = stats
        if hi == lo:
            return 1.0
        if attr.kind == "number" and lo > 0 and hi / lo > 20:  # разброс на порядки — по логарифму
            s = (math.log(x) - math.log(lo)) / (math.log(hi) - math.log(lo)) if x > 0 else 0.0
        elif attr.kind == "number" and lo == 0 and hi > 20:  # с нулями — по log(1+x): 421 отзыв ≠ «ноль»
            s = math.log1p(max(x, 0.0)) / math.log1p(hi)
        else:
            s = (x - lo) / (hi - lo)
        if attr.better in ("low", "older"):
            s = 1 - s
        return max(0.0, min(1.0, s))
    return None


def cell_score(attr: Attribute, cell: dict[str, Any], column: list[dict[str, Any]]) -> float | None:
    """Оценка значения 0…1 среди всех объектов (без учёта надёжности). Неизвестно или не оценивается — None."""
    k = column_kind(attr, column)
    return _score(attr, _cell_value(attr, cell, k), _col_stats(attr, [_cell_value(attr, c, k) for c in column]))


def score_parts(attrs: list[Attribute], table: dict[str, dict[str, dict[str, Any]]],
                use_trust: bool = True) -> dict[str, dict[str, float]]:
    """Вклад каждой ячейки: оценка значения × надёжность источника (документ 1, сайт 0,8, вторичный 0,6,
    не подтверждено 0,4); неизвестно — 0. Столбец разбирается один раз (ползунки и «что выяснить» пересчитывают
    ранг сотни раз)."""
    out: dict[str, dict[str, float]] = {oid: {} for oid in table}
    for a in attrs:
        if not a.scorable:
            continue
        k = column_kind(a, [row.get(a.id) or {} for row in table.values()])
        vals = {oid: _cell_value(a, row.get(a.id) or {}, k) for oid, row in table.items()}
        stats = _col_stats(a, list(vals.values()))
        for oid, row in table.items():
            s = _score(a, vals[oid], stats)
            trust = TRUST.get((row.get(a.id) or {}).get("status", "none"), 0.4) if use_trust else 1.0
            out[oid][a.id] = round((s or 0.0) * trust, 4)
    return out


def totals(attrs: list[Attribute], parts: dict[str, dict[str, float]], weights: dict[str, float] | None = None
           ) -> dict[str, float]:
    w = {a.id: (weights or {}).get(a.id, a.weight) for a in attrs if a.scorable}
    tw = sum(w.values()) or 1.0
    return {oid: round(sum(w[k] * p.get(k, 0.0) for k in w) / tw * 100, 1) for oid, p in parts.items()}


def ranking(attrs: list[Attribute], table: dict[str, dict[str, dict[str, Any]]], weights: dict[str, float] | None = None,
            use_trust: bool = True) -> list[dict[str, Any]]:
    parts = score_parts(attrs, table, use_trust)
    tot = totals(attrs, parts, weights)
    order = sorted(tot, key=lambda o: (-tot[o], o))
    return [{"object": o, "score": tot[o], "rank": i + 1, "parts": parts[o]} for i, o in enumerate(order)]


# ------------------------------------------------------------------------- допуск к победе (аудит 13.12, S17)
# Обязательное условие (признак с правилом исключения) — не вес в сумме баллов: посредник со «своей фабрикой: нет»
# и ценой 10 набирал 60 баллов и побеждал производителя с «да» и ценой 20. Допуск считается отдельно и заново — после
# заполнения таблицы и при любой смене весов; все строки остаются в таблице для сравнения.

RULE_NEG = re.compile(r"(^|\s)(нет|не|без|отсутств\w*|no|not|without|lacks?)(\s|$)", re.I)
RULE_POS = re.compile(r"(^|\s)(да|есть|имеется|является|yes|is|has)(\s|$)", re.I)
RULE_CMP = re.compile(r"(<=|>=|≤|≥|<|>|не\s+более|не\s+больше|не\s+выше|не\s+менее|не\s+меньше|не\s+ниже|меньше|"
                      r"менее|ниже|больше|более|выше|свыше|at\s+most|at\s+least|less\s+than|more\s+than|below|under|"
                      r"above|over|up\s+to|до|от|from)\s*(\d[\d\s.,]*(?:\s*[^\s\d.,;]+)?)", re.I)
# «до 500 т/год» — не больше 500, «от 500» — не меньше (аудит D-03: раньше такие правила не разбирались)
CMP_OP = [("<=", r"^(<=|≤|не\s+более|не\s+больше|не\s+выше|at\s+most|up\s+to|до)"),
          (">=", r"^(>=|≥|не\s+менее|не\s+меньше|не\s+ниже|at\s+least|от|from)"),
          ("<", r"^(<|меньше|менее|ниже|less|below|under)"), (">", r"^(>|больше|более|выше|свыше|more|above|over)")]


def gate_attrs(attrs: list[Attribute]) -> list[Attribute]:
    """Признаки — обязательные условия: с правилом исключения."""
    return [a for a in attrs if is_knockout(a)]


def rule_parsed(a: Attribute) -> bool:
    """Разбирается ли правило исключения автоматически: у чисел — сравнение с числом («менее 500», «до 500»),
    у да/нет — направление. Нет — условие у всех будет «неизвестно» (аудит D-03: об этом предупреждаем)."""
    rule = (a.knockout or "").strip()
    if a.kind == "number":
        m = RULE_CMP.search(rule)
        return bool(m) and parse_number(m.group(2)) is not None
    if a.kind == "bool":
        return a.better in ("yes", "no") or bool(RULE_NEG.search(rule) or RULE_POS.search(rule))
    return True


def unparsed_rules(attrs: list[Attribute]) -> list[Attribute]:
    """Обязательные условия, правило которых программа не разобрала."""
    return [a for a in gate_attrs(attrs) if not rule_parsed(a)]


def knockout_hit(a: Attribute, cell: dict[str, Any] | None) -> bool | None:
    """Попадает ли значение ячейки под правило исключения: True — исключает, False — нет, None — не понять (нет
    значения, правило не разобрать или вид признака не сравнивается автоматически)."""
    if not cell or cell.get("status") in (None, "none", "disputed") or not str(cell.get("value") or "").strip():
        return None
    rule = (a.knockout or "").strip()
    x = _cell_value(a, cell, column_kind(a, [cell]))
    if x is None:
        return None
    if a.kind == "bool":
        want = (True if a.better == "yes" else False if a.better == "no"
                else True if RULE_NEG.search(rule) else False if RULE_POS.search(rule) else None)
        return None if want is None else bool(x) != want
    if a.kind == "number":
        m = RULE_CMP.search(rule)
        t = parse_number(m.group(2)) if m else None
        if t is None:
            return None
        f = mass_factor(m.group(2))
        if f is not None:
            t = t * f / (mass_factor(f"{a.unit} {a.name}") or 1.0)
        op = next(o for o, rx in CMP_OP if re.match(rx, m.group(1).strip(), re.I))
        return {"<": x < t, "<=": x <= t, ">": x > t, ">=": x >= t}[op]
    return None


def gate_status(a: Attribute, cell: dict[str, Any] | None, screen: dict[str, Any] | None = None
                ) -> tuple[str, str]:
    """Статус условия у объекта: pass | fail | unknown | conflict и пояснение. «Нет» — только при значении из
    документа, с сайта компании или из вторичного источника; неподтверждённое значение — «спорно»."""
    cell = cell or {}
    st = cell.get("status") or "none"
    val = str(cell.get("value") or "").strip()
    if st == "disputed":
        return "conflict", "источники расходятся"
    hit = knockout_hit(a, cell)
    trusted = st in ("document", "official", "secondary")
    if hit is True:
        return ("fail" if trusted else "conflict"), f"«{val}» — правило исключения: {a.knockout}" + (
            "" if trusted else " (значение не подтверждено)")
    if hit is False:
        return ("pass" if trusted else "unknown"), f"«{val}»" + ("" if trusted else " (не подтверждено)")
    chk = next((x for x in ((screen or {}).get("checks") or []) if x.get("attr") == a.id), None)
    if chk and chk.get("verdict") == "fail" and len(str(chk.get("quote") or "").strip()) >= 8:
        return "fail", f"отсев: «{str(chk.get('quote'))[:120]}»"
    if chk and chk.get("verdict") == "pass" and not val:
        return "pass", "подтверждено при отсеве"
    return "unknown", ("значение не найдено" if not val else f"«{val}» — правило «{a.knockout}» не сравнивается "
                                                            "автоматически")


def eligibility(attrs: list[Attribute], table: dict[str, dict[str, dict[str, Any]]],
                objects: list[dict[str, Any]] | None = None) -> dict[str, dict[str, Any]]:
    """Допуск каждого объекта таблицы: {"status": худший статус условий, "items": {признак: {status, why}}}."""
    gates = gate_attrs(attrs)
    if not gates:
        return {}
    scr = {o["id"]: o.get("screen") or {} for o in objects or []}
    order = {"fail": 3, "conflict": 2, "unknown": 1, "pass": 0}
    out = {}
    for oid, row in table.items():
        items = {}
        for a in gates:
            st, why = gate_status(a, row.get(a.id), scr.get(oid))
            items[a.id] = {"status": st, "why": why, "name": a.name}
        out[oid] = {"status": max((x["status"] for x in items.values()), key=lambda z: order[z]), "items": items}
    return out


def first_group(rank: list[dict[str, Any]], elig: dict[str, dict[str, Any]] | None, top_n: int) -> list[str]:
    """Первая группа — первые top_n в ранге среди объектов без установленного нарушения обязательного условия."""
    ok = [r["object"] for r in rank if ((elig or {}).get(r["object"]) or {}).get("status") != "fail"]
    return ok[:top_n or len(ok)]


def gate_line(e: dict[str, Any] | None) -> str:
    """«Собственная фабрика: нет («нет»…)» — что не так с условиями у объекта; пусто — всё подтверждено."""
    if not e or e.get("status") == "pass":
        return ""
    ru = {"fail": "нарушено", "conflict": "спорно", "unknown": "не выяснено"}
    return "; ".join(f"{x['name']}: {ru[x['status']]} ({x['why']})" for x in e["items"].values()
                     if x["status"] != "pass")


def table_winner(rank: list[dict[str, Any]], elig: dict[str, dict[str, Any]]) -> str | None:
    """Победитель таблицы — первый в ранге без установленного нарушения; нарушают все — победителя нет (None)."""
    for r in rank:
        if (elig.get(r["object"]) or {}).get("status") != "fail":
            return r["object"]
    return None if rank else ""


def sensitivity(attrs: list[Attribute], table: dict[str, dict[str, dict[str, Any]]], names: dict[str, str],
                top: int = 15, limit: int = 12, use_trust: bool = True) -> list[dict[str, Any]]:
    """Где ранг неустойчив: при каком весе признака соседи по рангу меняются местами (вес меняется, остальные —
    нет). Счёт точный: итог — дробь (Σ wᵢsᵢ)/(Σ wᵢ), равенство двух итогов — линейное уравнение по одному весу."""
    parts = score_parts(attrs, table, use_trust)
    rows = ranking(attrs, table, use_trust=use_trust)[:top]
    w0 = {a.id: a.weight for a in attrs if a.scorable}
    out = []
    for i in range(len(rows) - 1):
        a, b = rows[i]["object"], rows[i + 1]["object"]
        for k in w0:
            sa = sum(w0[j] * parts[a].get(j, 0) for j in w0 if j != k)
            sb = sum(w0[j] * parts[b].get(j, 0) for j in w0 if j != k)
            da, db = parts[a].get(k, 0), parts[b].get(k, 0)
            if da == db:
                continue
            w = (sa - sb) / (db - da)  # sa + w·da = sb + w·db
            # перестановка от изменения веса на десятые — не новость, кроме смены лидера: её показываем всегда
            # (аудит F06: при весах 1 и 0,9 лидер менялся уже при 0,8, а список был пуст)
            if 0 <= w <= 10 and abs(w - w0[k]) >= (0.05 if i == 0 else 1):
                out.append({"attr": k, "weight": round(w, 2), "now": w0[k], "a": a, "b": b,
                            "text": f"при весе «{_aname(attrs, k)}» {_fmt_w(w)} (сейчас {_fmt_w(w0[k])}) "
                                    f"{names.get(b, b)} обгонит {names.get(a, a)}"})
    out.sort(key=lambda x: abs(x["weight"] - x["now"]) / max(x["now"], 0.5))
    return out[:limit]


def _aname(attrs: list[Attribute], k: str) -> str:
    return next((a.name for a in attrs if a.id == k), k)


def _fmt_w(w: float) -> str:
    return f"{w:.1f}".rstrip("0").rstrip(".").replace(".", ",")


def value_of_information(attrs: list[Attribute], table: dict[str, dict[str, dict[str, Any]]], names: dict[str, str],
                         top_n: int, limit: int = 15, use_trust: bool = True) -> list[dict[str, Any]]:
    """Что выяснить: неизвестные и неподтверждённые ячейки, от которых зависит, попадёт ли объект в первую группу
    (top_n). Для каждой считается ранг при лучшем (подтверждено документом, лучшее значение) и худшем исходе."""
    base = {r["object"]: r["rank"] for r in ranking(attrs, table, use_trust=use_trust)}
    n = len(base)
    top_n = min(top_n or n, n)
    out = []
    for oid, row in table.items():
        r0 = base[oid]
        if r0 > top_n + 6:
            continue
        for a in attrs:
            if not a.scorable:
                continue
            c = row.get(a.id) or {}
            if c.get("status") not in (None, "none", "unverified", "disputed"):
                continue
            ranks = {}
            for case in ("best", "worst"):
                fake = {o: dict(r) for o, r in table.items()}
                fake[oid] = dict(row)
                fake[oid][a.id] = _extreme(a, table, case)
                ranks[case] = next(x["rank"] for x in ranking(attrs, fake, use_trust=use_trust) if x["object"] == oid)
            enters = r0 > top_n >= ranks["best"]
            leaves = r0 <= top_n < ranks["worst"]
            swing = ranks["worst"] - ranks["best"]
            if not (enters or leaves) and swing < 3:
                continue
            what = (f"может поднять {names.get(oid, oid)} с {r0}-го места до {ranks['best']}-го" if enters else
                    f"может опустить {names.get(oid, oid)} с {r0}-го места на {ranks['worst']}-е" if leaves else
                    f"сдвигает {names.get(oid, oid)} между {ranks['best']}-м и {ranks['worst']}-м местом")
            out.append({"object": oid, "attr": a.id, "status": c.get("status") or "none", "rank": r0,
                        "best": ranks["best"], "worst": ranks["worst"], "crosses": enters or leaves,
                        "text": f"{a.name} — {STATUS_RU.get(c.get('status') or 'none')}; {what}"
                                + (f" (граница первой группы — {top_n})" if enters or leaves else "")})
    out.sort(key=lambda x: (not x["crosses"], -(x["worst"] - x["best"]), x["rank"]))
    return out[:limit]


def _extreme(a: Attribute, table: dict[str, dict[str, dict[str, Any]]], case: str) -> dict[str, Any]:
    if case == "worst":
        return {"status": "none", "value": ""}
    col = [r.get(a.id) or {} for r in table.values()]
    if a.kind == "bool":
        v = "нет" if a.better == "no" else "да"
    elif a.kind == "list":
        v = ", ".join(a.wanted) if a.wanted else max((c.get("value", "") for c in col), key=lambda s: len(list_items(s)),
                                                      default="")
    else:
        f = parse_date if a.kind == "date" else parse_number
        vals = [(f(f"{c.get('value', '')} {c.get('unit', '')}") if a.kind == "number" else f(c.get("value", "")),
                 c) for c in col if c.get("status") not in (None, "none", "disputed")]
        vals = [(x, c) for x, c in vals if x is not None]
        if not vals:
            return {"status": "none", "value": ""}
        x, c = (min if a.better in ("low", "older") else max)(vals, key=lambda t: t[0])
        return {"status": "document", "value": c.get("value", ""), "unit": c.get("unit", "")}
    return {"status": "document", "value": v}


# ---------------------------------------------------------------------------------------------------- задания

def _attrs_block(attrs: list[Attribute]) -> str:
    rows = []
    for a in attrs:
        extra = []
        if a.unit:
            extra.append(f"unit: {a.unit}")
        if a.evidence:
            extra.append(f"evidence: {a.evidence}")
        if a.keywords:
            extra.append("keywords: " + ", ".join(a.keywords[:12]))
        if a.wanted:
            extra.append("wanted: " + ", ".join(a.wanted))
        rows.append(f"- {a.id} «{a.name}» ({a.kind}){' — ' + '; '.join(extra) if extra else ''}")
    return "\n".join(rows)


def frame_prompt(question: str, context: str | None, criteria: list[str] | None, objects_hint: list[str],
                 start: str, max_attrs: int, n_angles: int = 8, conditions: list[str] | None = None) -> str:
    must = ("\n\nMandatory conditions set by the user (keep each one VERBATIM: put it into \"inclusion\" as a rule, and if it "
            "can be checked on a company page also as a knock-out attribute; never soften, merge or drop them):\n"
            + "\n".join(f"- {x}" for x in conditions)) if conditions else ""
    hint = ("\n\nObjects named in the task — the program found these names in the text; they may be candidates to evaluate, "
            "competitors or benchmarks to compare with, examples, or explicitly excluded companies (decide from the task):\n"
            + "\n".join(f"- {o}" for o in objects_hint[:300])) if objects_hint else ""
    return f"""Task for a SELECTION study (compare many objects attribute by attribute, every cell backed by a source):

{question}{f"{chr(10)}{chr(10)}Context: {context}" if context else ""}{f"{chr(10)}{chr(10)}User criteria: {'; '.join(criteria)}" if criteria else ""}{must}{hint}

{"Start: decide from the task and put it in \"start\": \"find\" — the task asks to FIND candidates (the usual case even if it names some companies as competitors, examples or exclusions); \"check\" — the task gives a list of candidates and asks only to evaluate them; \"extend\" — evaluate the given candidates AND find more." if start == "auto" else "Start: " + ("find candidates from scratch" if start == "find" else "check the user's list only" if start == "check" else "check the user's list and find missing candidates") + "."}

Build the frame of the study:
- "object_kind": what an object is (e.g. "contract manufacturer");
- "inclusion": who counts as a candidate (3–6 testable rules); "exclusion": who clearly does not;
- "attributes": {max_attrs} attributes at most — what the task asks to compare. For each: "name" (in the user's language),
  "kind" (number | bool | list | date | text), "unit" (target unit for numbers), "evidence" (what source proves it:
  annual report, registry record, certificate, company page…), "keywords" (words to find it on pages, INCLUDING the
  language of the sources — e.g. Chinese terms 产能, 万粒, 保健食品, SC证 — and English), "weight" 0–10 (importance for
  the user's decision; 0 = for information only), "better" (high | low | yes | no | newer | older | "" for text),
  "wanted" (for lists: the items the user needs, e.g. forms), "screen": true for 2–3 COARSE knock-out attributes
  that a company's own home or OEM page usually states (is it a manufacturer of the needed kind, does it take outside
  / OEM orders, is production in the required country) with "knockout" (which value excludes, in words). NEVER
  "screen" an advantage, a plus or "not a condition", and NEVER precise details a home page rarely shows — city or
  address of the plant, capacity, certificates, MOQ, prices: those go to the detailed check (screen false). For a
  location requirement the screen checks only the country / region;
- "required_angles": searches the task EXPLICITLY demands — one per category it lists ("a separate search for each
  category"), one per type of object it requires (e.g. universal makers / specialists / makers of their own raw
  materials WITH finished forms), and its example queries grouped by topic. Each is a concrete web-search instruction
  that keeps the task's wording and languages (e.g. Chinese and English terms). Empty if the task demands none;
- "angles": {n_angles} more different directions to find candidates (exhibitor lists, stock exchange filings, registries,
  industry rankings and associations, searches in the local language, B2B platforms, certification databases) —
  each a concrete instruction for a web search, different from the others;
- "objects": ONLY the objects the task gives as CANDIDATES to evaluate (exact spelling), empty if none — never
  competitors to beat, benchmarks, examples or excluded companies;
- "benchmarks": companies named in the task that are NOT candidates (competitors to compare with, examples,
  excluded ones) — they are not checked and are not to be found as candidates;
- "start": "find" | "check" | "extend" (see Start above);
- "shortlist": how many objects the task wants in the comparison table — the WHOLE list to be checked in detail
  (e.g. "a list of 60–80 manufacturers" → 80; a range → its upper bound; else 0). NOT the finalists;
- "top_n": how many the task wants in the first group / finalists / next stage (e.g. "20–25 best for stage 2" → 25,
  "12 for negotiations" → 12; else 0). top_n is never larger than shortlist;
- "refined_question": one sentence.
Return JSON: {{"refined_question": "...", "object_kind": "...", "inclusion": [], "exclusion": [], "attributes":
[{{"name": "...", "kind": "number", "unit": "...", "evidence": "...", "keywords": [], "weight": 5, "better": "high",
"wanted": [], "screen": false, "knockout": ""}}], "required_angles": [], "angles": [], "objects": [], "benchmarks": [], "start": "find",
"shortlist": 0, "top_n": 0}}"""


def discover_prompt(frame: SelectionFrame, angle: str, per_angle: int, exclude: list[str] | None = None,
                    area: str = "") -> str:
    where = f"\nSearch area set by the user (search within it first): {area}" if area else ""
    ex = ("\n\nAlready known — do NOT list these, find others:\n" + "\n".join(f"- {x}" for x in exclude[:200])) if exclude else ""
    return f"""Find candidates for this selection study by searching the web.

Study: {frame.refined_question}
A candidate is: {frame.object_kind}. Inclusion rules: {'; '.join(frame.inclusion) or '—'}. Exclude: {'; '.join(frame.exclusion) or '—'}.{f"{chr(10)}Not candidates (competitors, benchmarks or excluded companies named in the task — do not list them): {', '.join(frame.benchmarks)}." if frame.benchmarks else ""}

Search direction (use ONLY this direction): {angle}{where}

Do not drop a company because it is ALSO something else (e.g. it also makes raw materials or ingredients, also
sells, is part of a group): if it may fit the inclusion rules, list it — the screening step checks it. Exclude only
companies that clearly match an exclusion rule.

List up to {per_angle} distinct candidates that this direction finds. For each: "name" (official name, English if
available), "local_name" (name in the local language, e.g. Chinese — exactly as written, never translated), "aliases", "website" (official site), "url"
(the page you saw that shows it fits), "quote" (a short VERBATIM fragment of that page proving it fits — copied
exactly, in the page's language), "location", "why" (one line), "group" (the parent group or holding if the page
names one, e.g. a listed parent company; else ""). Do not invent: only what the search returned.{ex}
Return JSON: {{"items": [{{"name": "...", "local_name": "", "aliases": [], "website": "", "url": "", "quote": "",
"location": "", "why": "", "group": ""}}]}}"""


def list_sources_prompt(frame: SelectionFrame, n: int) -> str:
    return f"""Find READY-MADE LISTS of companies for this selection study — pages or PDF files that list many candidates
at once, so a program can download them and read every name.

Study: {frame.refined_question}
A candidate is: {frame.object_kind}. Inclusion rules: {'; '.join(frame.inclusion) or '—'}.

Find BOTH kinds, about half each:
1) precise sources — official registries and licence databases (e.g. production-licence lists of the regulator, lists
   of licensed manufacturers by product type), annual reports / prospectuses of listed companies that name their
   production subsidiaries, published industry rankings of manufacturers;
2) broad sources — exhibitor lists of the main trade shows (current or last edition), member directories of industry
   associations, supplier lists.
Prefer lists in the local language and the largest, most complete ones; the page must show company names itself (not
just a search form). Up to {n} lists, the most useful first.
Return JSON: {{"lists": [{{"url": "https://...", "title": "what the list is", "kind": "registry | annual_report |
ranking | exhibitors | association | b2b | other", "size": "about how many companies"}}]}}"""


def list_read_prompt(frame: SelectionFrame, title: str, url: str, text: str, part: int, parts: int) -> str:
    return f"""Below is part {part} of {parts} of a ready-made list of companies, downloaded by the program
(lower-cased): {title or url} — {url}

Study: {frame.refined_question}
A candidate is: {frame.object_kind}. Inclusion rules: {'; '.join(frame.inclusion) or '—'}. Exclude: {'; '.join(frame.exclusion) or '—'}.

Write out EVERY company in this text that may be a candidate (when unsure — include it, a later check will decide;
skip only those clearly excluded or clearly of another kind). Keep trading and import-export arms (a manufacturer's
group often exports through one — the program checks the link to a plant); skip packaging, empty-capsule and
equipment suppliers, media and service firms — they are not candidates. For each: "name" (as written; English if given),
"local_name" (name in the local language if given), "website" (if the text shows it), "quote" (the list line or
fragment with this company, copied VERBATIM, up to 15 words), "location" (if shown), "why" (2–4 words). Keep each
item short: the whole part must fit in one answer.
Use ONLY this text — do not add companies from memory.

{text}

Return JSON: {{"items": [{{"name": "", "local_name": "", "website": "", "quote": "", "location": "", "why": ""}}]}}"""


def angles_prompt(frame: SelectionFrame, used: list[str], found: int, share: float | None) -> str:
    return f"""The candidate list for this study looks incomplete ({found} found; estimated share of all: {share}).
Study: {frame.refined_question}. Candidate: {frame.object_kind}.
Search directions already used:
{chr(10).join(f"- {a}" for a in used)}
Propose 3–4 NEW search directions that would find candidates the used ones miss (other sources, other languages,
regional clusters, registries, trade shows, supplier lists of known brands). Return JSON: {{"angles": ["..."]}}"""


def screen_prompt(frame: SelectionFrame, attrs: list[Attribute], objs: list[dict[str, Any]]) -> str:
    lines = "\n".join(f"- {o['name']}" + (f" ({', '.join(o['names'][1:4])})" if len(o.get("names") or []) > 1 else "")
                      + (f" — site {o['website']}" if o.get("website") else "") for o in objs)
    return f"""Quick screening for a selection study: check ONLY these knock-out attributes for each object by searching the web.

Study: {frame.refined_question}. Candidate: {frame.object_kind}.
Attributes:
{chr(10).join(f"- {a.id} «{a.name}» — {_screen_rule(a)}" for a in attrs)}

Objects:
{lines}

For each object and attribute: "verdict" pass | fail | unclear (fail ONLY with a source saying so), "value" (short),
"url" and a short VERBATIM "quote" from that page. Unknown → unclear. Return JSON: {{"rows": [{{"object": "<name as
given>", "website": "", "checks": [{{"attr": "A1", "verdict": "pass", "value": "", "url": "", "quote": ""}}]}}]}}"""


def keep_user_conditions(frame: "SelectionFrame", conditions: list[str] | None) -> "SelectionFrame":
    """Условия, заданные вами на форме, — в правилах включения дословно и первыми: председатель мог их
    переформулировать, смягчить или потерять (правила включения идут в поиск, отсев и досье)."""
    if not conditions:
        return frame
    def key(x: str) -> str:
        return " ".join(x.casefold().split())
    mine = {key(x) for x in conditions}
    rest = [x for x in frame.inclusion if key(x) not in mine]
    return frame.model_copy(update={"inclusion": [*conditions, *rest]})


def chair_screen_rules(frame: "SelectionFrame") -> "SelectionFrame":
    """Отсев, предложенный председателем, — только по жёстким условиям: признак без правила исключения в отсев не
    идёт (16.11 в отсев попало «Собственное сырьё» — по заданию преимущество, а не условие). Только к рамке
    председателя: признаки, отмеченные для отсева вами на остановке, остаются в отсеве."""
    for a in frame.attributes:
        if a.screen and not is_knockout(a):
            a.screen = False
    # не больше трёх условий отсева (самые весомые): чем больше условий, тем чаще «не выяснено» у настоящих заводов
    # (20.11 из-за «города площадки» 46 подходящих стояли «не выяснено»); остальные проверяет подробная проверка
    hard = sorted([a for a in frame.attributes if a.screen], key=lambda a: -float(a.weight or 0))
    for a in hard[SCREEN_MAX:]:
        a.screen = False
    return frame


SCREEN_MAX = 3


def sites_prompt(objs: list[dict[str, Any]]) -> str:
    lines = "\n".join(f"- {o['name']}" + (f" ({', '.join((o.get('names') or [])[1:3])})" if len(o.get('names') or []) > 1 else "")
                      + (f" — {o['location']}" if o.get("location") else "") for o in objs)
    return f"""Find the OFFICIAL website of each company below by searching the web: the company's own domain (its home
page), not a marketplace listing (Alibaba, Made-in-China, 1688), a news site, a press release, an association or an
exhibition page. Search separately for each company — by its Chinese name and by its English name (add 官网 / official
website). If the site shows the same company name (Chinese or English) and, when given, the same city — give it. If
the search found no such site — leave "website" empty. Do not make up domains.

Companies:
{lines}

Return JSON: {{"items": [{{"name": "<name as given>", "website": "https://..."}}]}}"""


def screen_read_prompt(frame: SelectionFrame, attrs: list[Attribute], objs: list[dict[str, Any]],
                       texts: dict[str, list[tuple[str, str]]]) -> str:
    def also(o: dict[str, Any]) -> str:
        xs = [n for n in (o.get("names") or []) if n != o["name"]][:6]
        return f" (also: {'; '.join(xs)})" if xs else ""
    lines = "\n".join(f"- {o['name']}{also(o)}" + (f" — site {site_of(o['website'])}" if o.get("website") else "")
                      for o in objs)
    pages = "\n\n".join(f"### {o['name']}\n" + "\n".join(f"PAGE {u}\n{t}" for u, t in texts.get(o["id"]) or [])
                         for o in objs)
    return f"""Quick screening for a selection study: check ONLY these knock-out attributes for each object, using ONLY the
page texts below (downloaded by the program; lower-cased).

Study: {frame.refined_question}. Candidate: {frame.object_kind}.
Attributes:
{chr(10).join(f"- {a.id} «{a.name}» — {_screen_rule(a)}" for a in attrs)}

Objects:
{lines}

For each object and attribute: "verdict" pass | fail | unclear. "fail" ONLY when a page clearly proves the exclusion
rule (a company that ALSO makes raw materials is not excluded for that if it makes finished products too); not on the
pages → unclear. Planned, under construction or "will be put into production" is not production → unclear, quote it.
A LOCATION attribute at screening needs only the country / region of production: "pass" when the page shows the
plant or production is in the required country (a city or full address is NOT needed here — the detailed check finds
it); "fail" only when production is clearly elsewhere.
ONE OBJECT = ALL ITS NAMES: the names in brackets are the same object (group, its production subsidiary, plant,
brand, Chinese and English names) — a statement about ANY of them is about THIS object (e.g. the page of the
subsidiary named there counts in full). "pass" ONLY when the page states it for this object and its own site: a
statement about a company that is NOT among its names (another group member, a customer, a partner), a province or
"place of origin" without the city/address when the attribute asks for a location, a B2B listing card, a press
release or a news item → unclear. Signs of an intermediary ("production in our
partner facility", "import & export", "trading company", "sourcing agent") → the company does not manufacture: if a
rule excludes traders or intermediaries, "fail" with that quote. "value" (short), "url" (the page) and a short VERBATIM "quote" copied from that page. Return JSON:
{{"rows": [{{"object": "<name as given>", "website": "", "checks": [{{"attr": "A1", "verdict": "pass", "value": "",
"url": "", "quote": ""}}]}}]}}

PAGES
{pages}"""


def sources_prompt(frame: SelectionFrame, obj: dict[str, Any], attrs: list[Attribute], max_sources: int,
                   known: list[str] | None = None) -> str:
    names = ", ".join(obj.get("names") or [obj["name"]])
    known_block = ("\n\nAlready known pages (the program downloads them anyway — do NOT list them again; find OTHER pages):\n"
                   + "\n".join(f"- {u}" for u in known)) if known else ""
    return f"""Detailed check of ONE object for a selection study. Search the web for primary sources about it.

Object: {obj['name']} (also: {names}){f"; official site: {obj['website']}" if obj.get('website') else ''}{f"; location: {obj['location']}" if obj.get('location') else ''}
Study: {frame.refined_question}

Attributes to fill:
{_attrs_block(attrs)}{known_block}

1) "sources": up to {max_sources} best pages for these attributes — prefer primary documents (annual reports and
   exchange filings, registries, certificate databases), then the company's own pages, then others. For each: url,
   title, kind (document | official | secondary), why.
2) "cells": for every attribute you can fill — "attr" (A1…), "value", "unit", "as_of" (date the value refers to),
   "url" and a short VERBATIM "quote" from that page (copied exactly, in the page's language). Not found → omit.
3) "website": the official site.
Only pages about THIS company (same name or its own site) — not a similarly named or unrelated one.
Return JSON: {{"website": "", "sources": [{{"url": "", "title": "", "kind": "official", "why": ""}}], "cells": [{{"attr":
"A1", "value": "", "unit": "", "as_of": "", "url": "", "quote": ""}}]}}"""


CACHE_SPLIT = "\n\u2063\u2063\n"  # граница общего начала запроса: до неё — одинаково у всех объектов (кэш провайдера)


def fill_prompt(frame: SelectionFrame, obj: dict[str, Any], attrs: list[Attribute], pages: list[tuple[str, str]],
                only: list[str] | None = None) -> str:
    body = "\n\n".join(f"### PAGE {i}: {u}\n{t}" for i, (u, t) in enumerate(pages, 1)) or "(no pages could be opened)"
    focus = (f"\n\nFill ONLY these attributes (the others are already confirmed): {', '.join(only)}" if only else "")
    return f"""Fill the table row for ONE object using ONLY the page texts given (downloaded by the program; lower-cased).
Study: {frame.refined_question}

Attributes:
{_attrs_block(attrs)}

Rules: every value must come from a page below; "quote" is copied VERBATIM from that page (10–40 words, same
language, no translation) and "url" is that page. Convert nothing in the quote; put the converted value in "value"
and the unit in "unit" (e.g. 25亿粒 → value "2500", unit "млн капсул/год"). Numbers: "value" is ONE number in the
attribute's unit and period; if the source gives another measure (money instead of pieces, tonnes, per day instead of
per year) — copy it as is and write that unit exactly ("млн юаней/год", "шт/сутки"): the program will not mix it in.
Yes/no attributes: "value" is "да" or "нет". Lists: short items separated by commas. Say what the number is
(capacity vs actual output, which year) in "note"; a line or plant that is only planned or under construction is
not current production — write "проект" or "строится" in "note". Not on the pages → omit the attribute. Do not guess.
"value" and "note" are written in the language of the attribute names (translate source terms: 软胶囊 → мягкие
капсулы, 口服液 → питьевой раствор); only "quote" stays in the page's language. NEVER translate proper names —
company, group, brand and product names, addresses, licence numbers: copy them exactly as in the source (Chinese
characters, English, Latin), the user searches for them by these names. A page about ANOTHER company (other
name, other address, a different group) is not about this object — take nothing from it.
Return JSON: {{"cells": [{{"attr": "A1", "value": "", "unit": "", "as_of": "", "url": "", "quote": "", "note": ""}}]}}{CACHE_SPLIT}Object: {obj['name']} (also: {', '.join(obj.get('names') or [])}){focus}

{body}"""


def disputes_prompt(frame: SelectionFrame, work: list[tuple[dict[str, Any], list[tuple[Attribute, list[dict[str, Any]]]]]]
                    ) -> str:
    """Споры нескольких объектов одним запросом: ключ ячейки — «O3:A2»."""
    blocks = []
    for obj, disputes in work:
        for a, opts in disputes:
            lines = []
            for j, o in enumerate(opts):
                tag = "quote FOUND on the page" if o.get("found") else "quote NOT found on the page"
                lines.append(f"  ({chr(97 + j)}) {o.get('value')} {o.get('unit', '')} — by {o.get('by')}; {o.get('kind', '')}; "
                             f"{tag}; {o.get('url', '')}\n      quote: «{o.get('quote', '')[:300]}»"
                             + (f"\n      page around it: «{o.get('context', '')[:400]}»" if o.get("context") else "")
                             + (f"\n      note: {o['note']}" if o.get("note") else ""))
            blocks.append(f"{obj['id']}:{a.id} — {obj['name']} — «{a.name}» ({a.kind}{', ' + a.unit if a.unit else ''}):\n"
                          + "\n".join(lines))
    return f"""Disputed cells in a selection study. Two models and a search read the sources and disagree.
Study: {frame.refined_question}

{chr(10).join(blocks)}

For each cell choose the option that the evidence supports best (prefer a quote FOUND on a primary page; mind
capacity vs output, units 万/亿, the period (per day / per year), the year, the legal entity), or "none" if no option is
supported. Return JSON: {{"items": [{{"key": "O3:A1", "choice": "a", "reason": "one line"}}]}}"""


def dispute_prompt(frame: SelectionFrame, obj: dict[str, Any], disputes: list[tuple[Attribute, list[dict[str, Any]]]]) -> str:
    blocks = []
    for a, opts in disputes:
        lines = []
        for j, o in enumerate(opts):
            tag = "quote FOUND on the page" if o.get("found") else "quote NOT found on the page"
            lines.append(f"  ({chr(97 + j)}) {o.get('value')} {o.get('unit', '')} — by {o.get('by')}; {o.get('kind', '')}; "
                         f"{tag}; {o.get('url', '')}\n      quote: «{o.get('quote', '')[:300]}»"
                         + (f"\n      page around it: «{o.get('context', '')[:500]}»" if o.get("context") else "")
                         + (f"\n      note: {o['note']}" if o.get("note") else ""))
        blocks.append(f"{a.id} «{a.name}» ({a.kind}{', ' + a.unit if a.unit else ''}):\n" + "\n".join(lines))
    return f"""Disputed cells of one object in a selection study. Two models and a search read the sources and disagree.
Object: {obj['name']}. Study: {frame.refined_question}

{chr(10).join(blocks)}

For each attribute choose the option that the evidence supports best (prefer a quote FOUND on a primary page; mind
capacity vs output, units 万/亿, the year, the legal entity), or "none" if no option is supported. Return JSON:
{{"items": [{{"key": "A1", "choice": "a", "reason": "one line"}}]}}"""


def conclusion_prompt(frame: SelectionFrame, table_txt: str, voi_txt: str, sens_txt: str, excluded_txt: str,
                      top_n: int, brief: bool, counts_txt: str = "") -> str:
    return f"""Write the conclusion of a selection study. The ranking is computed by the program from verified cells and
the user's weights — do NOT re-rank and do NOT add facts that are not in the table.

Study: {frame.refined_question}
First group: top {top_n}.

Ranking and key cells (status: Д document, С company site, В secondary, ? unverified, — not found):
{table_txt}
An object marked NOT ALLOWED TO WIN breaks a mandatory condition of the task: never name it the winner or recommend it
(mention it only for comparison); the winner is the first object without that mark. If every object has it, say plainly
that none meets the conditions. CONDITIONAL — say what must be confirmed before acting.

What could change the choice:
{voi_txt or '—'}

Where the ranking is sensitive to weights:
{sens_txt or '—'}

Excluded at screening: {excluded_txt or '—'}
{counts_txt}
Company names: exactly as in the table (original Chinese / English spelling), never translated.
Return JSON: {{"summary": "markdown, {'≤150' if brief else '≤350'} words: the decision (who first and why, from the
table), what is solid and what rests on unverified cells, the main gaps", "next_steps": ["concrete step"],
"risks": ["..."]}}"""


# ---------------------------------------------------------------------------------------------------- отчёт

def esc(s: Any) -> str:
    return str(s or "").replace("|", "∣").replace("\n", " ").strip()


COLS_PER_TABLE = 4  # признаков в одной таблице отчёта: шире — на странице A4 текст ломается по буквам


def short_name(name: str, limit: int = 34) -> str:
    """Короткое название для заголовка таблицы: до скобки или первой запятой, не длиннее limit."""
    n = re.split(r"\s*[(（]|\s+—\s+|,\s", name or "", maxsplit=1)[0].strip() or name
    return n if len(n) <= limit else n[:limit - 1].rstrip() + "…"


def cell_text(c: dict[str, Any], short: bool = False, attr: "Attribute | None" = None) -> str:
    if not c or c.get("status") in (None, "none"):
        return "—"
    odd = " ≠" if attr is not None and not comparable(attr, c) else ""
    v = f"{c.get('value', '')}{(' ' + c['unit']) if c.get('unit') and c['unit'] not in c.get('value', '') else ''}"
    if short and len(v) > 48:
        v = v[:45].rstrip() + "…"
    return f"{esc(v)} ({STATUS_MARK.get(c.get('status', ''), '?')}){odd}"


def origin_label(o: dict[str, Any]) -> str:
    """Откуда объект в таблице, если не из поиска: добавлен вами на остановке или назван в задании."""
    if o.get("why") == "добавлено вами":
        return "добавлен вами"
    if o.get("seed"):
        return "из задания"
    return ""


def report_md(sel: dict[str, Any], conclusion: Conclusion | None) -> str:
    """Отчёт режима: вывод председателя, ранг, что выяснить, устойчивость, полная таблица, карточки, исключённые."""
    attrs = [Attribute.model_validate(a) for a in sel["attributes"]]
    names = {o["id"]: o["name"] for o in sel["objects"]}
    table = sel["table"]
    rank = sel["ranking"]
    top_n = sel.get("top_n") or len(rank)
    elig = sel.get("eligibility") or {}
    group = set(first_group(rank, elig, top_n))
    origin = {o["id"]: t for o in sel["objects"] if (t := origin_label(o))}
    out = []
    if elig and not any(e["status"] != "fail" for e in elig.values()):
        out.append("**Подходящих нет:** у каждого объекта таблицы нарушено обязательное условие — победитель не "
                   "назван; ранг ниже — только для сравнения.")
    if conclusion and conclusion.summary:
        out.append(conclusion.summary.strip())
    if conclusion and conclusion.next_steps:
        out.append("**Следующие шаги:**\n" + "\n".join(f"- {s}" for s in conclusion.next_steps))
    mark = {"fail": " ✕", "conflict": " ?", "unknown": " ?"}
    scored = [a for a in attrs if a.scorable]
    out.append(f"### Ранг ({len(rank)} объектов, первая группа — {top_n})\n\n"
               "Ранг считает программа: оценка значения × надёжность источника (документ 1; сайт компании 0,8; "
               "вторичный 0,6; не подтверждено 0,4; не найдено 0), веса — " +
               ", ".join(f"{a.name} {_fmt_w(a.weight)}" for a in scored) + ".\n\n"
               + "\n\n".join(
                   ("" if i == 0 else f"*Ранг, продолжение ({i // COLS_PER_TABLE + 1}):*\n\n")
                   + "| № | Объект | Балл | " + " | ".join(esc(short_name(a.name)) for a in part) + " |\n|---|---|---|"
                   + "---|" * len(part) + "\n"
                   + "\n".join(f"| {r['rank']}{' ✓' if r['object'] in group else ''} | {esc(short_name(names.get(r['object']) or '', 40))}"
                                f"{' ⁺' if origin.get(r['object']) else ''}"
                                f"{mark.get((elig.get(r['object']) or {}).get('status', ''), '')} | "
                                f"{str(r['score']).replace('.', ',')} | "
                                + " | ".join(cell_text(table[r["object"]].get(a.id) or {}, True, a) for a in part) + " |"
                                for r in rank)
                   for i, part in ((i, scored[i:i + COLS_PER_TABLE]) for i in range(0, max(1, len(scored)), COLS_PER_TABLE)))
               + ("\n\n⁺ — не найден поиском программы: " + "; ".join(
                   f"{esc(short_name(names.get(k) or k, 40))} — {v}" for k, v in origin.items() if k in names) + "."
                  if origin else "")
               + ("\n\n≠ — величина или период несопоставимы с единицей признака (деньги вместо штук, в сутки вместо "
                  "в год): в ранг не идёт." if any(not comparable(a, table[r["object"]].get(a.id) or {})
                                                   for r in rank for a in scored if a.kind == "number") else "")
               + ("\n\n✕ — нарушено обязательное условие: в первую группу и в победители не идёт, балл — для "
                  "сравнения; ? — условие не подтверждено: выбор условный." if any(
                      (elig.get(r["object"]) or {}).get("status", "pass") != "pass" for r in rank) else ""))
    bad = [r for r in rank if (elig.get(r["object"]) or {}).get("status", "pass") != "pass"]
    if bad:
        out.append("### Обязательные условия\n\n" + "\n".join(
            f"- {'✕' if elig[r['object']]['status'] == 'fail' else '?'} {esc(names.get(r['object']))}: "
            f"{esc(gate_line(elig[r['object']]))}" for r in bad))
    if sel.get("voi"):
        out.append("### Что выяснить, чтобы выбор не поменялся неожиданно\n\n"
                   + "\n".join(f"- {esc(names.get(v['object']))}: {v['text']}" for v in sel["voi"]))
    if sel.get("sensitivity"):
        out.append("### Устойчивость ранга к весам\n\n" + "\n".join(f"- {s['text']}" for s in sel["sensitivity"]))
    info = [a for a in attrs if not a.scorable]
    if info:
        out.append("### Признаки для сведения\n\n" + "\n\n".join(
            "| Объект | " + " | ".join(esc(short_name(a.name)) for a in part) + " |\n|---|" + "---|" * len(part) + "\n"
            + "\n".join(f"| {esc(short_name(names.get(r['object']) or '', 40))} | "
                         + " | ".join(cell_text(table[r["object"]].get(a.id) or {}, True) for a in part) + " |"
                         for r in rank)
            for part in (info[i:i + COLS_PER_TABLE] for i in range(0, len(info), COLS_PER_TABLE))))
    cards = []
    for r in rank:
        oid = r["object"]
        o = next(x for x in sel["objects"] if x["id"] == oid)
        lines = [f"#### {r['rank']}. {esc(o['name'])}" + (f" — {esc(', '.join(o['names'][1:3]))}" if len(o.get('names') or []) > 1 else "")]
        if origin_label(o):
            lines.append(f"*{origin_label(o).capitalize()}: программа его не искала — проверен по вашей просьбе.*"
                         if origin_label(o) == "добавлен вами" else f"*{origin_label(o).capitalize()}.*")
        if agree_label(o):
            kn = (o.get("expert") or {}).get("knows") or ""
            votes = expert_votes(o)
            lines.append(f"*Отсев: {agree_label(o)}.*" + (f" Эксперты: {esc(votes)}." if votes else "")
                         + (f" {esc(kn)}" if kn else ""))
        if o.get("website"):
            lines.append(f"Сайт: {o['website']}")
        for a in attrs:
            c = table[oid].get(a.id) or {}
            if c.get("status") in (None, "none"):
                lines.append(f"- **{esc(a.name)}:** не найдено")
                continue
            safe = str(c.get("url") or "").startswith(("http://", "https://"))  # адреса от моделей — только http(s)
            src = f" — [{domain(c['url']) or 'источник'}](<{c['url']}>)" if safe else ""
            q = f"\n  > «{esc(c['quote'])[:400]}»" if c.get("quote") else ""
            extra = []
            if c.get("as_of"):
                extra.append(c["as_of"])
            if c.get("ruled"):
                extra.append("решено советом")
            elif c.get("auto"):
                extra.append(f"источники расходились, {c['auto']}")
            if c.get("agree") and c.get("of"):
                extra.append(f"совпало {c['agree']} из {c['of']}")
            lines.append(f"- **{esc(a.name)}:** {cell_text(c)} · {STATUS_RU.get(c.get('status', ''), '')}"
                         + (f" ({', '.join(extra)})" if extra else "") + src + q)
        cards.append("\n".join(lines))
    out.append("### Карточки объектов\n\nУ каждого значения — источник и дословная цитата; программа нашла её на "
               "скачанной странице (копия хранится). Д — документ, С — сайт компании, В — вторичный, ? — цитата не "
               "найдена.\n\n" + "\n\n".join(cards))
    if sel.get("unchecked"):
        out.append("### Не удалось проверить\n\nПо этим объектам не нашлось ни одного значения (сайт не открылся, "
                   "поиск ничего не вернул) — в ранг они не вошли:\n\n" + "\n".join(f"- {esc(x['name'])}" for x in sel["unchecked"]))
    if sel.get("experts"):
        out.append("### Эксперты: чьи «да» подтвердила проверка по страницам\n\n"
                   "Эксперт отвечает по памяти, без поиска; «да» хоть одного — кандидат подходит. Подтверждено — "
                   "проверка по страницам тоже сказала «да». Так видно, каким экспертам доверять в следующий раз.\n\n"
                   "| Эксперт | Модель | «Да» | Подтвердила проверка | «Нет» | Не знает |\n|---|---|---|---|---|---|\n"
                   + "\n".join(f"| {esc(x['name'])} | {esc(x['model'])} | {x['yes']} | {x['confirmed']} | {x['no']} | "
                                f"{x['unknown']} |" for x in sel["experts"]))
    if sel.get("pending"):
        pend = sel["pending"]
        npass = sum(1 for x in pend if x.get("passed"))
        out.append(f"### Не вошли в таблицу — требуют проверки ({len(pend)})\n\n"
                   "Найдены, но подробно не проверялись: исключать их не за что, но один из вопросов отсева остался открытым"
                   + (f"; {npass} из них подтверждены отсевом или экспертами, в таблицу не вошли по пределу"
                      if npass else "")
                   + ". Названия — как в источниках: ищите по латинице, иероглифам или сайту.\n\n"
                   "| Компания | Статус | Сайт | Где найдена | Подтверждено | Открытый вопрос |\n|---|---|---|---|---|---|\n"
                   + "\n".join(
                       f"| {esc(x['name'])}" + (f"<br>{esc(', '.join(n for n in x.get('names') or [] if n != x['name'])[:120])}"
                                               if len(x.get("names") or []) > 1 else "")
                       + f" | {esc(x.get('status_ru') or '—')}"
                       + f" | {esc(domain(x.get('website') or '') or '—')}"
                       + f" | {esc('; '.join(x.get('found_by') or [])[:120]) or '—'}"
                       + f" | {esc(', '.join(short_name(a) for a in x.get('confirmed') or [])) or '—'}"
                       + f" | {esc(x.get('reason') or '')[:200]} |" for x in pend))
    if sel.get("excluded"):
        out.append("### Исключены при отсеве\n\n" + "\n".join(f"- {esc(x['name'])}: {esc(x['reason'])}"
                                                             for x in sel["excluded"]))
    if conclusion and conclusion.risks:
        out.append("### Риски\n\n" + "\n".join(f"- {r}" for r in conclusion.risks))
    return "\n\n".join(out)


def table_text(sel: dict[str, Any], limit: int = 40) -> str:
    """Таблица для председателя: ранг, балл и ключевые ячейки (коротко)."""
    attrs = [Attribute.model_validate(a) for a in sel["attributes"]]
    names = {o["id"]: o["name"] for o in sel["objects"]}
    elig = sel.get("eligibility") or {}
    rows = []
    for r in sel["ranking"][:limit]:
        cells = "; ".join(f"{a.name}: {cell_text(sel['table'][r['object']].get(a.id) or {}, True)}" for a in attrs)
        e = elig.get(r["object"]) or {}
        gate = ("" if e.get("status", "pass") == "pass" else
                f" — NOT ALLOWED TO WIN (mandatory condition broken: {gate_line(e)})" if e["status"] == "fail" else
                f" — CONDITIONAL (mandatory condition not confirmed: {gate_line(e)})")
        rows.append(f"{r['rank']}. {names.get(r['object'])} — {r['score']} — {cells}{gate}")
    return "\n".join(rows)


# ------------------------------------------------------------------------------------- досье (отбор советом)
# «Отбор» — широкий список, а не решение: на каждую компанию — короткое досье одним поиском в интернете (сайт, где,
# что делает, подходит ли под условия задания и почему, ссылки). Таблицы по страницам и формулы ранга нет:
# лучших выбирают «Дебаты» по найденному списку (кнопка «Обсудить финалистов советом»).

FIT_RU = {"yes": "подходит", "partly": "частично", "no": "не подходит", "unknown": "не выяснено"}
GROUP_RU = {"fit": "Подходят", "maybe": "Под вопросом", "unfit": "Не подходят"}


class Dossier(BaseModel):
    n: int = 0
    name: str = ""
    website: str = ""
    location: str = ""
    kind: str = ""        # что это за компания: производитель, бренд, дистрибьютор, сеть…
    products: str = ""    # что делает / продаёт по теме задания
    facts: str = ""       # главное по признакам задания: масштаб, каналы, сертификаты, цифры — с годом
    fit: Literal["yes", "partly", "no", "unknown"] = "unknown"
    reason: str = ""      # почему такой ответ — по условиям задания
    sources: list[str] = Field(default_factory=list)
    memory: bool = False  # в интернете не нашлось — ответ по памяти модели

    @field_validator("name", "website", "location", "kind", "products", "facts", "reason", mode="before")
    @classmethod
    def _t(cls, v: Any) -> str:
        return _txt(v)

    @field_validator("n", mode="before")
    @classmethod
    def _n(cls, v: Any) -> int:
        try:
            return int(str(v).strip().rstrip("."))
        except (TypeError, ValueError):
            return 0

    @field_validator("fit", mode="before")
    @classmethod
    def _fit(cls, v: Any) -> str:
        s = str(v or "").strip().lower()
        if s in ("yes", "true", "да", "fit", "подходит"):
            return "yes"
        if s in ("no", "false", "нет", "unfit", "не подходит"):
            return "no"
        if s in ("partly", "partial", "likely", "maybe", "частично", "возможно"):
            return "partly"
        return "unknown"

    @field_validator("memory", mode="before")
    @classmethod
    def _mem(cls, v: Any) -> bool:
        return v if isinstance(v, bool) else str(v or "").strip().lower() in ("true", "yes", "да", "1")

    @field_validator("sources", mode="before")
    @classmethod
    def _src(cls, v: Any) -> list[str]:
        xs = to_list(v)
        out = []
        for x in xs:
            u = str(x.get("url") if isinstance(x, dict) else x).strip()
            if u.startswith(("http://", "https://")) and u not in out:
                out.append(u)
        return out[:4]


class Dossiers(BaseModel):
    items: list[Dossier] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _shape(cls, data: Any) -> Any:
        if isinstance(data, list):
            return {"items": data}
        if isinstance(data, dict) and "items" not in data:
            for k in ("companies", "dossiers", "objects", "results"):
                if isinstance(data.get(k), list):
                    return {"items": data[k]}
        return data

    @field_validator("items", mode="before")
    @classmethod
    def _items(cls, v: Any) -> list:
        return [x for x in (v or []) if isinstance(x, (dict, Dossier))]


def dossier_prompt(frame: SelectionFrame, objs: list[dict[str, Any]]) -> str:
    def line(i: int, o: dict[str, Any]) -> str:
        also = [n for n in (o.get("names") or []) if n != o["name"]][:3]
        bits = [f"{i}. {o['name']}"]
        if also:
            bits.append(f"(also: {'; '.join(also)})")
        if o.get("website"):
            bits.append(f"— site {site_of(o['website'])}")
        if o.get("location"):
            bits.append(f"— {o['location']}")
        return " ".join(bits)
    knock = [a for a in frame.attributes if a.screen]
    conds = "\n".join(f"- {a.name}" + (f" (does NOT fit if: {a.knockout})" if a.knockout else "") for a in knock)
    # все признаки рамки, без весов: вес влияет на ранг, а не на то, что искать, — смена веса на остановке не должна
    # менять запрос досье и оплачивать поиск заново (этап З; вес 0 — «для сведения», сведения тоже нужны)
    keys = ", ".join(a.name for a in frame.attributes)[:600]
    return f"""Build a short dossier on each company below for a selection study. SEARCH THE WEB for EACH company
separately (its own name, local-language name, official site) — do not answer from memory when a search can answer.
Use your own knowledge only if the search finds nothing about the company, and then set "memory": true.

Study: {frame.refined_question}
A candidate is: {frame.object_kind}.
Inclusion rules: {'; '.join(frame.inclusion) or '—'}
Exclude: {'; '.join(frame.exclusion) or '—'}
{("Must-have conditions:" + chr(10) + conds) if conds else ""}
What matters for the choice: {keys or '—'}

Companies:
{chr(10).join(line(i + 1, o) for i, o in enumerate(objs))}

For each company:
- "website": the official site (own domain; not a marketplace, news or directory page), empty if not found;
- "location": country and city; "kind": what it is (manufacturer, brand owner, distributor, retailer, trading firm…);
- "products": what it makes or sells that is relevant to the study (≤25 words);
- "facts": the key facts for the choice — scale, channels, certifications, figures with the year (≤40 words);
- "fit": "yes" — the found pages show it meets the inclusion rules and no exclusion; "no" — pages show an exclusion
  or a failed must-have condition; "partly" — some conditions met, others unclear; "unknown" — nothing reliable found;
- "reason": why, by the rules above (≤30 words); "sources": 1–3 URLs of the pages you used (real URLs from the
  search, never invented).
Company names: exactly as given (original spelling), never translated.

Return JSON: {{"items": [{{"n": 1, "name": "<as given>", "website": "", "location": "", "kind": "", "products": "",
"facts": "", "fit": "yes|partly|no|unknown", "reason": "", "sources": [], "memory": false}}]}}"""


def dossier_line(d: dict[str, Any], limit: int = 400) -> str:
    """Досье одной строкой — для председателя и для «Дебатов»."""
    bits = [d.get("kind") or "", d.get("location") or "", d.get("products") or "", d.get("facts") or ""]
    s = "; ".join(b for b in bits if b)
    if d.get("reason"):
        s += f". Почему «{FIT_RU.get(d.get('fit', ''), '')}»: {d['reason']}"
    if d.get("memory"):
        s += " (по памяти модели, в интернете не подтверждено)"
    return s[:limit]


class PartLeader(BaseModel):
    n: int
    why: str = ""

    @model_validator(mode="before")
    @classmethod
    def _shape(cls, data: Any) -> Any:
        if isinstance(data, (int, str)) and str(data).strip().isdigit():
            return {"n": int(str(data).strip())}
        if isinstance(data, dict) and "n" not in data:
            for k in ("number", "id", "index", "row"):
                if str(data.get(k, "")).strip().isdigit():
                    return {**data, "n": int(str(data[k]).strip())}
        return data


class PartLeaders(BaseModel):
    """Лидеры одной части списка «подходят» (аудит 13.12, S09): номера строк этой части и почему."""
    leaders: list[PartLeader] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _shape(cls, data: Any) -> Any:
        if isinstance(data, list):
            return {"leaders": data}
        if isinstance(data, dict) and "leaders" not in data:
            for k in ("items", "strongest", "top", "companies"):
                if isinstance(data.get(k), list):
                    return {"leaders": data[k]}
        return data


def dossier_part_prompt(frame: SelectionFrame, rows_txt: str, part: int, parts: int, k: int) -> str:
    """Часть длинного списка «подходят» — с полными досье; все части видят одинаковые критерии задачи."""
    crit = "; ".join(f"{a.name}" + (f" ({a.better})" if a.better else "") for a in frame.attributes[:12])
    return f"""Part {part} of {parts} of the companies that fit a wide candidate search (each part is reviewed the same way,
so nobody is lost because the full list is too long for one prompt).

Study: {frame.refined_question}
Criteria: {crit or '—'}

Companies of this part (number. name: dossier):
{rows_txt}

Name up to {k} companies of THIS part the council should discuss. Include the leader by EACH key criterion when the
leaders differ (e.g. the largest capacity AND the best certification), and a borderline company whose missing fact
could make it the best. Judge only by the dossiers; do not add facts.
Return JSON: {{"leaders": [{{"n": row number, "why": "≤25 words: by which criterion, from the dossier"}}]}}"""


def dossier_conclusion_prompt(frame: SelectionFrame, fit_txt: str, maybe_txt: str, counts_txt: str, brief: bool) -> str:
    return f"""Write a short conclusion of a wide candidate search. Each company got a dossier from a web search; there is
no scoring table — the final choice will be discussed by a council of models afterwards. Do NOT rank precisely and
do NOT add facts that are not in the dossiers.

Study: {frame.refined_question}
{counts_txt}

Fit (by the dossier):
{fit_txt or '—'}

Unclear (some conditions not confirmed):
{maybe_txt or '—'}

Company names: exactly as given (original spelling), never translated.
Return JSON: {{"summary": "markdown, {'≤150' if brief else '≤300'} words: what the list looks like, which companies look
strongest for the council to discuss and why (from the dossiers), what is still unclear", "next_steps": ["concrete
step"], "risks": ["..."]}}"""


def _dossier_row(r: dict[str, Any]) -> str:
    """Строка таблицы отчёта по досье — из единой структуры итога (этап Ж): причина, оговорка «под вопросом» и вторая
    версия склеенного досье — те же, что на карточке сайта, в Excel и в файле финалистов."""
    d = r.get("dossier") or {}
    name = esc(r["name"]) + (f"<br>{esc(', '.join(r.get('names') or [])[:100])}" if r.get("names") else "")
    src = ", ".join(f"[{domain(u) or 'ссылка'}](<{u}>)" for u in (r.get("sources") or [])[:3]
                    if str(u).startswith(("http://", "https://")))
    why = esc(r.get("reason") or "")[:220] + (f" *({', '.join(r['marks'])})*" if r.get("marks") else "")
    if r.get("doubt"):
        why += f"<br>⚠ Под вопросом: {esc(r['doubt'])[:220]}"
    for v in r.get("versions") or []:
        why += f"<br>Другая версия досье — {esc(v)[:300]}"
    return (f"| {name} | {esc(site_of(r.get('website') or '') or '—')} | {esc(r.get('location') or '—')} | "
            f"{esc(dossier_line({**d, 'reason': '', 'location': '', 'memory': False}, 260)) or '—'} | {why or '—'} | "
            f"{src or '—'} |")


def dossier_report_md(sel: dict[str, Any], conclusion: Conclusion | None) -> str:
    """Отчёт «Отбора» по досье: вывод, три группы таблицами, не вошедшие в предел."""
    from .outcome import rows as outcome_rows
    rows = outcome_rows(sel)  # число необработанных — в охвате экрана решения над этим текстом
    out = []
    if conclusion and conclusion.summary:
        out.append(conclusion.summary.strip())
    if conclusion and conclusion.next_steps:
        out.append("**Следующие шаги:**\n" + "\n".join(f"- {s}" for s in conclusion.next_steps))
    st = sel.get("dossier_stats") or {}
    out.append(f"Досье собраны поиском в интернете: {st.get('searched', 0)} из {st.get('total', 0)} компаний"
               + (f", по памяти модели — {st['memory']}" if st.get("memory") else "")
               + ". Лучших из списка выбирает совет: кнопка «Обсудить финалистов советом» запускает «Подробное обсуждение» с этим "
                 "списком.")
    head = "| Компания | Сайт | Где | Кто и что делает | Почему | Источники |\n|---|---|---|---|---|---|\n"
    for g in ("fit", "maybe", "unfit"):
        part = [r for r in rows if r["status"] == g]
        if not part:
            continue
        note = {"fit": "", "maybe": "Часть условий не подтверждена или поиск не нашёл данных — стоит проверить.\n\n",
                "unfit": "По найденным страницам не проходят условия задания.\n\n"}[g]
        out.append(f"### {GROUP_RU[g]} ({len(part)})\n\n{note}" + head + "\n".join(_dossier_row(r) for r in part))
    pend = [r for r in rows if r["status"] == "pending"]
    if pend:  # с причиной — как в Excel и на сайте
        out.append(f"### Не вошли в предел кандидатов ({len(pend)})\n\n"
                   + "\n".join(f"- {esc(r['name'])}" + (f" — {esc(domain(r.get('website') or ''))}" if r.get("website") else "")
                               + (f": {esc(r['reason'])}" if r.get("reason") else "") for r in pend))
    if conclusion and conclusion.risks:
        out.append("### Риски\n\n" + "\n".join(f"- {r}" for r in conclusion.risks))
    return "\n\n".join(out)


def split_md(title: str, text: str, size: int) -> list[str]:
    """Длинный список финалистов — на файлы до size знаков, не разрывая карточку компании (у одного файла предел
    объёма: иначе хвост списка молча обрезался бы)."""
    blocks = re.split(r"\n(?=- \*\*|## )", text)
    parts: list[list[str]] = [[]]
    used = 0
    for b in blocks:
        if parts[-1] and used + len(b) + 1 > size:
            parts.append([])
            used = 0
        parts[-1].append(b)
        used += len(b) + 1
    n = len(parts)
    return [f"{title}" + (f" (часть {k} из {n})" if n > 1 else "") + "\n\n" + "\n".join(p)
            for k, p in enumerate(parts, 1)]


def other_versions(o: dict[str, Any]) -> list[str]:
    """Досье склеенных карточек, которые расходятся с основным: «Atlas LLC: не подходит — только розница; …»."""
    out = []
    for x in o.get("other_dossiers") or []:
        bits = [FIT_RU.get(x.get("fit") or "unknown", ""), x.get("reason") or "", x.get("facts") or ""]
        out.append(f"{x.get('name') or '—'}: " + " — ".join(b for b in bits if b)[:300])
    return out


def finalists_text(sel: dict[str, Any], groups: tuple[str, ...] = ("fit", "maybe"), limit: int | None = 120,
                   line: int = 600, head: list[str] | None = None) -> str:
    """Список с досье для «Дебатов»: подходящие и под вопросом, с сайтами и ссылками. Строки — из единой структуры
    итога (этап Ж): статус, причина, оговорка «под вопросом» и вторая версия склеенного досье — те же, что на сайте, в
    отчёте и Excel (аудит 13.12, S21: в файл попадала только положительная версия). head — сводка исходного отбора:
    статус, сколько не обработано, стоимость."""
    from .outcome import rows as outcome_rows
    out = []
    if head:
        out += ["## Исходный отбор", *[f"- {x}" for x in head], ""]
    rows = outcome_rows(sel)
    for g in groups:
        part = [r for r in rows if r["status"] == g][:limit]
        if not part:
            continue
        out.append(f"## {GROUP_RU[g]} ({len(part)})")
        for r in part:
            d = r.get("dossier") or {}
            site = r.get("website") or ""
            also = (r.get("names") or [])[:2]
            out.append(f"- **{r['name']}**" + (f" ({'; '.join(also)})" if also else "") + (f" — {site}" if site else "")
                       + f"\n  Статус: {r['status_ru']}" + (f" ({', '.join(r['marks'])})" if r.get("marks") else "")
                       + f"\n  {dossier_line(d, line)}"
                       + (f"\n  ⚠ Под вопросом: {r['doubt']}" if r.get("doubt") else "")
                       + "".join(f"\n  Другая версия досье — {v}" for v in r.get("versions") or [])
                       + (f"\n  Источники: {', '.join((r.get('sources') or [])[:3])}" if r.get("sources") else ""))
    return "\n".join(out)
