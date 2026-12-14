"""Журнал прогона (этап З, аудит 13.12): по каждому заседанию — какая программа его вела, с какими настройками
(без ключей и токенов), на каких входных данных (отпечаток), как прошли этапы (модели, длительность, ошибки,
оплаченные попытки) и почему оно останавливалось.

Здесь только сбор и оформление сведений; сами ответы моделей и деньги — в стенограмме и журнале заседания
(council/checkpoint.py). Отпечаток входов решает и совместимость: если задание, исходные данные или файлы с прошлого
запуска изменились, прежние ответы по номеру обращения не подставляются (только точно совпавшие запросы)."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any

from . import __version__

V = 1

# названия полей настроек, в которых могут оказаться секреты (ключи в config.yaml не хранятся — это страховка)
SECRET_NAME = re.compile(r"(^|_)(api_?key|apikey|secret|password|passwd|auth|authorization|bearer|cookie)(_|$)|"
                         r"(^|_)token$", re.I)

# части входных данных: что изменилось — для человека
CHANGE_RU = {"question": "изменилось задание", "context": "изменились исходные данные",
             "criteria": "изменились критерии", "options": "изменились варианты",
             "conditions": "изменились обязательные условия", "area": "изменилось поле «Где искать»",
             "thread": "изменились предыдущие вопросы цепочки"}

STOP_RU = {"done": "заседание завершено", "split": "председатель разбил задание на серию частей"}


def _h(x: Any) -> str:
    raw = json.dumps(x, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ------------------------------------------------------------------------------------------------ версия программы

@lru_cache(maxsize=4)
def _git_commit(start: str) -> str:
    """Код версии из папки .git (без запуска git): сервер ставит программу из репозитория."""
    p = Path(start)
    for d in (p, *p.parents):
        g = d / ".git"
        if not g.is_dir():
            continue
        try:
            head = (g / "HEAD").read_text(encoding="utf-8").strip()
            if not head.startswith("ref:"):
                return head[:40]
            ref = head.split(":", 1)[1].strip()
            f = g / ref
            if f.is_file():
                return f.read_text(encoding="utf-8").strip()[:40]
            packed = g / "packed-refs"
            if packed.is_file():
                for line in packed.read_text(encoding="utf-8").splitlines():
                    if line.endswith(" " + ref):
                        return line.split(" ", 1)[0][:40]
        except OSError:
            return ""
        return ""
    return ""


def program(base: str | Path | None = None) -> dict[str, Any]:
    """Версия программы: номер пакета и код версии — из control/version.json (его пишет служба обновления),
    иначе из .git; ни того ни другого — только номер пакета."""
    root = Path(base) if base else Path(__file__).resolve().parents[1]
    out: dict[str, Any] = {"version": __version__}
    try:
        ver = json.loads((root / "control" / "version.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        ver = {}
    commit = str(ver.get("commit") or "") if isinstance(ver, dict) else ""
    if commit and commit != "unknown":
        out["commit"] = commit[:40]
        for k in ("label", "source", "date"):
            if ver.get(k):
                out[k] = str(ver[k])[:80]
    else:
        commit = _git_commit(str(root))
        if commit:
            out["commit"] = commit
    return out


def program_label(p: dict[str, Any] | None) -> str:
    p = p or {}
    if p.get("label"):
        return str(p["label"])
    return " · ".join(x for x in (str(p.get("version") or ""), str(p.get("commit") or "")[:7]) if x) or "неизвестно"


# ------------------------------------------------------------------------------------------------ настройки

def _scrub(x: Any) -> Any:
    from .diagnostics import redact
    if isinstance(x, dict):
        return {k: ("…скрыто…" if SECRET_NAME.search(str(k)) and x[k] else _scrub(v)) for k, v in x.items()}
    if isinstance(x, list):
        return [_scrub(v) for v in x]
    if isinstance(x, str):
        return redact(x)
    return x


def settings(cfg: Any) -> dict[str, Any]:
    """Снимок настроек заседания без секретов: поля с ключами и токенами скрыты, строки — через redact."""
    try:
        data = cfg.model_dump(mode="json")
    except AttributeError:
        data = dict(cfg or {})
    return _scrub(data)


def _flat(x: Any, pre: str = "") -> dict[str, Any]:
    if isinstance(x, dict):
        out: dict[str, Any] = {}
        for k, v in x.items():
            out.update(_flat(v, f"{pre}.{k}" if pre else str(k)))
        return out
    return {pre: x}


def settings_diff(a: dict[str, Any] | None, b: dict[str, Any] | None, limit: int = 20) -> list[str]:
    """Какие настройки изменились между запусками (точечные имена: selection.max_candidates)."""
    if not a or not b:
        return []
    fa, fb = _flat(a), _flat(b)
    keys = sorted(k for k in set(fa) | set(fb) if fa.get(k) != fb.get(k))
    return keys[:limit] + ([f"… ещё {len(keys) - limit}"] if len(keys) > limit else [])


# ------------------------------------------------------------------------------------------------ входные данные

def _file_print(a: Any) -> dict[str, Any]:
    raw = getattr(a, "raw", b"") or b""
    seen = getattr(a, "text", "") or getattr(a, "image_b64", "") or ""
    return {"name": str(getattr(a, "name", "") or getattr(a, "file", "")), "size": int(getattr(a, "size", 0) or len(raw)),
            "sha": hashlib.sha256(raw).hexdigest()[:16] if raw else "",
            # что модели видят из файла (извлечённый текст или уменьшенная картинка)
            "seen": hashlib.sha256(seen.encode("utf-8")).hexdigest()[:16] if seen else ""}


def inputs(question: str, *, criteria: list[str] | None = None, options: list[str] | None = None,
           context: str | None = None, conditions: list[str] | None = None, search_area: str = "",
           history: list[dict[str, Any]] | None = None, attachments: list[Any] | None = None) -> dict[str, Any]:
    """Отпечаток входных данных: по каждой части — хеш, по каждому файлу — хеш содержимого и того, что из него
    видят модели; «all» — всё вместе."""
    parts = {"question": _h(question or ""), "context": _h(context or ""), "criteria": _h(list(criteria or [])),
             "options": _h(list(options or [])), "conditions": _h(list(conditions or [])),
             "area": _h(search_area or ""), "thread": _h(list(history or []))}
    files = [_file_print(a) for a in attachments or []]
    return {"v": V, "all": _h([parts, files]), "parts": parts, "files": files}


def inputs_from_meta(metas: list[dict[str, Any]] | None) -> dict[str, Any]:
    """Отпечаток старой записи архива (до этапа З): известны только имена и размеры файлов."""
    return {"v": V, "partial": True,
            "files": [{"name": str(m.get("name") or m.get("file") or ""), "size": int(m.get("size") or 0)}
                      for m in metas or [] if isinstance(m, dict)]}


def _by_name(files: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for f in files or []:
        name, k = str(f.get("name") or ""), 1
        key = name
        while key in out:  # два файла с одним именем — различаем по порядку
            k += 1
            key = f"{name} ({k})"
        out[key] = f
    return out


def changes(prev: dict[str, Any] | None, cur: dict[str, Any] | None) -> list[str]:
    """Что во входных данных изменилось с прошлого запуска — по-человечески. Пусто — совместимы (или сравнить
    не с чем: прошлый запуск был до этапа З)."""
    if not prev or not cur:
        return []
    out: list[str] = []
    pp, cp = prev.get("parts") or {}, cur.get("parts") or {}
    out += [t for k, t in CHANGE_RU.items() if k in pp and k in cp and pp[k] != cp[k]]
    pf, cf = _by_name(prev.get("files") or []), _by_name(cur.get("files") or [])
    out += [f"нет файла «{n}»" for n in pf if n not in cf]
    out += [f"новый файл «{n}»" for n in cf if n not in pf]
    for n in (n for n in pf if n in cf):
        a, b = pf[n], cf[n]
        if a.get("sha") and b.get("sha"):
            if a["sha"] != b["sha"]:
                out.append(f"файл «{n}» изменён")
            elif a.get("seen") and b.get("seen") and a["seen"] != b["seen"]:
                out.append(f"файл «{n}» прочитан иначе (обновилось чтение файлов)")
        elif int(a.get("size") or 0) != int(b.get("size") or 0):
            out.append(f"файл «{n}» изменён")
    return out


# ------------------------------------------------------------------------------------------------ этапы

def stages(transcript: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """По этапам: обращения, принятые ответы, ошибки, оплаченные попытки, длительность, фактические модели."""
    rows: dict[str, dict[str, Any]] = {}
    for e in transcript or []:
        if not isinstance(e, dict):
            continue
        st = str(e.get("stage") or "?")
        r = rows.setdefault(st, {"stage": st, "attempts": 0, "answers": 0, "errors": 0, "paid": 0, "cost": 0.0,
                                 "cost_unknown": 0, "duration_s": 0.0, "models": [], "requested": []})
        r["attempts"] += 1
        if e.get("parsed") is not None:
            r["answers"] += 1
        if e.get("error"):
            r["errors"] += 1
        tokens = e.get("tokens") or [0, 0]
        cost = float(e.get("cost") or 0)
        http = max(1, int(e.get("http_attempts") or 1))
        if cost > 0 or any(int(t or 0) for t in tokens) or e.get("cost_unknown"):
            r["paid"] += http  # повторы внутри клиента тоже оплачены
        r["cost"] = round(r["cost"] + cost, 6)
        r["cost_unknown"] += int(e.get("cost_unknown") or 0)
        r["duration_s"] = round(r["duration_s"] + float(e.get("duration_s") or 0), 2)
        for k, key in (("models", "model"), ("requested", "requested")):
            m = str(e.get(key) or "")
            if m and m not in r[k]:
                r[k].append(m)
    return list(rows.values())


def totals(rows: list[dict[str, Any]]) -> dict[str, Any]:
    keys = ("attempts", "answers", "errors", "paid", "cost_unknown")
    out: dict[str, Any] = {k: sum(int(r.get(k) or 0) for r in rows) for k in keys}
    out["cost"] = round(sum(float(r.get("cost") or 0) for r in rows), 6)
    out["duration_s"] = round(sum(float(r.get("duration_s") or 0) for r in rows), 2)
    return out


def stop_of(exc: BaseException) -> tuple[str, str]:
    """Причина остановки — тем же словарём, что у паузы (council/checkpoint.py); разбиение на серию — не сбой."""
    if type(exc).__name__ == "SplitRequested":
        return "split", STOP_RU["split"]
    from .checkpoint import classify
    return classify(exc)


def stop_text(reason: str) -> str:
    from .checkpoint import REASON_TEXT
    return STOP_RU.get(reason) or REASON_TEXT.get(reason, reason)


# ------------------------------------------------------------------------------------------------ сборка и показ

def build(*, cfg: Any, inputs_now: dict[str, Any] | None, journal: Any, transcript: list[dict[str, Any]],
          replayed: int = 0, input_changes: list[str] | None = None, finish: dict[str, Any] | None = None,
          base: str | Path | None = None) -> dict[str, Any]:
    """Журнал прогона для итога заседания (архив, пакет для разбора)."""
    snap = settings(cfg) if cfg is not None else {}
    runs = []
    prev_settings: dict[str, Any] | None = None
    for r in getattr(journal, "runs", []) or []:
        s = r.get("settings")
        runs.append({"at": r.get("at", ""), "from": r.get("from", ""), "program": r.get("program") or {},
                     "settings_hash": r.get("settings_hash", ""), "inputs": (r.get("inputs") or {}).get("all", ""),
                     "input_changes": list(r.get("input_changes") or []),
                     "settings_changed": settings_diff(prev_settings, s) if isinstance(s, dict) else []})
        if isinstance(s, dict):
            prev_settings = s
    rows = stages(transcript)
    return {"v": V, "program": program(base), "settings": snap, "settings_hash": _h(snap), "inputs": inputs_now or {},
            "input_changes": list(input_changes or []), "runs": runs,
            "stops": [{k: s.get(k) for k in ("at", "reason", "text", "message", "stage", "spent")}
                      for s in getattr(journal, "stops", []) or []],
            "finish": finish or {"reason": "done", "text": STOP_RU["done"], "at": _now()},
            "replayed": int(replayed or 0), "stages": rows, "totals": totals(rows)}


def _money(x: Any) -> str:
    from .outcome import money
    return money(x)


def text(run: dict[str, Any] | None) -> str:
    """Журнал прогона по-человечески (для пакета разбора и страницы заседания)."""
    if not run:
        return "Журнал прогона не записан (заседание до этапа З).\n"
    lines = ["Журнал прогона", "==============",
             f"Программа: {program_label(run.get('program'))}",
             f"Настройки (без ключей): отпечаток {run.get('settings_hash') or '—'}",
             f"Входные данные: отпечаток {(run.get('inputs') or {}).get('all') or '—'}"]
    files = (run.get("inputs") or {}).get("files") or []
    for f in files:
        lines.append(f"  файл «{f.get('name')}»: {f.get('size', 0)} байт, содержимое {f.get('sha') or '—'}, "
                     f"видят модели {f.get('seen') or '—'}")
    if run.get("input_changes"):
        lines.append("Входные данные изменились с прошлого запуска: " + "; ".join(run["input_changes"]) +
                     " — прежние ответы подставлялись только при точном совпадении запроса.")
    fin = run.get("finish") or {}
    lines.append(f"Итог: {fin.get('text') or stop_text(str(fin.get('reason') or ''))}"
                 + (f" ({fin['message']})" if fin.get("message") and fin.get("message") != fin.get("text") else ""))
    if run.get("runs"):
        lines += ["", "Запуски:"]
        for i, r in enumerate(run["runs"], 1):
            bits = [f"{i}. {r.get('at') or '—'}", f"программа {program_label(r.get('program'))}"]
            if r.get("from") == "archive":
                bits.append("«Доделать» из архива")
            if r.get("settings_changed"):
                bits.append("изменены настройки: " + ", ".join(r["settings_changed"]))
            if r.get("input_changes"):
                bits.append("изменились входные данные: " + "; ".join(r["input_changes"]))
            lines.append(" · ".join(bits))
    if run.get("stops"):
        lines += ["", "Остановки:"]
        for s in run["stops"]:
            lines.append(f"- {s.get('at') or '—'} · {s.get('text') or stop_text(str(s.get('reason') or ''))}"
                         + (f" · этап «{s['stage']}»" if s.get("stage") else "")
                         + f" · потрачено {_money(s.get('spent'))}"
                         + (f" · {s['message']}" if s.get("message") else ""))
    rows = run.get("stages") or []
    if rows:
        lines += ["", "Этапы (обращения · ответы · ошибки · оплаченные попытки · длительность · стоимость · модели):"]
        for r in rows:
            models = ", ".join(r.get("models") or []) or "—"
            asked = [m for m in r.get("requested") or [] if m not in (r.get("models") or [])]
            lines.append(f"- {r['stage']}: {r['attempts']} · {r['answers']} · {r['errors']} · {r['paid']} · "
                         f"{r['duration_s']:.1f} с · {_money(r['cost'])}"
                         + (f" (+{r['cost_unknown']} с неизвестной ценой)" if r.get("cost_unknown") else "")
                         + f" · {models}" + (f" (спрашивали {', '.join(asked)})" if asked else ""))
        t = run.get("totals") or totals(rows)
        lines.append(f"Всего: обращений {t['attempts']}, ответов {t['answers']}, ошибок {t['errors']}, оплаченных "
                     f"попыток {t['paid']}, {t['duration_s']:.1f} с, {_money(t['cost'])}; из сохранённого без оплаты "
                     f"{run.get('replayed', 0)}")
    return "\n".join(lines) + "\n"
