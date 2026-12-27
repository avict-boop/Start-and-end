"""«Креатив»: идеи — отдельные единицы (аудит 13.12, №13).

Раньше оценивались авторские списки целиком: четыре автора вернули по одной одинаковой строке — и та же строка прошла
в голосование под четырьмя метками, а итог из одной строки был принят как «шорт-лист». Теперь программа:

- разбирает каждый вариант на идеи: текст, направление (ближайший заголовок), «почему», отметка [смело];
- склеивает одинаковые идеи разных авторов в одну (с метками и авторами всех) и считает охват: сколько уникальных
  идей, направлений, смелых, какие варианты — буквальные копии друг друга;
- вариант с малым числом разных идей получает одну короткую дозаявку — новые идеи в направлениях, которых у автора
  не было (ответ принят, недостающее дописывается; не повтор всего ответа);
- председатель собирает шорт-лист из этого пула — из разных направлений, со смелыми, с номерами K…; если уникальных
  идей мало, он говорит, сколько их на самом деле, а не дописывает свои под видом идей совета;
- ссылки, на которые сослались авторы («sources»), сохраняются и доходят до итога — их сохранность проверяется
  отдельно от достоверности (программа их не открывала).

Функции только читают варианты — их можно применить и к сохранённому заседанию.
"""
from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, Field, field_validator, model_validator

from .schemas import SupplementNeeded, _pick, to_text

MIN_IDEAS = 5          # меньше разных идей в варианте — одна дозаявка (задание просит 12–20)
POOL_PROMPT_MAX = 150  # идей пула в запросе председателю

_HEAD_RE = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$")
_BOLD_HEAD_RE = re.compile(r"^\s{0,3}\*\*([^*]{2,80}?)\*\*\s*:?\s*$")
_ITEM_RE = re.compile(r"^\s*(?:[-*•–]|\d{1,2}[.)])\s+(.+)$")
_BOLD_LINE_RE = re.compile(r"^\s*\*\*(.+?)\*\*\s*[—–:-]\s*(.+)$")
_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
_BOLD_TAG = re.compile(r"\[\s*(?:смело|смелая|смелое|bold|risky|daring)\s*\]", re.I)
# пункты под такими заголовками — не новые идеи: «Мой топ-3» повторяет названные, «клише» — чего избегали
_SKIP_HEAD = re.compile(r"клише|clich|избега|avoid|топ|\btop\b|итог|риск|risk|почему|why\b|источник|source", re.I)
_URL_RE = re.compile(r"https?://\S+")


def idea_key(text: str) -> str:
    """Одинаковая идея в разном написании: регистр, кавычки, знаки, «ё»."""
    t = re.sub(r"[^\w\s]", " ", str(text or "").lower().replace("ё", "е"))
    return re.sub(r"\s+", " ", t).strip()


def _clean(text: str) -> str:
    t = re.sub(r"[*_`]+", "", str(text or ""))
    return re.sub(r"\s+", " ", t).strip(" «»\"'—–-:;,.").strip()


def parse_ideas(text: str) -> list[dict[str, Any]]:
    """Идеи из текста варианта: пункты списка (идея — жирным, потом «почему») или строки «**идея** — почему»;
    направление — ближайший заголовок выше. Ничего такого нет — короткий ответ: каждая строка (до трёх) — идея."""
    out: list[dict[str, Any]] = []
    direction, skip = "", False
    for line in str(text or "").splitlines():
        h = _HEAD_RE.match(line) or _BOLD_HEAD_RE.match(line)
        if h:
            direction = _clean(h.group(1))
            skip = bool(_SKIP_HEAD.search(direction))
            continue
        if skip:
            continue
        m = _ITEM_RE.match(line)
        bl = None if m else _BOLD_LINE_RE.match(line)
        if not m and not bl:
            continue
        body = (m.group(1) if m else line).strip()
        b = _BOLD_RE.search(body)
        if b and not _BOLD_TAG.fullmatch(b.group(1).strip()):
            idea, why = b.group(1), body[b.end():]
        else:
            parts = re.split(r"\s+[—–-]\s+|:\s+", _BOLD_TAG.sub("", body), maxsplit=1)
            idea, why = parts[0], parts[1] if len(parts) > 1 else ""
            if len(_clean(idea)) > 120:  # длинный пункт без выделения — пояснение, а не идея
                continue
        idea = _clean(_BOLD_TAG.sub("", idea))
        if len(idea) < 2 or _URL_RE.match(idea):
            continue
        out.append({"text": idea[:200], "direction": direction[:80], "why": _clean(_BOLD_TAG.sub("", why))[:300],
                    "bold": bool(_BOLD_TAG.search(line))})
    if not out:
        lines = [_clean(x) for x in str(text or "").splitlines() if _clean(x)]
        if 0 < len(lines) <= 3:
            out = [{"text": x[:200], "direction": "", "why": "", "bold": False} for x in lines if len(x) <= 200]
    return out


def _has_list(text: str) -> bool:
    return any(_ITEM_RE.match(ln) or _BOLD_LINE_RE.match(ln) for ln in str(text or "").splitlines())


_NO_DIRECTION = re.compile(r"^(другие идеи|без направления|other ideas)$", re.I)


def proposal_sources(p: Any) -> list[str]:
    """Ссылки, на которые сослался автор: поле «sources» (раньше терялось — в варианте такого поля не было)."""
    urls = []
    for u in getattr(p, "sources", None) or []:
        m = _URL_RE.search(str(u))
        if m and m.group(0) not in urls:
            urls.append(m.group(0).rstrip(".,;)"))
    return urls


def idea_pool(proposals: dict[str, Any], authors: dict[str, str | None] | None = None,
              initial: dict[str, Any] | None = None) -> dict[str, Any]:
    """Пул идей всех вариантов: одинаковые склеены (метки и авторы — все), номера K1…; охват — сколько идей
    названо и сколько из них разных, направлений, смелых, какие варианты — копии друг друга, сколько ссылок."""
    authors = authors or {}
    units: dict[str, dict[str, Any]] = {}
    raw = 0
    by_label: dict[str, int] = {}
    for label, p in proposals.items():
        items = parse_ideas(getattr(p, "summary", "") or "")
        by_label[label] = len({idea_key(i["text"]) for i in items})
        for it in items:
            k = idea_key(it["text"])
            if not k:
                continue
            raw += 1
            u = units.get(k)
            if u is None:
                u = units[k] = {"text": it["text"], "direction": it["direction"], "why": it["why"],
                                "bold": it["bold"], "labels": [], "authors": []}
            if label not in u["labels"]:
                u["labels"].append(label)
            a = authors.get(label)
            if a and a not in u["authors"]:
                u["authors"].append(a)
            u["bold"] = u["bold"] or it["bold"]
            u["direction"] = u["direction"] or it["direction"]
            u["why"] = u["why"] or it["why"]
    ideas = list(units.values())
    for n, u in enumerate(ideas, 1):
        u["id"] = f"K{n}"
    texts: dict[str, list[str]] = {}
    for label, p in proposals.items():
        texts.setdefault(idea_key(getattr(p, "summary", "") or ""), []).append(label)
    copies = [g for k, g in texts.items() if k and len(g) > 1]
    sources = {label: urls for label, p in proposals.items() if (urls := proposal_sources(p))}
    cov = {"proposals": len(proposals), "raw": raw, "unique": len(ideas),
           "directions": len({idea_key(u["direction"]) for u in ideas
                              if u["direction"] and not _NO_DIRECTION.match(u["direction"])}),
           "bold": sum(1 for u in ideas if u["bold"]), "shared": sum(1 for u in ideas if len(u["labels"]) > 1),
           "copies": copies, "by_label": by_label, "sources": len({x for v in sources.values() for x in v})}
    if initial:
        first = {idea_key(i["text"]) for p in initial.values() for i in parse_ideas(getattr(p, "summary", "") or "")}
        cov["initial_unique"] = len(first - {""})
    return {"ideas": ideas, "coverage": cov, "sources": sources}


def pool_note(pool: dict[str, Any]) -> str:
    """Добавка к заданию председателя на итоге: пул уникальных идей и честное число."""
    cov = pool.get("coverage") or {}
    ideas = pool.get("ideas") or []
    if not ideas:
        return ""
    lines = [(f"- {u['id']} [{u['direction'] or 'no direction'}]{' [смело]' if u['bold'] else ''} {u['text']}"
              f" ({', '.join(u['labels'])})").replace("{", "(").replace("}", ")") for u in ideas[:POOL_PROMPT_MAX]]
    more = f"\n… and {len(ideas) - POOL_PROMPT_MAX} more in the proposals" if len(ideas) > POOL_PROMPT_MAX else ""
    copies = cov.get("copies") or []
    src = pool.get("sources") or {}
    return (f"""

IDEA POOL (built by the program from all proposals after revision): {cov.get('unique', len(ideas))} unique ideas (of \
{cov.get('raw', len(ideas))} listed), {cov.get('directions', 0)} directions, {cov.get('bold', 0)} bold."""
            + (" Identical proposals (one text under several labels — count it ONCE, not as independent support): "
               + "; ".join(" = ".join(g) for g in copies) + "." if copies else "")
            + f"""
{chr(10).join(lines)}{more}
Build the shortlist from this pool: prefer ideas from DIFFERENT directions, include bold ones, credit each idea with
its id (K…) and labels. The number of ideas is what it is: if the pool has fewer unique ideas than the shortlist size,
list only those and say plainly how many unique ideas the council produced — do not pad the list with your own ideas
presented as the council's (mark any of yours «(добавлено председателем)»)."""
            + ("\nURLs the authors cited (kept by the program, NOT verified — do not present them as checked): "
               + "; ".join(f"{lb}: {', '.join(us[:5])}" for lb, us in src.items()) if src else ""))


class CreativeIdea(BaseModel):
    text: str
    direction: str = ""
    why: str = ""
    bold: bool = False

    @model_validator(mode="before")
    @classmethod
    def _shape(cls, data: Any) -> Any:
        if isinstance(data, str):
            return {"text": data}
        if isinstance(data, dict):
            data = dict(data)
            if data.get("text") in (None, ""):
                data["text"] = _pick(data, "idea", "name", "title", "line", "concept") or ""
            if data.get("direction") in (None, ""):
                data["direction"] = _pick(data, "approach", "theme", "group", "category", "tone") or ""
            if data.get("why") in (None, ""):
                data["why"] = _pick(data, "reason", "rationale", "note", "explanation") or ""
            if data.get("bold") in (None, ""):
                data["bold"] = bool(_pick(data, "risky", "daring", "смело"))
        return data

    @field_validator("text", "direction", "why", mode="before")
    @classmethod
    def _t(cls, v: Any) -> str:
        return to_text(v)

    @field_validator("bold", mode="before")
    @classmethod
    def _b(cls, v: Any) -> bool:
        return v if isinstance(v, bool) else str(v).strip().lower() in ("true", "yes", "да", "1", "смело")


class IdeasAddon(BaseModel):
    ideas: list[CreativeIdea] = Field(default_factory=list)

    @field_validator("ideas", mode="before")
    @classmethod
    def _lst(cls, v: Any) -> Any:
        return v if isinstance(v, list) else []


def check_variety(p: Any) -> Any:
    """Мало разных идей — одна короткая дозаявка: новые идеи в направлениях, которых у автора не было. Ответ принят,
    новые идеи дописываются в его текст (разделом «Дополнительные направления»)."""
    items = parse_ideas(getattr(p, "summary", "") or "")
    have = {idea_key(i["text"]) for i in items} - {""}
    if len(have) >= MIN_IDEAS:
        return p
    dirs = sorted({i["direction"] for i in items if i["direction"]})
    need = max(8, 12 - len(have))
    listed = "; ".join(f"«{i['text']}»" for i in items[:20]) or f"«{_clean(getattr(p, 'title', ''))[:120]}»"
    prompt = (f"Your answer was accepted, but it has only {len(have)} distinct idea(s): {listed}"
              + (f" (directions: {'; '.join(dirs)})" if dirs else "")
              + f". This creative task needs 12-20 ideas in at least 4 clearly different directions. Add {need} NEW "
              "ideas in directions you have NOT used yet (other approaches, tones, metaphors), mark 2 of them bold. Do "
              "not repeat your ideas. Reply with ONE JSON object containing ONLY the new ideas: "
              '{"ideas": [{"text": "the idea itself (name / concept / line)", "direction": "short direction name", '
              '"why": "one line on why it works", "bold": false}]}')

    def merge(addon: IdeasAddon, p: Any = p) -> Any:
        new: list[CreativeIdea] = []
        seen = set(have)
        for i in addon.ideas:
            k = idea_key(i.text)
            if k and k not in seen:
                seen.add(k)
                new.append(i)
        if not new:
            return p
        base = str(p.summary).rstrip()
        if items and not _has_list(base):  # короткий ответ без списка — его идеи тоже пунктами, иначе потеряются
            base = "\n".join(f"- **{i['text']}**" for i in items)
        groups: dict[str, list[CreativeIdea]] = {}
        for i in new:
            groups.setdefault(_clean(i.direction) or "Другие идеи", []).append(i)
        block = "\n\n## Дополнительные направления\n" + "".join(
            f"\n### {d}\n" + "\n".join(f"- **{_clean(i.text)}**" + (f" — {_clean(i.why)}" if i.why else "")
                                       + (" **[смело]**" if i.bold else "") for i in items_)
            for d, items_ in groups.items())
        return p.model_copy(update={"summary": base + block})

    raise SupplementNeeded(f"only {len(have)} distinct ideas", p, prompt, IdeasAddon, merge,
                           what=f"новые идеи в других направлениях (было разных: {len(have)})")


def coverage_screen(d: dict[str, Any]) -> dict[str, Any]:
    """Экран итога «Креатива» (как у «Отбора» по досье): решения нет — есть список идей; охват и что может его
    изменить. Старые заседания без пула — без экрана."""
    pool = d.get("creative") or {}
    cov = pool.get("coverage") or {}
    if not cov.get("proposals"):
        return {}
    u, raw, dirs, bold = cov.get("unique", 0), cov.get("raw", 0), cov.get("directions", 0), cov.get("bold", 0)
    first = cov.get("initial_unique")
    lines = [f"Идей названо {raw}, разных {u}" + (f" (в первых вариантах было {first})" if first and first != u else "")
             + "."]
    if cov.get("shared"):
        lines.append(f"Одну и ту же идею предложили несколько вариантов: {cov['shared']}.")
    if cov.get("sources"):
        lines.append(f"Ссылок авторов сохранено: {cov['sources']} (программа их не открывала).")
    gaps: list[str] = []
    n = cov.get("proposals", 0)
    if u < MIN_IDEAS:
        gaps.append(f"Разных идей всего {u} — выбирать почти не из чего: перезапустите с другими моделями или уточните "
                    "задание.")
    elif dirs and dirs < 3:
        gaps.append(f"Направлений всего {dirs} — идеи похожи; другие подходы могут дать сильнее.")
    for g in cov.get("copies") or []:
        gaps.append(f"Варианты {', '.join(g)} — один и тот же текст: это не {len(g)} независимых мнения, а одно.")
    if n and u and cov.get("shared", 0) * 2 > u:
        gaps.append("Больше половины идей повторяются у разных авторов — разброс меньше, чем кажется по числу "
                    "вариантов.")
    gaps.append("Товарные знаки, домены и звучание на других языках совет не проверял — проверьте перед выбором.")
    return {"kind": "creative", "status": "list", "title": "Список идей", "leader": [],
            "head": f"Разных идей {u} · направлений {dirs} · смелых {bold}", "covers": [], "reasons": [], "rows": [],
            "changes": [{"kind": "coverage", "text": g} for g in gaps][:8], "conditions": False,
            "scope": "шорт-лист — из всех вариантов, не только победителя",
            "changes_title": "Что может изменить список",
            "quiet": "Ничего существенного: идей достаточно, направления разные.",
            "evidence": {"objects": u}, "coverage": {"lines": lines, "gaps": gaps, "complete": len(gaps) <= 1},
            "ideas": [{k: x.get(k) for k in ("id", "text", "direction", "labels", "bold")}
                      for x in (pool.get("ideas") or [])[:300]]}
