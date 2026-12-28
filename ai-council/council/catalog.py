"""Каталог моделей OpenRouter: свежие модели и подсказки, чем обновить участников совета."""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

from .config import CouncilConfig

# не участники совета: эмбеддинги, генерация картинок, озвучка, модерация
SKIP = re.compile(r"embed|image-gen|tts|whisper|moderation|guard|rerank|-audio-preview", re.I)


def created(m: dict[str, Any]) -> int:
    try:
        return int(m.get("created") or 0)
    except (TypeError, ValueError):
        return 0


def date(m: dict[str, Any]) -> str:
    ts = created(m)
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d") if ts else "—"


# варианты, которые не подходят совету: :batch — пакетная обработка с ответом позже, :free — с жёсткими лимитами
UNSUITABLE_SUFFIX = (":batch", ":free")


def is_text_model(m: dict[str, Any]) -> bool:
    arch = m.get("architecture") or {}
    out = arch.get("output_modalities") or ["text"]
    mid = m.get("id", "")
    return "text" in out and not SKIP.search(mid) and not mid.endswith(UNSUITABLE_SUFFIX)


def modalities(m: dict[str, Any]) -> set[str]:
    return set((m.get("architecture") or {}).get("input_modalities") or [])


LIGHT_WORDS = {"flash", "mini", "nano", "lite", "haiku", "small", "air", "tiny"}


def is_light(model_id: str) -> bool:
    """Облегчённая версия по слову в названии: «gemini-4-flash», «gpt-6.1-mini». По целым словам —
    иначе «gemini» содержит «mini» и любая Gemini считалась бы облегчённой."""
    name = model_id.split("/", 1)[-1].split(":", 1)[0].lower()
    return any(w in LIGHT_WORDS or w.rstrip("0123456789") in LIGHT_WORDS for w in re.split(r"[-_.\s]+", name))


def provider(model_id: str) -> str:
    return model_id.split("/", 1)[0]


def family(model_id: str) -> str:
    """Семейство без версий и дат: anthropic/claude-sonnet-4.5 -> anthropic/claude-sonnet,
    google/gemini-2.5-pro -> google/gemini-pro, openai/gpt-5 -> openai/gpt."""
    prov, _, name = model_id.partition("/")
    name = name.split(":", 1)[0]
    parts = [p for p in re.split(r"[-_.]", name) if p and not re.fullmatch(r"v?\d+[a-z]?|\d{4,}|preview|latest|exp", p)]
    parts = [re.sub(r"\d+$", "", p) for p in parts]
    return f"{prov}/{'-'.join(p for p in parts if p)}"


def sort_newest(models: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(models, key=lambda m: (-created(m), m.get("id", "")))


def upgrades(cfg: CouncilConfig, models: list[dict[str, Any]], per_provider: int = 3) -> list[dict[str, Any]]:
    """Для каждого участника: его модель, более новые модели того же семейства и самые свежие у того же разработчика."""
    by_id = {m["id"]: m for m in models if m.get("id")}
    text = [m for m in models if m.get("id") and is_text_model(m)]
    out = []
    for member in cfg.members:
        cur = by_id.get(member.model)
        cur_ts = created(cur) if cur else 0
        fam = family(member.model)
        same_family = [m for m in sort_newest(text)
                       if family(m["id"]) == fam and m["id"] != member.model and created(m) > cur_ts]
        newest = [m for m in sort_newest(text) if provider(m["id"]) == provider(member.model)
                  and m["id"] != member.model and created(m) > cur_ts and m not in same_family][:per_provider]
        out.append({"name": member.name, "enabled": member.enabled, "model": member.model,
                    "found": cur is not None, "current": cur, "same_family": same_family[:per_provider],
                    "newest": newest})
    return out


# ------------------------------------------------------------ автозамена на новую версию той же линейки

# способы подачи той же модели, которых в каталоге отдельной строкой нет: «…:online» — она же, но с поиском
ROUTING = {"online", "nitro", "floor", "exacto"}
UNSTABLE = re.compile(r"(?:^|[-_.])(?:preview|exp|experimental|beta|alpha)(?:$|[-_.])", re.I)
SIZE = re.compile(r"[a-z]?\d+(?:\.\d+)?[bt]|\d+x\d+b")  # 27b, a3b, 2.4t, 8x7b — размер, а не версия


def _split(model_id: str) -> tuple[str, str, str]:
    """«moonshotai/kimi-k3:tee» → разработчик, имя, вариант."""
    prov, _, rest = model_id.lstrip("~").partition("/")
    name, _, variant = rest.partition(":")
    return prov, name.lower(), variant


def line(model_id: str) -> str:
    """Линейка для автозамены: имя без версии и даты. Строже family: размер и вариант — часть линейки, поэтому
    qwen3.6-27b не сменится на qwen4-9b, а обычная модель — на бесплатную или пакетную."""
    prov, name, variant = _split(model_id)
    parts = []
    for p in re.split(r"[-_]", name):
        if not p or UNSTABLE.fullmatch(p) or p == "latest" or re.fullmatch(r"v?\d+(?:\.\d+)*o?", p):
            continue
        parts.append(p if SIZE.fullmatch(p) else re.sub(r"[\d.]+$", "", p) or p)
    return f"{prov}/{'-'.join(parts)}" + (f":{variant}" if variant else "")


def major(model_id: str) -> int | None:
    """Старшая цифра версии: claude-sonnet-5.6 → 5, deepseek-v4-pro → 4; дата вместо версии (…-2512) — None."""
    for p in re.split(r"[-_]", _split(model_id)[1]):
        if not SIZE.fullmatch(p) and (m := re.fullmatch(r"[a-z]*?(\d+)(?:\.\d+)*o?", p)):
            return int(m[1]) if len(m[1]) < 3 else None
    return None


def typical_price(m: dict[str, Any] | None) -> float:
    """Цена для сравнения двух моделей: в заседании на одну часть ответа приходится примерно четыре части входа."""
    pr = (m or {}).get("pricing") or {}
    try:
        return 4 * max(0.0, float(pr.get("prompt") or 0)) + max(0.0, float(pr.get("completion") or 0))
    except (TypeError, ValueError):
        return 0.0


def find(model_id: str, models: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Модель в каталоге: по id, по полному имени с датой или без способа подачи (:online)."""
    head, _, variant = model_id.partition(":")
    ids = {model_id, head} if variant in ROUTING else {model_id}
    return (next((m for m in models if m.get("id") in ids), None)
            or next((m for m in models if m.get("canonical_slug") in ids and ":" not in m.get("id", "")), None))


def aliases(models: list[dict[str, Any]]) -> dict[str, str]:
    """Указатели OpenRouter «~…-latest» → на какую модель каждый показывает сейчас."""
    out = {}
    for m in models:
        slug = ((m.get("alias_target") or {}).get("slug") or "") if str(m.get("id", "")).startswith("~") else ""
        if slug:
            variant = m["id"].partition(":")[2]
            out[m["id"]] = f"{slug}:{variant}" if variant and ":" not in slug else slug
    return out


def successor(model_id: str, models: list[dict[str, Any]], followed: tuple[str, ...] | list[str] = (),
              need: tuple[str, ...] = ()) -> dict[str, Any] | None:
    """Самая новая модель той же линейки или None, если новее нет.

    Линейку определяют указатели OpenRouter «latest» (followed — те, что раньше показывали на эту модель: у Gemini
    новое поколение получает другое имя, и по имени преемника не найти), а где их нет — имя без версии. Пробные
    версии (preview, exp) и модели с объявленным отключением сами не ставятся, если на них не показывает указатель.
    need — что модель обязана принимать на вход («audio» для расшифровки голоса)."""
    if model_id.startswith("~"):
        return None  # указатель OpenRouter переводит на новую модель сам
    head, _, variant = model_id.partition(":")
    routed = variant if variant in ROUTING else ""
    mid = head if routed else model_id
    cur = find(mid, models)
    since = created(cur) if cur else 0
    keep_inputs = set(need) | ({"image"} if cur and "image" in modalities(cur) else set())
    by_id = {m["id"]: m for m in models if m.get("id")}
    mine, gen = line(mid), major(mid)

    def fits(m: dict[str, Any]) -> bool:
        out = (m.get("architecture") or {}).get("output_modalities") or ["text"]
        return (m["id"] != (cur or {}).get("id") and m["id"] != mid and out == ["text"] and not SKIP.search(m["id"])
                and (cur is None or created(m) > since) and keep_inputs <= (modalities(m) or {"text"}))

    pointed = [by_id[to] for a, to in aliases(models).items()
               if to in by_id and (line(a) == mine or a in followed or to == mid)]
    named = [m for m in models if m.get("id") and not m["id"].startswith("~") and line(m["id"]) == mine
             and not m.get("expiration_date") and (not UNSTABLE.search(m["id"]) or UNSTABLE.search(mid))
             and (gen is None or major(m["id"]) is None or major(m["id"]) >= gen)]
    best = max((m for m in pointed + named if fits(m)), key=lambda m: (created(m), m in pointed), default=None)
    if best and routed:
        best = {**best, "id": f"{best['id']}:{routed}"}
    return best
