"""«Что поняла программа» (этап Е): до запуска, без вызова моделей — что программа возьмёт из задания как есть.

Объекты — строки нумерованной таблицы задания (их программа сама использует для разбиения на части и как подсказку
«Отбору»). Ваши обязательные условия — дословно, первыми в списке требований. Фразы задания, похожие на условия, —
подсказка: председатель извлекает условия и сам, но фразу, добавленную в «Обязательные условия», он уже не сможет
переформулировать или потерять."""
from __future__ import annotations

import re
from typing import Any

from .session import clean_conditions
from .splitter import table_rows

MAX_SHOWN = 12   # объектов на экране (всего — числом)
MAX_HINTS = 8    # фраз, похожих на условия

# пределы, запреты и обязательства — то, что в задании обычно и есть условие
_COND = re.compile(
    r"(?<![\w-])(?:не\s+(?:более|больше|менее|меньше|дороже|дешевле|выше|ниже|старше|моложе|позже|раньше|"
    r"должн\w*|допуска\w*|использ\w*)|до\s+\d+|от\s+\d+|строго|обязательн\w*|только|без|минимум|максимум|"
    r"не\s+хуже|не\s+реже|не\s+чаще|исключ\w*|запрещ\w*|нельзя|должн\w*|не\s+позднее)(?![\w-])"
    r"|[≤≥]|<=|>=", re.I)
_SPLIT = re.compile(r"(?<=[.!?;])\s+|\n+")


def _key(s: str) -> str:
    return " ".join(s.casefold().split())


def condition_hints(text: str, have: list[str] | None = None) -> list[str]:
    """Фразы задания, похожие на условия (предел, запрет, «только», «обязательно»), кроме уже заданных вами."""
    mine = [_key(x) for x in have or []]
    out: list[str] = []
    for part in _SPLIT.split(text or ""):
        s = re.sub(r"^\s*(?:[-*•]|\d{1,3}[.)])\s+", "", part).strip().rstrip(".;")
        if not 8 <= len(s) <= 220 or s.startswith("|") or not _COND.search(s):
            continue
        k = _key(s)
        if any(k in m or m in k for m in mine) or any(_key(o) == k for o in out):
            continue
        out.append(s)
        if len(out) >= MAX_HINTS:
            break
    return out


def understood(question: str, context: str | None, conditions: list[str] | None, attachments: list,
               *, mode: str, search_area: str = "") -> dict[str, Any]:
    """Сводка для блока «Что поняла программа» над кнопкой запуска."""
    docs = [a for a in attachments if getattr(a, "kind", "") == "document"]
    images = sum(1 for a in attachments if getattr(a, "kind", "") == "image")
    text = "\n".join([question or "", context or "", *[a.text for a in docs]])
    rows = table_rows(text)
    mine = clean_conditions(conditions)
    return {
        "objects": rows[:MAX_SHOWN], "objects_total": len(rows),
        "conditions": mine,
        "hints": condition_hints("\n".join([question or "", context or ""]), mine) if mode != "evaluate" else [],
        "documents": len(docs), "images": images,
        "doc_tokens": sum(int(getattr(a, "tokens", 0) or 0) for a in docs),
        "context": bool((context or "").strip()),
        "search_area": " ".join((search_area or "").split()),
    }
