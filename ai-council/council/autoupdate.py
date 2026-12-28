"""Автообновление моделей: чем заменить модели из настроек, журнал замен, возврат и закрепление.

Список моделей OpenRouter загружается при запуске сайта, при открытии приложения и по расписанию (council/web/models_api.py).
Модель меняется только на новую версию своей линейки (catalog.successor): Sonnet — на Sonnet, Pro — на Pro. Сами не меняются:
закреплённые модели (models_update.keep) и те, чья новая версия дороже предела (models_update.max_price_ratio), —
их человек меняет кнопкой. Модель, которой на OpenRouter больше нет, заменяется всегда: с ней заседание не пройдёт.

Идущие заседания и заседания на паузе работают на своём снимке настроек (checkpoint) — замена их не касается.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from .catalog import aliases, find, successor, typical_price
from .safefile import write_atomic

FOLDER = "notes"  # не в корне архива, иначе файл примут за заседание
STATE = "models_state.json"
CACHE = "models.json"  # последний удачно загруженный список OpenRouter
HISTORY = 60

# где ещё, кроме участников, в настройках стоят модели
ONE = {("transcribe_model",): "расшифровка голоса", ("fact_check", "model"): "проверка фактов",
       ("advisor", "model"): "советник", ("pilot_solo_model",): "ответ одной модели",
       ("research", "semantic_audit_model"): "сверка смысла", ("selection", "search_model"): "поиск кандидатов",
       ("selection", "dossier_model"): "досье", ("selection", "list_reader"): "чтение списков",
       ("selection", "expert_model"): "эксперт"}
MANY = {("selection", "experts"): "эксперты", ("selection", "scouts"): "разведчики"}
NEED = {("transcribe_model",): ("audio",)}  # что модель обязана принимать на вход


def _get(data: dict[str, Any], path: tuple[str, ...]) -> Any:
    x: Any = data
    for k in path:
        x = x.get(k) if isinstance(x, dict) else None
    return x


def used(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Все модели из настроек (settings.editable): где стоит, как называется это место, id, включена ли."""
    out = [{"where": ["members", m["name"]], "title": m["name"], "model": str(m.get("model") or ""),
            "on": bool(m.get("enabled"))} for m in data.get("members") or []]
    out += [{"where": list(p), "title": t, "model": str(_get(data, p) or ""), "on": True} for p, t in ONE.items()]
    out += [{"where": list(p), "title": t, "model": str(v), "on": True} for p, t in MANY.items() for v in _get(data, p) or []]
    return [u for u in out if "/" in u["model"]]


def _prices(m: dict[str, Any] | None) -> list[float] | None:
    if not m:
        return None
    pr = m.get("pricing") or {}
    try:
        return [round(float(pr.get(k) or 0) * 1e6, 3) for k in ("prompt", "completion")]
    except (TypeError, ValueError):
        return None


def title(m: dict[str, Any] | None, model_id: str) -> str:
    """«Anthropic: Claude Sonnet 5.6» → «Claude Sonnet 5.6»."""
    name = str((m or {}).get("name") or "").split(": ", 1)[-1].strip()
    return name or model_id.split("/", 1)[-1]


def plan(data: dict[str, Any], models: list[dict[str, Any]], state: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """Что заменить (change), что ждёт решения человека (held: почему — why) и чему замены нет (missing)."""
    rules = data.get("models_update") or {}
    enabled, limit = rules.get("enabled", True), float(rules.get("max_price_ratio") or 0)
    keep = set(rules.get("keep") or [])
    out: dict[str, list[dict[str, Any]]] = {"change": [], "held": [], "missing": []}
    for u in used(data):
        mid = u["model"]
        if mid.startswith("~"):
            continue
        cur = find(mid, models)
        new = successor(mid, models, (state.get("followed") or {}).get(mid) or (), NEED.get(tuple(u["where"]), ()))
        if new is None:
            if cur is None:
                out["missing"].append({**u, "from": mid})
            continue
        was, now = typical_price(cur), typical_price(new)
        ratio = round(now / was, 2) if was and now else None
        item = {"where": u["where"], "title": u["title"], "on": u["on"], "from": mid, "to": new["id"],
                "from_name": title(cur, mid), "to_name": title(new, new["id"]), "gone": cur is None, "ratio": ratio,
                "price_from": _prices(cur), "price_to": _prices(new)}
        why = ("off" if not enabled else "" if cur is None else "pinned" if mid in keep
               else "price" if limit and ratio and ratio > limit else "")
        out["held" if why else "change"].append({**item, "why": why} if why else item)
    return out


def apply(data: dict[str, Any], items: list[dict[str, Any]], *, back: bool = False) -> dict[str, Any]:
    """Настройки с заменёнными моделями — только затронутые разделы (для settings.save). back — вернуть прежние."""
    data = json.loads(json.dumps(data))
    touched = set()
    for it in items:
        old, new = (it["to"], it["from"]) if back else (it["from"], it["to"])
        path = tuple(it["where"])
        if path[0] == "members":
            for m in data["members"]:
                if m["name"] == path[1] and m["model"] == old:
                    m["model"] = new
                    touched.add("members")
            continue
        node = data
        for k in path[:-1]:
            node = node[k]
        if path in MANY:
            if old in node[path[-1]]:
                node[path[-1]] = list(dict.fromkeys(new if v == old else v for v in node[path[-1]]))
                touched.add(path[0])
        elif node[path[-1]] == old:
            node[path[-1]] = new
            touched.add(path[0])
    return {k: data[k] for k in touched}


# ------------------------------------------------------------ состояние: когда загружен список, журнал замен

def state_path(runs_dir: Path) -> Path:
    return Path(runs_dir) / FOLDER / STATE


def load_state(runs_dir: Path) -> dict[str, Any]:
    try:
        d = json.loads(state_path(runs_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        d = {}
    d = d if isinstance(d, dict) else {}
    return {"rev": 0, "error": "", "history": [], "followed": {}, **d}


def save_state(runs_dir: Path, state: dict[str, Any]) -> None:
    p = state_path(runs_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    state["history"] = state["history"][-HISTORY:]
    write_atomic(p, json.dumps(state, ensure_ascii=False, indent=1))


def record(state: dict[str, Any], items: list[dict[str, Any]], *, auto: bool) -> None:
    state["rev"] += 1
    state["history"].append({"rev": state["rev"], "at": round(time.time()), "auto": auto, "items": items})


def follow(state: dict[str, Any], data: dict[str, Any], models: list[dict[str, Any]]) -> None:
    """Запомнить, какие указатели «latest» сейчас показывают на наши модели: когда указатель перейдёт на новую модель
    с другим именем (Gemini Argon → Gemini Carbon), программа поймёт, что это та же линейка."""
    ours = {u["model"] for u in used(data)}
    known = {k: v for k, v in state["followed"].items() if k in ours}
    for a, to in aliases(models).items():
        if to in ours:
            known[to] = sorted({*known.get(to, []), a})
    state["followed"] = known


def replaced(state: dict[str, Any]) -> dict[str, str]:
    """Прежняя модель → нынешняя, по журналу замен (без возвращённых). Чтобы повтор старого вопроса шёл на новой."""
    step = {}
    for h in state["history"]:
        for it in h["items"]:
            step.pop(it["to"], None)
            if not it.get("reverted"):
                step[it["from"]] = it["to"]
    out = {}
    for a in step:
        b, seen = step[a], {a}
        while b in step and b not in seen:
            seen.add(b)
            b = step[b]
        out[a] = b
    return out


def for_paused(now: dict[str, Any], was: dict[str, Any], state: dict[str, Any],
               models: list[dict[str, Any]] | None) -> dict[str, Any]:
    """«Отбор» с паузы берёт текущие настройки раздела selection (now), но модель, которую с тех пор сменило
    автообновление, — прежнюю (was): иначе ответы, за которые уже заплачено, пришлось бы получать заново."""
    step = replaced(state)

    def old(a: str, b: str) -> str:
        return a if step.get(a) == b and (not models or find(a, models)) else b
    out = dict(now)
    for (group, *key) in [*ONE, *MANY]:
        k = key[0] if key else ""
        if group != "selection" or not was.get(k) or not now.get(k):
            continue
        if isinstance(now[k], list):
            back = {step.get(a, a): old(a, step.get(a, a)) for a in was[k]}
            out[k] = [back.get(b, b) for b in now[k]]
        else:
            out[k] = old(was[k], now[k])
    return out


# ------------------------------------------------------------ сохранение настроек человеком

def catch_up(data: dict[str, Any], state: dict[str, Any], rev: Any) -> None:
    """Форма настроек открыта до замены моделей: в ней прежние id. Не дать сохранению откатить замену."""
    if not isinstance(rev, int) or rev >= state["rev"]:
        return
    for h in state["history"]:
        if h["rev"] > rev:
            for it in h["items"]:
                if it.get("reverted"):
                    continue
                try:
                    data.update(apply(data, [it]))
                except (KeyError, TypeError):  # раздел не прислали — менять нечего
                    pass


def tidy_keep(before: dict[str, Any], after: dict[str, Any], models: list[dict[str, Any]] | None,
              state: dict[str, Any]) -> tuple[list[str], list[dict[str, Any]]]:
    """Список закреплённых после сохранения: модель, которую человек сам сменил на не самую новую, закрепляется
    (иначе программа тут же вернула бы новую); модели, которых в настройках больше нет, из списка убираются."""
    rules = after.get("models_update") or {}
    now = {u["model"] for u in used(after)}
    keep = [k for k in dict.fromkeys(rules.get("keep") or []) if k in now]
    if not models or not rules.get("enabled", True):
        return keep, []
    was = {(tuple(u["where"]), u["model"]) for u in used(before)}
    chosen = [it for it in plan(after, models, state)["change"]
              if not it["gone"] and (tuple(it["where"]), it["from"]) not in was]
    return keep + [it["from"] for it in chosen if it["from"] not in keep], chosen
