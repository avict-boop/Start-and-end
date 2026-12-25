"""Схемы ответов моделей на каждом этапе заседания.

Схемы строгие по смыслу, но терпимые к форме: модели часто присылают раздел ответа объектом или списком
вместо строки (особенно когда запрос задаёт разделы), называют поля по-своему или заворачивают ответ
в лишний уровень ({"proposal": {...}}). Такие ответы приводятся к нужному виду, а не отбрасываются.
"""
from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, Field, field_validator, model_validator


def to_text(v: Any, level: int = 3) -> str:
    """Любое значение -> Markdown-текст (объект с разделами -> заголовки, список -> пункты)."""
    if v is None:
        return ""
    if isinstance(v, str):
        return v
    if isinstance(v, (int, float, bool)):
        return str(v)
    if isinstance(v, dict):
        parts = []
        for k, val in v.items():
            body = to_text(val, min(level + 1, 6))
            if isinstance(val, (dict, list)):
                parts.append(f"{'#' * level} {k}\n\n{body}")
            else:
                parts.append(f"**{k}:** {body}")
        return "\n\n".join(p for p in parts if p.strip())
    if isinstance(v, (list, tuple)):
        lines = []
        for x in v:
            t = to_text(x, level)
            if t.strip():
                lines.append(f"- {t}" if "\n" not in t else t)
        return "\n".join(lines)
    return str(v)


def to_list(v: Any) -> list[str]:
    """Строка/объект/список -> список строк."""
    if v is None:
        return []
    if isinstance(v, str):
        return [v] if v.strip() else []
    if isinstance(v, dict):
        return [f"{k}: {to_text(val)}" for k, val in v.items()]
    if isinstance(v, (list, tuple)):
        return [t for t in (to_text(x) for x in v) if t.strip()]
    return [str(v)]


def _pick(d: dict, *names: str) -> Any:
    for n in names:
        if n in d and d[n] not in (None, "", [], {}):
            return d[n]
    return None


def _first_line(text: str) -> str:
    """Первая содержательная строка без разметки Markdown — как название."""
    for ln in text.splitlines():
        ln = re.sub(r"^[#>\-\s]+", "", ln)
        ln = re.sub(r"^\*\*[^*]{1,60}:\*\*\s*(?=\S)", "", ln)   # «**Раздел:** текст» -> «текст»
        ln = re.sub(r"^[*\s]+", "", ln)
        ln = re.sub(r"[*_`]+", "", ln).strip()
        if ln:
            return (ln[:77] + "…") if len(ln) > 80 else ln
    return "Вариант"


def _title_from(sections: dict) -> str:
    """Ответ прислан разделами {"краткий_вывод": "...", ...}: название — начало первого раздела, а не имя ключа."""
    for v in sections.values():
        t = _first_line(to_text(v))
        if t and t != "Вариант":
            return t
    k = next(iter(sections), "")
    return str(k).replace("_", " ").strip().capitalize() or "Вариант"


def _unwrap(data: Any, required: tuple[str, ...]) -> Any:
    """{"proposal": {...нужные поля...}} -> {...}."""
    if isinstance(data, dict) and not any(k in data for k in required) and len(data) == 1:
        inner = next(iter(data.values()))
        if isinstance(inner, dict):
            return inner
    return data


# Требование к оформлению ответа (структура, таблицы, длина, язык) — его выполняет председатель в итоге; в отличие от
# условия к самому варианту (срок, бюджет, место, обязательное свойство), оно не делает вариант непригодным.
FORMAT_REQ = re.compile(
    r"(\bответ(?!ствен)|формат|таблиц|\bраздел(?!ени)|структур[аеуы] ответ|на \w+ском языке|язык[еау]? ответ|"
    r"\bслов\b|\d+\s*слов|страниц|абзац|markdown|по пунктам|\d+\s*пункт|\bкратк(?!осроч)|подробн|перечисл|"
    r"заголов|\bотч[её]т|резюме|\bformat|\btable|\bsection|\bwords?\b|in \w+ language|\blength|\bbullet|"
    r"\bheading|\bsummary)", re.I)


# Поручение к самой работе (что искать, изучить, сравнить; вес критерия), а не свойство варианта. Если считать его
# условием, вариант «не подтверждён» просто потому, что в нём не сказано про вес критерия (аудит 25.12, F11).
WEIGHT_REQ = re.compile(r"\b(?:с\s+)?вес(?:ом|а)?\s*[—:=-]?\s*\d+\s*%|\bweight(?:ed)?\b[^.]{0,20}\d+\s*%", re.I)
TASK_REQ = re.compile(
    r"^\W*(?:отдельно\s+)?(?:цель\b|задача\b|оцени(?:ть|вать)|рассм(?:отреть|атривать)|проанализир|изуч(?:ить|ать)|"
    r"исследовать|сравни(?:ть|вать)|искать|поиск\s+(?:нач|вести)|начать\s+поиск|проверить,?\s+(?:не\s|есть\s|нет\s|ли\b)|"
    r"проверить\s+(?:наличие|присутствие)|goal\b|(?:evaluate|assess|analy[sz]e|compare|research|search|study|consider)\b)", re.I)
LIMIT_REQ = re.compile(r"не\s+(?:более|менее|выше|ниже|дороже|дешевле|позже|раньше|больше|меньше)|\b(?:до|от)\s+\d|максимум|"
                       r"минимум|строго|обязан|нельзя|запрещ|\b(?:at most|at least|no more than|must|under \d)", re.I)


def is_task(text: str) -> bool:
    """Вес критерия — всегда поручение; «оценить…», «рассмотреть…» — если в тексте нет предела или запрета."""
    t = text or ""
    return bool(WEIGHT_REQ.search(t) or (TASK_REQ.search(t) and not LIMIT_REQ.search(t)))


def requirement_kind(text: str) -> str:
    """Вид требования без подсказки модели: «format» — оформление ответа, «task» — поручение к работе, иначе
    «condition» — условие к варианту."""
    return "format" if FORMAT_REQ.search(text or "") else "task" if is_task(text) else "condition"


def _kind_word(k: Any, text: str) -> str:
    k = str(k or "").strip().lower()
    if k.startswith(("format", "формат", "present", "answer", "оформ")):
        return "format"
    if k.startswith(("task", "scope", "process", "work", "goal", "criteri", "method", "поруч", "задан", "задач", "цель")):
        return "task"
    if k.startswith(("cond", "услов", "constraint", "option", "hard", "must", "огранич")):
        return "task" if is_task(text) else "condition"
    return requirement_kind(text)


def _requirements(data: dict) -> None:
    """requirements: строки или объекты {"text", "kind"} → тексты и виды (condition | task | format) с одними номерами R1…"""
    reqs = data.get("requirements")
    if reqs is None:
        reqs = _pick(data, "hard_requirements", "must_have", "constraints")
    raw = reqs if isinstance(reqs, list) else to_list(reqs)
    given = data.get("requirement_kinds")
    given = given if isinstance(given, list) and len(given) == len(raw) else [None] * len(raw)
    texts, kinds = [], []
    for x, k in zip(raw, given):
        if isinstance(x, dict):
            t = to_text(_pick(x, "text", "requirement", "name", "description") or x).strip()
            k = _pick(x, "kind", "type") or k
        else:
            t = to_text(x).strip()
        if t:
            texts.append(t)
            kinds.append(_kind_word(k, t))
    data["requirements"] = texts[:40]  # предел — max_requirements в оркестраторе
    data["requirement_kinds"] = kinds[:40]


COND_FAIL = re.compile(r"^\W*(no\b|нет\b|fail|false|violat|break|не\s+(соответств|выполн|удовлетвор)|наруш)", re.I)
COND_PASS = re.compile(r"^\W*(yes\b|да\b|pass|ok\b|true|meets|satisf|соответств|выполн|удовлетвор)", re.I)
COND_UNCLEAR = re.compile(r"^\W*(unclear|unknown|n/?a\b|\?|неясн|не\s*ясн|неизвест|нет\s+данных|не\s+указ|"
                          r"cannot|can't|not\s+(stated|specified|mentioned)|спорн)", re.I)
QUOTE_RE = re.compile(r"[«“\"„]([^»”\"]{2,})[»”\"]")


def condition_mark(m: Any) -> dict[str, str] | None:
    """Отметка голосующего по одному условию → {"status": pass|fail|unclear, "quote": цитата из варианта, "note"}."""
    if isinstance(m, dict):
        text = to_text(_pick(m, "status", "verdict", "value", "result") or "")
        quote = to_text(_pick(m, "quote", "evidence") or "").strip()
        note = to_text(_pick(m, "note", "reason", "why") or "").strip()
    elif isinstance(m, bool):
        text, quote, note = ("yes" if m else "no"), "", ""
    else:
        text, quote, note = to_text(m), "", ""
    text = text.strip()
    if not text:
        return None
    hit = next(((st, x) for st, rx in (("unclear", COND_UNCLEAR), ("fail", COND_FAIL), ("pass", COND_PASS))
                if (x := rx.match(text))), None)
    if hit is None:
        return None
    status, found = hit
    rest = re.sub(r"^\w*", "", text[found.end():]).strip(" :—–-,.;\t\n")
    if not quote:
        q = QUOTE_RE.search(rest)
        quote = q.group(1).strip() if q else ""
    if not note:
        note = "" if rest.strip("«»“”\"„ ") == quote else rest
    return {"status": status, "quote": quote[:300], "note": note[:300]}


class Framing(BaseModel):
    """Шаг 0: председатель уточняет вопрос и формирует критерии."""

    refined_question: str
    criteria: list[str] = Field(min_length=1, max_length=7)
    requirements: list[str] = Field(default_factory=list)  # жёсткие требования запроса пользователя
    requirement_kinds: list[str] = Field(default_factory=list)  # по каждому: condition (к варианту) | task | format (к ответу)
    input_gaps: list[str] = Field(default_factory=list)    # что во входе обрезано или недоступно (по мнению председателя)

    @model_validator(mode="before")
    @classmethod
    def _shape(cls, data: Any) -> Any:
        data = _unwrap(data, ("refined_question", "criteria"))
        if isinstance(data, dict):
            data = dict(data)
            if "refined_question" not in data:
                data["refined_question"] = _pick(data, "question", "refined", "task") or ""
            crit = data.get("criteria")
            if isinstance(crit, str):
                crit = [c.strip(" -•\t") for c in re.split(r"[,;\n]", crit) if c.strip(" -•\t")]
            if isinstance(crit, dict):
                crit = list(crit)
            if isinstance(crit, list):
                crit = [to_text(c.get("name") if isinstance(c, dict) and c.get("name") else c) for c in crit][:7]
            data["criteria"] = crit
            data["refined_question"] = to_text(data["refined_question"])
            _requirements(data)
            data["input_gaps"] = [g for g in to_list(data.get("input_gaps")) if g.strip()][:10]
        return data


class RequirementList(BaseModel):
    """Обязательные требования запроса, когда критерии заданы вручную и постановки задачи нет (аудит 13.12, №06:
    без неё список условий был пуст, и ничто не мешало выбрать вариант, нарушающий срок из вопроса)."""

    requirements: list[str] = Field(default_factory=list)
    requirement_kinds: list[str] = Field(default_factory=list)
    input_gaps: list[str] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _shape(cls, data: Any) -> Any:
        data = _unwrap(data, ("requirements",))
        if isinstance(data, list):
            data = {"requirements": data}
        if isinstance(data, dict):
            data = dict(data)
            _requirements(data)
            data["input_gaps"] = [g for g in to_list(data.get("input_gaps")) if g.strip()][:10]
        return data


TEXT_ALIASES = ("answer", "content", "text", "proposal", "response", "solution", "body", "details", "description",
                "option", "result", "report")
KNOWN_PROPOSAL = {"title", "summary", "reasoning", "pros", "risks", "confidence", "sources",
                  "changes", "comparison", "borrowed", "position", "not_accepted",
                  "claims", "coverage", "unknowns", "what_would_change", "new_after_ledger",  # + режим «Исследование»
                  "edits", "insert_after", "delete_blocks", "omitted_for_length"}  # доработка правками


class Proposal(BaseModel):
    """Шаг 1: независимое предложение участника."""

    title: str
    summary: str
    reasoning: str = ""
    pros: list[str] = Field(default_factory=list)
    risks: list[str] = Field(default_factory=list)
    confidence: float = Field(default=0.5, ge=0, le=1)
    sources: list[str] = Field(default_factory=list)  # ссылки, на которые сослался автор (поиск в «Креативе»)

    @model_validator(mode="before")
    @classmethod
    def _shape(cls, data: Any) -> Any:
        data = _unwrap(data, ("title", "summary"))
        if not isinstance(data, dict):
            return data
        data = dict(data)
        sections: dict = {}
        patched = any(data.get(k) for k in ("edits", "insert_after", "delete_blocks"))
        if patched and data.get("summary") in (None, "", [], {}):
            data["summary"] = ""  # доработка правками: текст соберёт программа из блоков
            data.setdefault("title", "")  # заголовок — прежний, если автор его не прислал
        elif data.get("summary") in (None, "", [], {}):
            alt = _pick(data, *TEXT_ALIASES)
            if alt is not None:
                data["summary"] = alt
            else:
                # разделы ответа лежат прямо на верхнем уровне — собираем их в текст
                sections = {k: v for k, v in data.items() if k not in KNOWN_PROPOSAL}
                if sections:
                    data["summary"] = sections
        if isinstance(data.get("summary"), dict) and not sections:
            sections = data["summary"]
        if data.get("title") in (None, "", [], {}):
            alt = _pick(data, "name", "heading", "option_title", "headline")
            if alt is not None:
                data["title"] = alt
        if data.get("title") in (None, "", [], {}) and data.get("summary") not in (None, "", [], {}):
            data["title"] = _title_from(sections) if sections else _first_line(to_text(data["summary"]))
        if "reasoning" not in data:
            alt = _pick(data, "rationale", "justification", "why")
            if alt is not None:
                data["reasoning"] = alt
        return data

    @field_validator("title", "summary", "reasoning", mode="before")
    @classmethod
    def _text(cls, v: Any) -> str:
        return to_text(v)

    @field_validator("pros", "risks", mode="before")
    @classmethod
    def _list(cls, v: Any) -> list[str]:
        return to_list(v)

    @field_validator("sources", mode="before")
    @classmethod
    def _src(cls, v: Any) -> list[str]:
        if isinstance(v, list):  # [{"url": …, "title": …}] -> «url»
            v = [(_pick(x, "url", "link", "href", "source") or to_text(x)) if isinstance(x, dict) else x for x in v]
        return to_list(v)[:20]

    @field_validator("confidence", mode="before")
    @classmethod
    def _conf(cls, v: Any) -> float:
        if v is None or v == "":
            return 0.5
        try:
            x = float(str(v).strip().rstrip("%").replace(",", "."))
        except ValueError:
            return 0.5
        if 1 < x <= 100:
            x /= 100
        return min(max(x, 0.0), 1.0)


class Revision(Proposal):
    """Шаг 4: доработанное предложение после критики и сравнения с чужими вариантами."""

    changes: str = ""
    comparison: str = ""                                  # честное сравнение своего варианта с чужими
    borrowed: list[str] = Field(default_factory=list)     # что взято у других (с меткой варианта)
    not_accepted: list[str] = Field(default_factory=list)  # какую критику не принял и почему
    position: str = "improved"                            # kept | improved | switched (нормализуется в session)

    @field_validator("changes", "comparison", "position", mode="before")
    @classmethod
    def _rtext(cls, v: Any) -> str:
        return to_text(v)

    @field_validator("borrowed", "not_accepted", mode="before")
    @classmethod
    def _rlist(cls, v: Any) -> list[str]:
        return to_list(v)


def _score(v: Any) -> Any:
    """«7», «7/10», «7.5 из 10» -> 7.0."""
    if isinstance(v, str):
        m = re.match(r"\s*(\d+(?:[.,]\d+)?)", v)
        if m:
            return float(m.group(1).replace(",", "."))
    if isinstance(v, dict):
        return _score(_pick(v, "score", "value", "rating"))
    return v


class Review(BaseModel):
    label: str
    scores: dict[str, float]
    strengths: list[str] = Field(default_factory=list)
    weaknesses: list[str] = Field(default_factory=list)
    keep: list[str] = Field(default_factory=list)  # что стоит сохранить из варианта, даже если он не победит
    # режим «Исследование»: спорные утверждения (id утверждения + причина) и пропущенные подвопросы
    disputed_claims: list[dict[str, Any]] = Field(default_factory=list)
    decisive_claims: list[str] = Field(default_factory=list)  # посылки, на которых держится вывод варианта
    missing_subquestions: list[str] = Field(default_factory=list)

    @field_validator("decisive_claims", mode="before")
    @classmethod
    def _decisive(cls, v: Any) -> list[str]:
        out = []
        for x in v if isinstance(v, list) else ([v] if v else []):
            x = to_text(_pick(x, "claim_id", "id", "claim") or "") if isinstance(x, dict) else to_text(x)
            if x.strip():
                out.append(x.strip().upper())
        return out[:6]

    @field_validator("label", mode="before")
    @classmethod
    def _label(cls, v: Any) -> str:
        return to_text(v)

    @field_validator("scores", mode="before")
    @classmethod
    def _scores(cls, v: Any) -> Any:
        if isinstance(v, list):  # [{"criterion": "Цена", "score": 7}, ...]
            v = {to_text(_pick(x, "criterion", "name", "key")): _pick(x, "score", "value", "rating")
                 for x in v if isinstance(x, dict)}
        if isinstance(v, dict):
            return {str(k): _score(x) for k, x in v.items()}
        return v

    @field_validator("disputed_claims", mode="before")
    @classmethod
    def _disputed(cls, v: Any) -> list[dict[str, Any]]:
        out = []
        for x in v if isinstance(v, list) else ([v] if v else []):
            if isinstance(x, dict):
                cid = to_text(_pick(x, "claim_id", "id", "claim") or "")
                out.append({"claim_id": cid.strip(), "reason": to_text(_pick(x, "reason", "why", "note") or "")})
            elif isinstance(x, str) and x.strip():
                m = re.match(r"\s*([A-Z]-C\d+)\W*(.*)", x)
                out.append({"claim_id": m.group(1), "reason": m.group(2)} if m else {"claim_id": "", "reason": x})
        return out

    @field_validator("strengths", "weaknesses", "keep", "missing_subquestions", mode="before")
    @classmethod
    def _list(cls, v: Any) -> list[str]:
        return to_list(v)


class CritiqueSet(BaseModel):
    """Шаг 3: оценки участником чужих вариантов."""

    reviews: list[Review]
    scale_note: str = ""  # оценки пересчитаны из другой шкалы (0–100 → 1–10), см. voting.normalize_critique

    @model_validator(mode="before")
    @classmethod
    def _shape(cls, data: Any) -> Any:
        if isinstance(data, list):
            return {"reviews": data}
        if isinstance(data, dict) and "reviews" not in data:
            alt = _pick(data, "critique", "critiques", "evaluations", "assessments")
            if isinstance(alt, list):
                return {"reviews": alt}
            # {"A": {...}, "B": {...}} — отзывы по меткам
            if data and all(isinstance(v, dict) for v in data.values()):
                return {"reviews": [{"label": k, **v} for k, v in data.items()]}
        if isinstance(data, dict) and isinstance(data.get("reviews"), dict):
            return {"reviews": [{"label": k, **v} if isinstance(v, dict) else v for k, v in data["reviews"].items()]}
        return data


class Ballot(BaseModel):
    """Шаг 5: ранжирование вариантов от лучшего к худшему."""

    ranking: list[str]
    # варианты, которые голосующий не назвал: делят последнее место (ставит программа; аудит B-01)
    unranked: list[str] = Field(default_factory=list)
    rationale: str = ""
    keep_from_others: list[dict[str, str]] = Field(default_factory=list)  # «Быстрый ответ»: ценное из других вариантов
    # обязательные условия по каждому варианту: {"A": {"R2": {"status": "pass|fail|unclear", "quote": "…"}}}
    conditions: dict[str, dict[str, dict[str, str]]] = Field(default_factory=dict)

    @field_validator("conditions", mode="before")
    @classmethod
    def _conditions(cls, v: Any) -> dict[str, dict[str, dict[str, str]]]:
        """Терпимо к форме: {"A": {"R2": "no: «цитата»"}}, {"A": [{"id": "R2", "status": "no"}]} или
        [{"label": "A", "req": "R2", "status": "no", "quote": "…"}]."""
        rows: list[tuple[Any, Any, Any]] = []
        if isinstance(v, dict):
            for label, marks in v.items():
                if isinstance(marks, dict):
                    rows += [(label, rid, m) for rid, m in marks.items()]
                elif isinstance(marks, list):
                    rows += [(label, _pick(m, "id", "req", "requirement", "condition") if isinstance(m, dict) else None, m)
                             for m in marks]
        elif isinstance(v, list):
            rows += [(_pick(m, "label", "option", "proposal"), _pick(m, "id", "req", "requirement", "condition"), m)
                     for m in v if isinstance(m, dict)]
        out: dict[str, dict[str, dict[str, str]]] = {}
        for label, rid, m in rows:
            lab = re.sub(r"^(PROPOSAL|OPTION|ВАРИАНТ|ПРЕДЛОЖЕНИЕ)\s*", "", to_text(label).strip().upper()).strip(" .:()[]\"'")
            num = re.search(r"\d+", to_text(rid))
            mark = condition_mark(m)
            if lab and num and mark:
                out.setdefault(lab, {})[f"R{int(num.group(0))}"] = mark
        return out

    @field_validator("keep_from_others", mode="before")
    @classmethod
    def _keep(cls, v: Any) -> list[dict[str, str]]:
        out = []
        for x in v if isinstance(v, list) else ([v] if v else []):
            if isinstance(x, dict):
                idea = to_text(_pick(x, "idea", "text", "keep") or "").strip()
                if idea:
                    out.append({"label": to_text(x.get("label") or "").strip().upper()[:1], "idea": idea})
            elif to_text(x).strip():
                out.append({"label": "", "idea": to_text(x).strip()})
        return out[:3]

    @field_validator("ranking", mode="before")
    @classmethod
    def _ranking(cls, v: Any) -> Any:
        if isinstance(v, str):  # «B > A > C», «B, A, C»
            return [x.strip() for x in re.split(r"[>,;\n]|\s+-\s+", v) if x.strip()]
        if isinstance(v, list):
            return [to_text(_pick(x, "label", "proposal", "option") if isinstance(x, dict) else x) for x in v]
        return v

    @field_validator("rationale", mode="before")
    @classmethod
    def _text(cls, v: Any) -> str:
        return to_text(v)


class ImageNote(BaseModel):
    name: str
    description: str

    @field_validator("name", "description", mode="before")
    @classmethod
    def _text(cls, v: Any) -> str:
        return to_text(v)


class ImageNotes(BaseModel):
    """Описание картинок для моделей, которые не умеют смотреть на изображения."""

    images: list[ImageNote]


class Claim(BaseModel):
    claim: str
    status: str = "unclear"  # confirmed | refuted | unclear (нормализуется в session)
    note: str = ""
    sources: list[str] = Field(default_factory=list)

    @field_validator("claim", "status", "note", mode="before")
    @classmethod
    def _text(cls, v: Any) -> str:
        return to_text(v)

    @field_validator("sources", mode="before")
    @classmethod
    def _list(cls, v: Any) -> list[str]:
        return to_list(v)


class FactCheck(BaseModel):
    """Проверка ключевых фактических утверждений одного варианта."""

    claims: list[Claim] = Field(default_factory=list)
    summary: str = ""

    @field_validator("summary", mode="before")
    @classmethod
    def _text(cls, v: Any) -> str:
        return to_text(v)


class IdeaDecision(BaseModel):
    """Решение председателя по идее, которую критики советовали сохранить: включена в ответ или отклонена."""

    id: str
    decision: str = ""  # included | rejected | deferred | not_addressed (нормализуется в session; пусто — не решено)
    reason: str = ""

    @model_validator(mode="before")
    @classmethod
    def _shape(cls, data: Any) -> Any:
        if isinstance(data, dict):
            data = dict(data)
            if data.get("id") in (None, ""):
                data["id"] = _pick(data, "idea_id", "ref", "key", "idea") or ""
            if data.get("reason") in (None, ""):
                data["reason"] = _pick(data, "why", "note", "comment", "explanation") or ""
            if data.get("decision") in (None, ""):
                data["decision"] = _pick(data, "status", "verdict", "action") or ""
        return data

    @field_validator("id", "decision", "reason", mode="before")
    @classmethod
    def _text(cls, v: Any) -> str:
        return to_text(v)


class Verdict(BaseModel):
    """Шаг 6: итоговое решение председателя."""

    winner: str
    final_answer: str
    why: str
    dissent: list[str] = Field(default_factory=list)
    risks: list[str] = Field(default_factory=list)
    deviation: str = ""   # если победитель не лидер голосования — причина (fact | risk | process) и пояснение
    ideas: list[IdeaDecision] = Field(default_factory=list)  # по каждой идее «стоит сохранить» — взята или нет
    acceptable: bool = True  # «Выбор из вариантов»: false — ни один вариант не подходит
    decisive_defects: list[str] = Field(default_factory=list)  # почему не подходит (с цитатой)
    unfinished: str = ""  # итог не завершён (председатель не ответил): почему — рекомендация не окончательная
    new_numbers: list[str] = Field(default_factory=list)  # числа итога, которых нет в материалах (ставит программа)

    @model_validator(mode="before")
    @classmethod
    def _shape(cls, data: Any) -> Any:
        data = _unwrap(data, ("winner", "final_answer"))
        if not isinstance(data, dict):
            return data
        data = dict(data)
        if data.get("final_answer") in (None, "", [], {}):
            alt = _pick(data, "answer", "final", "decision", "summary", "content", "text", "result")
            if alt is not None:
                data["final_answer"] = alt
        if data.get("why") in (None, "", [], {}):
            data["why"] = _pick(data, "reasoning", "rationale", "justification") or ""
        return data

    @field_validator("winner", "final_answer", "why", "deviation", mode="before")
    @classmethod
    def _text(cls, v: Any) -> str:
        return to_text(v)

    @field_validator("dissent", "risks", mode="before")
    @classmethod
    def _list(cls, v: Any) -> list[str]:
        return to_list(v)



class SupplementNeeded(ValueError):
    """Ответ годен, но в нём не хватает части (например, фактов о некоторых объектах задания). Вместо того чтобы
    пересылать модели весь её ответ и просить переписать его заново, сессия задаёт короткую дозаявку
    (supplement_prompt → schema) и добавляет ответ к принятому (merge)."""

    def __init__(self, message: str, obj: Any, supplement_prompt: str, schema: type, merge: Any, what: str = ""):
        super().__init__(message)
        self.obj = obj
        self.supplement_prompt = supplement_prompt
        self.schema = schema
        self.merge = merge
        self.what = what
