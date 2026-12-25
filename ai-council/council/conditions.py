"""Обязательные условия к варианту: статус «да / нет / неизвестно / спорно» по каждому варианту (аудит 13.12, Г1).

Требования запроса бывают трёх видов: условие к самому варианту (срок, бюджет, место, обязательное свойство),
поручение к работе (цель, что искать и сравнить, веса критериев) и оформление ответа (структура, таблицы, длина, язык).
Поручения и оформление выполняет председатель в итоге — по ним вариант не отсеивается. Условия отмечает каждый голосующий у каждого варианта; отметки сводятся здесь:

- «нет» (установленное нарушение) — так считает большинство судивших вариант, и хотя бы у одного из них есть
  дословная цитата из текста варианта (программа её находит) либо все судившие (не меньше двух) единодушны.
  Одного неподтверждённого замечания мало;
- «спорно» — нарушение отметил кто-то, но оно не установлено;
- «неизвестно» — вариант об этом не говорит (так считает не меньше половины) или его никто не судил;
- «да» — остальные случаи.

Вариант с установленным «нет» не может стать победителем, пока есть варианты без него; если нарушают все —
подходящих нет. Победитель с «неизвестно» или «спорно» — условный выбор: что подтвердить, показывается рядом.
"""
from __future__ import annotations

import re
from typing import Any

STATUS_RU = {"pass": "да", "fail": "нет", "unknown": "неизвестно", "conflict": "спорно"}
STATUS_EN = {"pass": "yes", "fail": "NO", "unknown": "UNKNOWN", "conflict": "DISPUTED"}
ORDER = {"fail": 3, "conflict": 2, "unknown": 1, "pass": 0}


def conditions_of(req: list[str] | None, kinds: list[str] | None) -> list[dict[str, str]]:
    """Условия к варианту с прежними номерами R1, R2… (номер — по полному списку требований)."""
    kinds = list(kinds or [])
    return [{"id": f"R{i}", "text": t} for i, t in enumerate(req or [], 1)
            if (kinds[i - 1] if i - 1 < len(kinds) else "condition") == "condition"]


def option_text(p: Any) -> str:
    """Весь текст варианта, в котором ищется цитата."""
    parts = [getattr(p, k, "") or "" for k in ("title", "summary", "reasoning")]
    parts += list(getattr(p, "pros", None) or []) + list(getattr(p, "risks", None) or [])
    return "\n".join(str(x) for x in parts)


def _norm(s: str) -> str:
    s = str(s or "").casefold().replace("ё", "е")
    return " ".join(re.sub(r"[^\w]+", " ", s).split())


def quote_found(quote: str, text: str) -> bool:
    """Цитата есть в тексте варианта (без учёта регистра, пунктуации и пробелов)."""
    q = _norm(quote)
    return len(q) >= 3 and q in _norm(text)


def judge(conds: list[dict[str, str]], proposals: dict[str, Any], authors: dict[str, str | None],
          ballots: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Сводка отметок голосующих → {метка: {"status", "items": {R: {...}}}}; пусто, если условий нет."""
    if not conds:
        return {}
    out: dict[str, dict[str, Any]] = {}
    for label, p in proposals.items():
        text = option_text(p)
        items: dict[str, dict[str, Any]] = {}
        for cnd in conds:
            rid = cnd["id"]
            marks = []
            for voter, bl in ballots.items():
                if authors.get(label) == voter:
                    continue
                m = ((getattr(bl, "conditions", None) or {}).get(label) or {}).get(rid)
                if m:
                    marks.append((voter, m))
            fails = [(v, m) for v, m in marks if m["status"] == "fail"]
            quoted = [m["quote"] for _, m in fails if m.get("quote") and quote_found(m["quote"], text)]
            unclear = sum(1 for _, m in marks if m["status"] == "unclear")
            n, f = len(marks), len(fails)
            if not n:
                st = "unknown"
            elif f * 2 > n and (quoted or (f == n and n >= 2)):
                st = "fail"
            elif f:
                st = "conflict"
            elif unclear * 2 >= n:
                st = "unknown"
            else:
                st = "pass"
            items[rid] = {"status": st, "judged": n, "fail": f, "unclear": unclear, "pass": n - f - unclear,
                          "quotes": list(dict.fromkeys(quoted))[:3],
                          "unverified": [m["quote"] for _, m in fails if m.get("quote") and m["quote"] not in quoted][:2],
                          "notes": [m["note"] for _, m in marks if m["status"] != "pass" and m.get("note")][:3],
                          "by": {"fail": [v for v, _ in fails],
                                 "unclear": [v for v, m in marks if m["status"] == "unclear"]}}
        out[label] = {"status": overall(items), "items": items}
    return out


def overall(items: dict[str, dict[str, Any]]) -> str:
    """Статус варианта — худший из статусов условий."""
    return max((x["status"] for x in items.values()), key=lambda s: ORDER[s], default="pass")


def excluded(elig: dict[str, dict[str, Any]]) -> set[str]:
    """Варианты с установленным нарушением."""
    return {l for l, e in elig.items() if e["status"] == "fail"}


def issues(e: dict[str, Any], conds: list[dict[str, str]] | None = None, *, lang: str = "ru") -> list[str]:
    """Что не так у варианта: «R2 — нет: «23 дня»», «R4 — неизвестно»."""
    names = STATUS_RU if lang == "ru" else STATUS_EN
    text = {c["id"]: c["text"] for c in conds or []}
    out = []
    for rid, x in (e.get("items") or {}).items():
        if x["status"] == "pass":
            continue
        q = x["quotes"][0] if x.get("quotes") else (x.get("notes") or [""])[0]
        head = f"{rid}" + (f" «{text[rid]}»" if rid in text and lang == "ru" else "")
        out.append(f"{head} — {names[x['status']]}" + (f": «{q}»" if q and x.get("quotes") else f" ({q})" if q else ""))
    return out


def block(conds: list[dict[str, str]], elig: dict[str, dict[str, Any]]) -> str:
    """Сводка для председателя (по-английски, как остальные задания)."""
    if not conds or not elig:
        return ""
    lines = ["Hard conditions the chosen option itself must satisfy (format requirements are not among them): "
             + "; ".join(f"{c['id']} {c['text']}" for c in conds) + ".",
             "Voters checked every option against them. NO = established violation (most voters who judged the "
             "option found it, backed by a verbatim quote from the option text); DISPUTED = some voters found a "
             "violation, but it is not established; UNKNOWN = the option does not say enough, or nobody judged it."]
    for label, e in elig.items():
        parts = []
        for rid, x in e["items"].items():
            s = f"{rid} {STATUS_EN[x['status']]}"
            if x["status"] == "fail" and x["quotes"]:
                s += f" («{x['quotes'][0]}»)"
            elif x["status"] != "pass" and x["notes"]:
                s += f" ({x['notes'][0][:120]})"
            if x["judged"]:
                s += f" [{x['fail']} of {x['judged']} voters: violation]" if x["fail"] else ""
            parts.append(s)
        lines.append(f"{label}: " + "; ".join(parts))
    return "\n".join(lines)


INFO_ONLY = ("The user switched OFF the selection rules for hard conditions: the statuses above are for information "
             "only. Choose by the vote as usual; name any established violation of the winner in \"risks\".")


def rule(elig: dict[str, dict[str, Any]], labels: list[str]) -> str:
    """Правило выбора для председателя по статусам."""
    excl = [l for l in labels if l in excluded(elig)]
    if not elig:
        return ""
    allowed = [l for l in labels if l not in excl]
    if not allowed:
        return ("Every option has an established violation of a hard condition: set \"acceptable\": false, keep "
                "\"winner\" as the best-ranked option, list the decisive violations (condition and quote) in "
                "\"decisive_defects\", and say in final_answer plainly that no option meets the conditions and what "
                "minimal change would make the best one acceptable. Do not present any option as meeting them.")
    out = ""
    if excl:
        out = (f"Options {', '.join(excl)} have an established violation and CANNOT be the winner — choose among "
               f"{', '.join(allowed)}. ")
    return out + ("If the winner has an UNKNOWN or DISPUTED condition, the choice is conditional: say so in \"why\" "
                  "and name what must be confirmed before acting on it.")
