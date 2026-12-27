"""Режим «Отбор»: рамка → поиск кандидатов → отсев → подробное заполнение → разбор спорного → ранг и вывод.

Таблица «объекты × признаки» вместо сочинений: модели заполняют ячейки (значение, единица, дата, ссылка, дословная
цитата), программа сама скачивает страницы, ищет цитату и пересчитывает единицы. Совпало у двух источников и цитата
найдена — ячейка подтверждена без обсуждения; совет решает только спорное. Ранг, устойчивость ранга и «что выяснить»
считает программа по весам признаков; председатель пишет только короткий вывод.

Остановки «проверьте список» (на сайте): после рамки, после поиска кандидатов, после отсева — заседание встаёт и ждёт
решения человека; при продолжении всё оплаченное берётся из журнала, решение — из запроса (review).
"""
from __future__ import annotations

import asyncio
import gzip
import json
import logging
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import selection as S
from ..client import OutOfCredits, ProviderError
from ..config import MemberConfig
from ..schemas import Verdict
from ..session import FACT_CHECKER, BudgetExceeded, InvalidResponse, MemberStats, SessionResult

if TYPE_CHECKING:
    from ..session import Council

log = logging.getLogger("council.selection")
META = {"selection": True}


def recorded(c: Council, name: str, stage: str, fetch: Any) -> Any:
    """Получение отдельно от обработки (этап З): внешние данные заседания — реестр рынка, находки прежних заседаний,
    выбор моделей по ценам каталога — берутся один раз и записываются в журнал. При продолжении и возврате к этапу
    (например, поправить веса) используются те же: иначе тексты запросов расходятся с сохранёнными и поиск
    оплачивается заново. «Этап заново» (stage) получает их снова. fetch() должен вернуть данные в виде JSON."""
    j = getattr(c, "journal", None)
    if j is None or not hasattr(j, "memo_get"):
        return fetch()
    got = j.memo_get(name)
    if got is not None:
        return got
    val = fetch()
    j.memo_put(name, val, stage)
    return val


def registry_sites(c: Council, market: str, entities: list[dict[str, Any]], name: str, stage: str) -> int:
    """Сайты карточек без своего сайта — из реестра рынка, один раз на заседание (см. recorded): при повторе тех же
    карточек — те же сайты, даже если реестр с тех пор пополнился (в том числе этим же заседанием)."""
    from .. import registry as R
    j = getattr(c, "journal", None)
    memo = dict((j.memo_get(name) if j is not None and hasattr(j, "memo_get") else None) or {})
    fresh = [e for e in entities if S.norm_name(e["name"]) not in memo]
    if fresh:
        probe = [{"name": e["name"], "names": list(e.get("names") or []), "website": e.get("website") or ""}
                 for e in fresh]
        R.fill_sites(c.cfg.runs_dir, market, probe)
        for e, x in zip(fresh, probe):
            memo[S.norm_name(e["name"])] = x["website"] if x["website"] != (e.get("website") or "") else ""
        if j is not None and hasattr(j, "memo_put"):
            j.memo_put(name, memo, stage)
    n = 0
    for e in entities:
        site = memo.get(S.norm_name(e["name"])) or ""
        if site and not own_site(e):
            e["website"] = site
            n += 1
    return n


def _soft(e: BaseException) -> bool:
    """Сбой одного запроса (не деньги и не бюджет) — этап идёт дальше без него."""
    return isinstance(e, (ProviderError, InvalidResponse)) and not isinstance(e, OutOfCredits)


NATIVE_SEARCH = ("openai/", "google/", "anthropic/", "x-ai/")  # у этих разработчиков свой поисковик в OpenRouter


def has_native_search(model: str) -> bool:
    return model.startswith(NATIVE_SEARCH) or model.startswith("perplexity/")


def discover_plan(angles: list[str], hunters: list[MemberConfig], k: int, shift: int = 0
                  ) -> list[tuple[str, MemberConfig]]:
    """Кто ищет по какому направлению: модель поиска (первая в hunters) — по всем; участники — по k на направление,
    по очереди, чтобы каждому досталось поровну и у каждого направления были разные поисковики. k=0 — все по всем."""
    if not k or len(hunters) <= k + 1:
        return [(a, m) for a in angles for m in hunters]
    head, rest = hunters[0], hunters[1:]
    plan = []
    for i, a in enumerate(angles):
        plan.append((a, head))
        plan += [(a, rest[(shift * k + i * k + j) % len(rest)]) for j in range(k)]
    return plan


def model_title(model: str) -> str:
    """«perplexity/sonar-pro» → «Sonar Pro»."""
    tail = (model or "").split("/")[-1].split(":")[0]
    return " ".join(w if any(ch.isdigit() for ch in w) and len(w) > 3 else w.capitalize()
                    for w in tail.replace("_", "-").split("-") if w) or model


def search_label(c: Council) -> str:
    return f"поиск · {model_title(c.cfg.selection.search_model or c.cfg.fact_check.model)}"


# знаков списка в одном запросе чтения: 30 000 знаков выставочного списка — до 150 компаний, и ответ упирался в
# предел (16.11 у 6 из 13 частей хвосты терялись). Части меньше, предел ответа больше — список выписывается целиком
LIST_CHUNK = 12_000
LIST_MAX_OUT = 32_000  # предел ответа при чтении списка (Haiku, Flash, mini отдают 64 тыс.)


def list_reader(c: Council, hunters: list[MemberConfig]) -> MemberConfig:
    """Кто читает готовые списки: из настроек; иначе самый дешёвый разведчик (не Perplexity — ему нужен поиск, а
    здесь текст уже скачан); иначе самый дешёвый участник."""
    sc = c.cfg.selection
    if sc.list_reader:
        return MemberConfig(name="чтение списков", model=sc.list_reader, max_tokens=LIST_MAX_OUT, temperature=0.1,
                            reasoning_effort="low")
    price = getattr(c, "pricing", None) or {}

    def cost(m: MemberConfig) -> float:
        p = price.get(m.model)
        return (p.prompt * 4 + p.completion) if p else 1e9

    pool = [m for m in hunters if m.name.startswith("поиск ") and not m.model.startswith("perplexity/")]
    pool = sorted(pool, key=cost) or pick_fillers(c)
    m = pool[0]
    return m.model_copy(update={"max_tokens": max(m.max_tokens or 0, LIST_MAX_OUT), "reasoning_effort": "low"})


async def harvest_lists(c: Council, frame: S.SelectionFrame, hunters: list[MemberConfig]
                        ) -> tuple[list[tuple[str, S.Candidate]], int]:
    """Готовые списки компаний: модель поиска находит ссылки, программа скачивает, дешёвая модель выписывает всех
    подходящих. Возвращает (находки «список · читатель», сколько списков прочитано)."""
    sc = c.cfg.selection
    if not sc.lists:
        return [], 0
    try:
        ls = await c._ask(searcher(c), "lists", S.list_sources_prompt(frame, sc.lists), S.ListSources,
                          meta=META, web_search=True)
    except (ProviderError, InvalidResponse) as e:
        if not _soft(e):
            raise
        return [], 0
    items = [x for x in ls.lists if x.url.startswith(("http://", "https://"))][:sc.lists]
    if not items:
        return [], 0
    pages = await fetch_pages(c, [x.url for x in items])
    reader = list_reader(c, hunters)
    jobs, meta_of = [], []
    for x in items:
        text = (pages.get(x.url) or {}).get("text") or ""
        if len(text) < 300:
            continue
        text = text[:sc.list_chars]
        parts = [text[i:i + LIST_CHUNK] for i in range(0, len(text), LIST_CHUNK)]
        # реестры, годовые отчёты, рейтинги — точные источники: их находки помечены «реестр:» и идут в списке выше
        precise = (x.kind or "").lower() in ("registry", "annual_report", "ranking", "licence", "license", "filing")
        label = f"{'реестр' if precise else 'список'}: {(x.title or S.site_of(x.url) or x.url)[:80]}"
        for k, part in enumerate(parts, 1):
            jobs.append((label, S.list_read_prompt(frame, x.title, x.url, part, k, len(parts))))
            meta_of.append((label, x.url))
    if not jobs:
        c._emit("lists_read", lists=len(items), opened=0, found=0)
        return [], 0
    prog = {"done": 0, "total": len(jobs), "found": 0, "round": 0}
    c._emit("progress", stage="discover", unit="частей списков", **prog)

    async def read(label: str, prompt: str) -> Any:
        try:
            return await c._ask(reader, "list_read", prompt, S.Candidates, meta={**META, "angle": label},
                                max_tokens=LIST_MAX_OUT)
        finally:
            prog["done"] += 1
            c._emit("progress", stage="discover", unit="частей списков", **prog)

    got = await asyncio.gather(*(read(lb, p) for lb, p in jobs), return_exceptions=True)
    out: list[tuple[str, S.Candidate]] = []
    per: dict[str, int] = {}
    for (label, url), r in zip(meta_of, got):
        if isinstance(r, (BudgetExceeded, OutOfCredits)):
            raise r
        if isinstance(r, BaseException):
            if not _soft(r):
                raise r
            continue
        for cand in r.items:
            if not cand.url:
                cand.url = url
            out.append((f"{label}{S.BY}{reader.name}", cand))
            per[label] = per.get(label, 0) + 1
    for label, n in per.items():
        c._emit("candidates_found", angle=label, by=reader.name, count=n)
    c._emit("lists_read", lists=len(items), opened=len({u for _, u in meta_of}), found=len(S.merge_candidates(out)))
    log.info("%sготовые списки: найдено %d, открыто %d, кандидатов %d", c._tag, len(items),
             len({u for _, u in meta_of}), len(S.merge_candidates(out)))
    return out, len(per)


def prior_finds(c: Council) -> list[tuple[str, S.Candidate]]:
    """Находки поиска кандидатов и чтения списков из прежних запусков этого заседания: забытые при «поиск заново»
    и полученные до обновления программы. Метка — «прежний поиск»; для полноты не считаются."""
    j = getattr(c, "journal", None)
    if j is None:
        return []
    # только записи на тех же входных данных: изменилось задание — находки прежних запусков не подмешиваются (этап З)
    mine = j.reusable() if hasattr(j, "reusable") else j.transcript
    entries = list(getattr(j, "prior_finds", []) or []) + [e for e in mine if e.get("stage") in ("discover", "list_read")]
    out: list[tuple[str, S.Candidate]] = []
    for e in entries:
        for it in (e.get("parsed") or {}).get("items") or []:
            try:
                cand = S.Candidate.model_validate(it)
            except ValueError:
                continue
            if cand.name.strip():
                out.append((f"прежний поиск{S.BY}{e.get('member') or ''}", cand))
    return out


def _task_keys(question: str) -> set[str]:
    """Чем задание узнаётся в других заседаниях: весь текст без пробелов и первая содержательная строка (заголовок
    «# ТЗ 1 из 3. …», если он не короче 20 знаков)."""
    body = re.sub(r"\s+", " ", question or "").strip()
    keys = {"q:" + body[:6000]} if body else set()
    first = next((ln.strip(" #\t") for ln in (question or "").splitlines() if ln.strip(" #\t")), "")
    if len(first) >= 20:
        keys.add("t:" + first[:300])
    return keys


def prior_sessions(c: Council, question: str, limit: int = 30) -> list[tuple[str, S.Candidate]]:
    """Кандидаты прежних заседаний «Отбора» с тем же заданием: сырые находки из их журнала (если заседание ещё на
    паузе), иначе — список последней остановки (название и сайт; без склеенных псевдонимов — склейка там могла быть
    ошибочной). Метка — «прежнее заседание»; для полноты не считается. Бесплатно: моделей не спрашиваем."""
    rd = Path(c.cfg.runs_dir)
    want = _task_keys(question)
    me = getattr(c, "session_id", "") or ""
    if not want or not rd.is_dir():
        return []
    stems: list[str] = []
    for f in sorted(rd.glob("*.events.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True):
        stem = f.name[:-len(".events.jsonl")]
        if stem == me or len(stems) >= limit:
            continue
        try:
            with open(f, encoding="utf-8") as fh:
                first = json.loads(fh.readline() or "{}")
        except (OSError, ValueError):
            continue
        if first.get("mode") == "selection" and _task_keys(str(first.get("question") or "")) & want:
            stems.append(stem)
    out: list[tuple[str, S.Candidate]] = []
    for stem in stems:
        label = f"прежнее заседание{S.BY}{stem[:15]}"
        jr = rd / "paused" / stem / "journal.jsonl"
        got = 0
        if jr.is_file():
            try:
                for line in open(jr, encoding="utf-8", errors="replace"):
                    if '"discover"' not in line and '"list_read"' not in line:
                        continue
                    try:
                        e = json.loads(line)
                    except ValueError:
                        continue
                    e = e.get("entry", e)
                    if e.get("stage") not in ("discover", "list_read"):
                        continue
                    for it in (e.get("parsed") or {}).get("items") or []:
                        try:
                            cand = S.Candidate.model_validate(it)
                        except ValueError:
                            continue
                        if cand.name.strip():
                            out.append((label, cand))
                            got += 1
            except OSError:
                pass
        if got:
            continue
        last = None
        for f in sorted(rd.glob(f"{stem}.events*.jsonl"), key=lambda p: p.name):
            try:
                for line in open(f, encoding="utf-8", errors="replace"):
                    if '"type": "review"' in line or '"type":"review"' in line:
                        try:
                            ev = json.loads(line)
                        except ValueError:
                            continue
                        if ev.get("items"):
                            last = ev
            except OSError:
                continue
        for x in (last or {}).get("items") or []:
            if x.get("seed"):
                continue
            parts = [p.strip() for p in str(x.get("name") or "").split(" / ") if p.strip()]
            if not parts:
                continue
            lat = next((p for p in parts if not S.CJK.search(p)), "")
            loc = next((p for p in parts if S.CJK.search(p)), "")
            try:
                out.append((label, S.Candidate(name=lat or loc, local_name=loc if lat else "", website=x.get("website") or "",
                                               url=x.get("url") or "", location=x.get("location") or "")))
            except ValueError:
                continue
    if stems:
        log.info("%sпоиск кандидатов: прежних заседаний с тем же заданием %d, находок из них %d", c._tag, len(stems), len(out))
    return out


def discover_hunters(c: Council) -> list[MemberConfig]:
    """Кто ищет кандидатов. scouts — модель поиска, вторая модель Perplexity и младшие модели Google, OpenAI,
    Anthropic, xAI со своими поисковиками (каждый — по всем направлениям); all — модель поиска и участники совета;
    search — только модель поиска."""
    sc = c.cfg.selection
    base = [searcher(c)]
    if sc.discover_by == "search":
        return base
    if sc.discover_by == "scouts":
        from ..scouts import PROVIDERS, model_title, perplexity_pair, pick_scouts, scout_name
        catalog = getattr(c, "catalog", None)

        def choose() -> list[str]:
            auto = pick_scouts(catalog, tuple(p for p in PROVIDERS if p not in sc.scouts_skip))
            got = list(dict.fromkeys(perplexity_pair(base[0].model, catalog) + (list(sc.scouts) or list(auto.values()))))
            return [i for i in got if i != base[0].model]
        # цены каталога меняются: при продолжении — те же разведчики, иначе их оплаченные ответы не подставятся
        ids = recorded(c, f"scouts:{base[0].model}:{','.join(sc.scouts)}:{','.join(sc.scouts_skip)}", "discover",
                       choose) if catalog else choose()
        eff = None if sc.search_reasoning == "default" else sc.search_reasoning
        scouts, labels = [], {}
        for mid in ids:
            name = scout_name(mid)
            k = 2
            while any(s.name == name for s in scouts):
                name = f"{scout_name(mid)} {k}"
                k += 1
            scouts.append(MemberConfig(name=name, model=mid, max_tokens=max(c.cfg.fact_check.max_tokens, 8000),
                                       temperature=0.2, reasoning_effort=None if mid.startswith("perplexity/") else eff))
            c.stats.setdefault(name, MemberStats())
            labels[name] = f"{name} · {model_title(mid)}"
        if len(scouts) >= 2:
            c._emit("labels", labels=labels)
            log.info("%sпоиск кандидатов: разведчики %s", c._tag, {s.name: s.model for s in scouts})
            # модель поиска ищет кандидатов, только если включено или среди разведчиков нет Perplexity
            ppx = any(s.model.startswith("perplexity/") for s in scouts)
            return (base if sc.discover_search_model or not ppx else []) + scouts
        log.warning("%sразведчиков не подобрать (нет каталога моделей) — ищут участники совета", c._tag)
    return base + [quick(c, m) for m in c.cfg.active_members]


def quick(c: Council, m: MemberConfig) -> MemberConfig:
    """Участник для поиска кандидатов: короткие рассуждения (выписать названия из найденного — не рассуждение)."""
    eff = c.cfg.selection.search_reasoning
    return m if eff == "default" else m.model_copy(update={"reasoning_effort": eff})


def searcher(c: Council) -> MemberConfig:
    sc = c.cfg.selection
    fc = c.cfg.fact_check
    c.stats.setdefault(FACT_CHECKER, MemberStats())
    return MemberConfig(name=FACT_CHECKER, model=sc.search_model or fc.model,
                        max_tokens=max(fc.max_tokens, 8000), temperature=0.1, reasoning_effort="none")


def pick_fillers(c: Council) -> list[MemberConfig]:
    """Две модели, независимо читающие страницы: из настроек или две самые дешёвые (кроме председателя)."""
    sc = c.cfg.selection
    members = c.cfg.active_members
    named = [m for n in sc.fillers for m in members if m.name == n]
    if len(named) >= 2:
        return named[:2]
    pool = [m for m in members if m.name != c.cfg.chair and m not in named] or [m for m in members if m not in named]

    def price(m: MemberConfig) -> float:
        p = c.pricing.get(m.model)
        return (p.prompt * 4 + p.completion) if p else 1e9

    def choose() -> list[str]:
        pool.sort(key=lambda m: (price(m), members.index(m)))
        got = (named + pool)[:2]
        if len(got) < 2 and members:
            got = (got + [m for m in members if m not in got])[:2]
        return [m.name for m in got]
    # самые дешёвые — по ценам каталога: при продолжении те же, что в первый раз (иначе заполнение оплатится заново)
    names = recorded(c, "fillers:" + ",".join(m.name for m in members), "", choose) if c.pricing else choose()
    out = [m for n in names for m in members if m.name == n]
    return out if len(out) == len(names) else [m for n in choose() for m in members if m.name == n]


def pick_judges(c: Council, fillers: list[MemberConfig]) -> list[MemberConfig]:
    """Кто решает спорное: председатель и другие участники, по возможности не те, кто заполнял."""
    sc = c.cfg.selection
    members = c.cfg.active_members
    chair = c.cfg.member(c.cfg.chair)
    others = [m for m in members if m.name != chair.name and m not in fillers]
    rest = [m for m in members if m.name != chair.name and m in fillers]
    return ([chair] + others + rest)[:max(1, sc.judges)]


# «Вернуться к этапу» на паузе: что забыть (спросить заново), где только точное совпадение, какие остановки открыть
_FRAME, _FIND, _SCREEN, _FILL = ["frame"], ["lists", "list_read", "discover", "angles"], ["screen", "screen_confirm", "expert"], \
    ["sources", "fill", "dispute", "review_part", "conclusion"]
REWIND: dict[str, dict[str, Any]] = {
    "frame": {"title": "Рамка — председатель заново", "forget": _FRAME, "strict": _FIND + _SCREEN + _FILL,
              "gates": ["frame", "candidates", "shortlist"]},
    "frame_gate": {"title": "Остановка «рамка» — поправить признаки и веса", "forget": [],
                   "strict": _FIND + _SCREEN + _FILL, "gates": ["frame", "candidates", "shortlist"]},
    "discover": {"title": "Поиск кандидатов — заново", "forget": _FIND, "strict": _SCREEN + _FILL,
                 "gates": ["candidates", "shortlist"]},
    "candidates_gate": {"title": "Остановка «найденные кандидаты»", "forget": [], "strict": _SCREEN + _FILL,
                        "gates": ["candidates", "shortlist"]},
    "screen": {"title": "Отсев — заново", "forget": _SCREEN, "strict": _FILL, "gates": ["shortlist"]},
    "shortlist_gate": {"title": "Остановка «короткий список»", "forget": [], "strict": _FILL, "gates": ["shortlist"]},
    "fill": {"title": "Заполнение таблицы — заново", "forget": _FILL, "strict": [], "gates": []},
}


STATUS_RU = {"fit": "подходит", "likely": "вероятно подходит", "unfit": "не подходит", "unknown": "неизвестно"}


def assign_statuses(entities: list[dict[str, Any]], screen_attrs: list[S.Attribute], screened: bool) -> None:
    """Статус каждого кандидата по доказательствам (e["status"]): fit — «да» проверки по страницам или эксперта;
    likely — из обязательных условий не подтверждено одно, или её нашли 3+ независимых поиска; unfit — «нет» с
    цитатой и без «да» эксперта; unknown — остальное. Торговое название без «да» — unknown."""
    hard = [a.id for a in screen_attrs if S.is_knockout(a)]
    for e in entities:
        r = (e.get("screen") or {})
        if not screened or not r:
            e["status"] = "unknown"
            continue
        if S.suits(e):
            e["status"] = "fit"
        elif r.get("result") == "fail":
            e["status"] = "unfit"
        elif r.get("trader"):
            e["status"] = "unknown"
        else:
            got = sum(1 for ch in r.get("checks") or [] if ch.get("attr") in hard and ch.get("verdict") == "pass")
            # «все, кроме одного» — только при двух и более условиях: при одном это «ничего не подтверждено»
            near = len(hard) >= 2 and got >= len(hard) - 1
            # «заметная» (нашли 3+ поиска) — «вероятно», только если хоть одно условие подтверждено
            e["status"] = "likely" if near or (got >= 1 and len(e.get("angles") or []) >= 3) else "unknown"


def gate_on(c: Council, name: str) -> bool:
    """Будет ли остановка name (человек увидит список и сможет урезать или добавить)."""
    return bool(c.review_enabled and (name in c.cfg.selection.review or name in getattr(c, "force_gates", set())))


OEM_PAGE = re.compile(
    r"oem|odm|cdmo|contract|private[-_]?label|fason|manufactur|factory|production|代工|代加工|贴牌|生产|工厂|about", re.I)


def bmeta(b: list[dict[str, Any]]) -> dict[str, Any]:
    """Метка обращения о пачке кандидатов: номера (для экрана) и названия — по ним при продолжении сохранённый ответ
    подставляется только той же пачке (номера после пересклейки сдвигаются, названия — нет)."""
    return {**META, "objects": [e["id"] for e in b], "batch": [S.norm_name(e.get("name") or "") or e["id"] for e in b]}


def stable(es: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Устойчивый порядок для пачек: по названию — при продолжении пачки собираются так же, и оплаченные ответы
    подставляются бесплатно."""
    return sorted(es, key=lambda e: (S.norm_name(e.get("name") or ""), e.get("name") or "", e["id"]))


def _uniq(xs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return list({e["id"]: e for e in xs}.values())


STATUS_RANK = {"fit": 0, "likely": 1, "unknown": 2, "unfit": 3}


def evidence(e: dict[str, Any]) -> float:
    """Сила доказательств «подходит» — для порядка внутри статуса: подтверждение страницей, «да» экспертов (каждый —
    независимый голос), сколько независимых поисков нашли компанию (заметность; до 5), вес подтверждённых условий.
    Раньше подтверждённые только экспертом шли всегда после подтверждённых страницей — и при «урезать до 80» крупные
    заводы (BioGrowing, Sirio) уступали малоизвестным с одной карточкой."""
    page = (e.get("screen") or {}).get("result") == "pass"
    yes = len((e.get("expert") or {}).get("yes") or [])
    return 2.0 * page + 1.5 * yes + 0.4 * min(len(e.get("angles") or []), 5) + 0.1 * screen_passes(e)


def _order(e: dict[str, Any]) -> tuple:
    """Порядок списка: ваш список; затем по статусу (подходит → вероятно → неизвестно → не подходит); внутри — по
    силе доказательств."""
    st = e.get("status") or ("fit" if S.suits(e) else "unknown")
    return (not e.get("seed"), STATUS_RANK.get(st, 2), -evidence(e), -len(e.get("angles") or []))


def expert_members(c: Council) -> list[MemberConfig]:
    """Эксперты: модели из настройки experts (участник совета с той же моделью — он сам, иначе отдельный «эксперт
    <модель>»); пусто — участник из expert_model или председатель."""
    sc = c.cfg.selection
    out: list[MemberConfig] = []
    for mid in sc.experts:
        m = next((x for x in c.cfg.active_members if x.model == mid), None)
        if m is None:
            m = MemberConfig(name=f"эксперт {mid.split('/')[-1]}", model=mid, max_tokens=12000, temperature=0.2)
            c.stats.setdefault(m.name, MemberStats())
        out.append(m)
    if out:
        return out
    m = next((x for x in c.cfg.active_members if x.name == sc.expert_model), None) if sc.expert_model else None
    return [m or c.cfg.member(c.cfg.chair)]


def expert_stats(entities: list[dict[str, Any]], whos: list[MemberConfig]) -> list[dict[str, Any]]:
    """Сколько «да» у каждого эксперта и сколько из них подтвердила проверка по страницам."""
    out = []
    for m in whos:
        v = {k: [e for e in entities if m.name in ((e.get("expert") or {}).get(k) or [])] for k in ("yes", "no", "unknown")}
        out.append({"name": m.name, "model": m.model, "yes": len(v["yes"]), "no": len(v["no"]),
                    "unknown": len(v["unknown"]),
                    "confirmed": sum(1 for e in v["yes"] if (e.get("screen") or {}).get("result") == "pass")})
    return out


async def expert_opinion(c: Council, frame: S.SelectionFrame, attrs: list[S.Attribute],
                         entities: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Эксперты (модели по выбору, без поиска, по памяти) — о каждом кандидате: «да / нет / не знаю» и что знают.
    Пишет e["expert"]: verdict («да» хоть одного — yes; иначе «нет» хоть одного — no; иначе unknown), кто что сказал,
    что знают. Сбой эксперта — без его мнения (заседание идёт дальше). Возвращает счёт по экспертам."""
    if not entities:
        return []
    whos = expert_members(c)
    c._emit("stage", stage="screen", title=f"Мнение экспертов ({', '.join(m.name for m in whos)}): {len(entities)} "
                                          "кандидатов, по памяти, без поиска")
    order = stable(entities)
    batches = [order[i:i + S.EXPERT_BATCH] for i in range(0, len(order), S.EXPERT_BATCH)]
    votes: dict[str, dict[str, dict[str, str]]] = {e["id"]: {} for e in entities}

    async def one(who: MemberConfig, b: list[dict[str, Any]]) -> int:
        try:
            r = await c._ask(who, "expert", S.expert_prompt(frame, attrs, b), S.Expert,
                             meta=bmeta(b), max_tokens=12000)
        except (BudgetExceeded, OutOfCredits):
            raise
        except (ProviderError, InvalidResponse) as err:
            if not _soft(err):
                raise
            log.warning("%sмнение эксперта не получено: %s", c._tag, err)
            c._emit("member_failed", stage="screen", member=who.name, error=f"эксперт: {err}")
            return 0
        n = 0
        for it in r.items:
            if 1 <= it.n <= len(b):
                votes[b[it.n - 1]["id"]][who.name] = {"verdict": it.verdict, "knows": it.knows[:300]}
                n += 1
        for e in b:
            votes[e["id"]].setdefault(who.name, {"verdict": "unknown", "knows": ""})
        return n

    jobs = [one(m, b) for m in whos for b in batches]
    for r in await asyncio.gather(*jobs, return_exceptions=True):
        if isinstance(r, BaseException):
            raise r
    for e in entities:
        v = votes[e["id"]]
        by = {k: [n for n, x in v.items() if x["verdict"] == k] for k in ("yes", "no", "unknown")}
        verdict = "yes" if by["yes"] else "no" if by["no"] else "unknown" if v else ""
        if not verdict:
            continue
        knows = "; ".join(f"{n}: {v[n]['knows']}" for n in by["yes"] + by["no"] if v[n]["knows"])
        e["expert"] = {"verdict": verdict, **by, "knows": knows[:600]}
    cnt = {k: sum(1 for e in entities if (e.get("expert") or {}).get("verdict") == k) for k in ("yes", "no", "unknown")}
    only = sum(1 for e in entities if (e.get("expert") or {}).get("verdict") == "yes"
               and (e.get("screen") or {}).get("result") != "pass")
    log.info("%sэксперты: да %d, нет %d, не знают %d; «да» только у экспертов — %d", c._tag, cnt["yes"], cnt["no"],
             cnt["unknown"], only)
    c._emit("warning", stage="screen", member="",
            text=f"эксперты ({len(whos)}): «да» хоть одного — {cnt['yes']}, «нет» — {cnt['no']}, не знают — "
                 f"{cnt['unknown']}; {only} подтвердили только эксперты — идут в таблицу с пометкой")
    return expert_stats(entities, whos)


def pending_list(entities: list[dict[str, Any]], keep_ids: set[str], excluded_ids: set[str],
                 screen_attrs: list[S.Attribute]) -> list[dict[str, Any]]:
    """Кандидаты, не вошедшие в таблицу и не исключённые: что о каждом уже подтверждено и какой вопрос открыт.
    Без этого сотни найденных компаний («не выяснено») пропадали из отчёта — нельзя было узнать судьбу завода."""
    names = {a.id: a.name for a in screen_attrs}
    hard = [a.id for a in screen_attrs if S.is_knockout(a)] or [a.id for a in screen_attrs]
    out = []
    for e in entities:
        if e["id"] in keep_ids or e["id"] in excluded_ids:
            continue
        sc = e.get("screen") or {}
        checks = sc.get("checks") or []
        ok = [ch.get("attr") for ch in checks if ch.get("verdict") == "pass"]
        if sc.get("result") == "pass":
            reason = "подтверждено отсевом; в таблицу не вошло — предел подробной проверки"
            open_ = []
        elif S.suits(e):
            reason = (f"подходит по мнению экспертов ({S.expert_votes(e)}); в таблицу не вошло — предел подробной "
                      f"проверки. Проверка по страницам: {sc.get('reason') or 'не выяснено'}")
            open_ = [names[a] for a in hard if a in names and a not in ok]
        elif sc:
            reason = sc.get("reason") or "не выяснено"
            open_ = [names[a] for a in hard if a in names and a not in ok]
        else:
            reason = "не вошло в предел подробной проверки (отсев выключен)"
            open_ = []
        ex = e.get("expert") or {}
        if ex.get("verdict") == "no":
            reason += f"; эксперты — {S.expert_votes(e)}" + (f" ({ex['knows'][:200]})" if ex.get("knows") else "")
        out.append({"id": e["id"], "name": e["name"], "names": (e.get("names") or [])[:4],
                    "status": e.get("status") or "", "status_ru": STATUS_RU.get(e.get("status") or "", ""),
                    "history": e.get("history") or "",
                    "website": e.get("website") or "", "location": e.get("location") or "",
                    "found_by": [str(a) for a in (e.get("angles") or [])][:4], "angles": len(e.get("angles") or []),
                    "confirmed": [names[a] for a in ok if a in names], "open": open_, "reason": reason,
                    "passed": S.suits(e), "page_pass": sc.get("result") == "pass"})
    out.sort(key=lambda x: (not x["passed"], -len(x["confirmed"]), -x["angles"]))
    return out


def trader_name_of(e: dict[str, Any]) -> str:
    return S.trader_name(e)


def remap_decision(dec: dict[str, Any] | None, entities: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Решение на остановке ссылается на номера кандидатов (O12). После обновления программы или возврата к этапу
    склейка может дать другие номера — тогда по сохранённым названиям находим тех же кандидатов, чтобы не выбросить
    и не оставить чужих."""
    names = (dec or {}).get("_names") or {}
    if not dec or not names:
        return dec
    # тот же список, что был на остановке (те же номера и названия), — решение как есть, по номерам: раньше даже
    # на неизменном списке «Henan Runling … / Runling Technology Group» не находилась по имени и выпадала, а выбор
    # 778 из 778 давал 764 разных номера
    if dec.get("_snap") and dec["_snap"] == snapshot_key(entities):
        return dec
    by_id = {e["id"]: e for e in entities}
    by_name: dict[str, set[str]] = {}
    for e in entities:
        for x in [e["name"], *(e.get("names") or [])]:
            for part in [x, *x.split(" / ")]:
                n = S.norm_name(part)
                if S._name_key_ok(n):
                    by_name.setdefault(n, set()).add(e["id"])

    def own(e: dict[str, Any], n: str) -> bool:
        mine = {S.norm_name(p) for x in [e["name"], *(e.get("names") or [])] for p in [x, *x.split(" / ")]}
        return any(S.norm_name(p) in mine for p in [n, *n.split(" / ")])

    def fix(i: str) -> str | None:
        n = names.get(i)
        if not n:
            return i
        if i in by_id and own(by_id[i], n):  # номер тот же и название его — тот же кандидат
            return i
        # имя на экране — «латинское / китайское»: ищем по целому и по каждой части; неоднозначно — не угадываем
        hits = {h for p in [n, *n.split(" / ")] for h in by_name.get(S.norm_name(p), set())}
        return next(iter(hits)) if len(hits) == 1 else None
    out = dict(dec)
    for k in ("drop", "keep"):
        if dec.get(k) is not None:
            out[k] = list(dict.fromkeys(j for j in (fix(i) for i in dec[k]) if j))
    if dec.get("merge"):
        out["merge"] = [[j for j in (fix(i) for i in ids) if j] for ids in dec["merge"]]
    return out


def snapshot_key(items: list[dict[str, Any]]) -> str:
    """Отпечаток списка на остановке: номера и названия по порядку."""
    import hashlib
    return hashlib.sha1("\n".join(f"{x.get('id')}\t{x.get('name')}" for x in items).encode("utf-8")).hexdigest()[:16]


def gate(c: Council, name: str, payload: dict[str, Any]) -> dict[str, Any] | None:
    """Остановка «проверьте»: решение уже есть (продолжение после правки) — вернуть его; остановки выключены — None;
    иначе заседание встаёт (сайт показывает список)."""
    if not c.review_enabled or (name not in c.cfg.selection.review and name not in getattr(c, "force_gates", set())):
        return None
    dec = (c.review_decisions or {}).get(name)
    if dec is not None:
        c._emit("review_applied", gate=name)
        return dec
    c._emit("review", gate=name, **payload)
    raise S.ReviewNeeded(name, payload)


# ------------------------------------------------------------------------------------------------ страницы

def _snap_path(c: Council, url: str) -> Path | None:
    d = getattr(c, "snapshot_dir", None)
    return Path(d) / f"{S.sha(url)}.json.gz" if d and c.cfg.selection.snapshots else None


async def fetch_pages(c: Council, urls: list[str], browser: bool = True, retry_empty: bool = False
                      ) -> dict[str, dict[str, Any]]:
    """Текст страниц (HTML и PDF): из памяти, из копии на диске (продолжение — те же тексты, ответы моделей из
    журнала совпадут) или скачать заново; скачанное сохраняется копией с датой."""
    out: dict[str, dict[str, Any]] = {}
    todo = []
    for u in dict.fromkeys(u for u in urls if u and u.startswith(("http://", "https://"))):
        if u in c.page_cache and (c.page_cache[u] or not retry_empty):  # retry_empty: не открылась — ещё раз
            out[u] = {"text": c.page_cache[u], "fetched": c.page_meta.get(u, {}).get("fetched", ""),
                      "status": c.page_meta.get(u, {}).get("status", "ok")}
            continue
        p = _snap_path(c, u)
        if p and p.is_file():
            try:
                d = await asyncio.to_thread(lambda: json.loads(gzip.decompress(p.read_bytes())))
                c.page_cache[u] = d.get("text", "")
                c.page_meta[u] = {"fetched": d.get("fetched", ""), "status": d.get("status", "ok"), "sha": d.get("sha", ""),
                                  "links": d.get("links") or []}
                out[u] = {"text": c.page_cache[u], "fetched": d.get("fetched", ""), "status": d.get("status", "ok")}
                continue
            except (OSError, ValueError):
                pass
        todo.append(u)
    if todo and c.link_checker:
        try:
            got = await (c.link_checker(todo, texts=True) if browser else c.link_checker(todo, texts=True, browser=False))
        except TypeError:
            try:  # проверка ссылок без параметра browser (тесты, старые подмены)
                got = await c.link_checker(todo, texts=True) if not browser else {}
            except TypeError:
                got = {}
        except Exception as e:  # noqa: BLE001 — страницы не скачались: ячейки останутся «не подтверждено»
            log.warning("%sстраницы не скачались: %s", c._tag, e)
            got = {}
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        for u in todo:
            r = (got or {}).get(u) or {}
            text = S.plain(r.get("text") or "")  # как у проверки ссылок: без регистра, кавычек и разных тире
            status = r.get("status") or "error"
            c.page_cache[u] = text
            c.page_meta[u] = {"fetched": now, "status": status, "sha": S.sha(text) if text else "",
                              "pdf": bool(r.get("pdf")), "links": list(r.get("links") or [])[:6]}
            out[u] = {"text": text, "fetched": now, "status": status}
            p = _snap_path(c, u)
            if p and text:
                try:
                    await asyncio.to_thread(_save_snapshot, p, {"url": u, "fetched": now, "status": status,
                                                                "sha": S.sha(text), "text": text,
                                                                "links": list(r.get("links") or [])[:6]})
                except OSError as e:
                    log.warning("%sкопия страницы не сохранилась: %s", c._tag, e)
    for u in todo:
        out.setdefault(u, {"text": "", "fetched": "", "status": "error"})
    return out


def _save_snapshot(p: Path, d: dict[str, Any]) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(gzip.compress(json.dumps(d, ensure_ascii=False).encode("utf-8")))


def trim_snapshots(folder: Path | str, limit_mb: int) -> int:
    """Папка копий страниц не больше limit_mb: старые копии удаляются первыми. Возвращает число удалённых."""
    d = Path(folder)
    if not d.is_dir():
        return 0
    files = sorted(d.glob("*.json.gz"), key=lambda f: f.stat().st_mtime)
    total = sum(f.stat().st_size for f in files)
    removed = 0
    while files and total > limit_mb * 1024 * 1024:
        f = files.pop(0)
        total -= f.stat().st_size
        f.unlink(missing_ok=True)
        removed += 1
    return removed


# ------------------------------------------------------------------------------------------------ этапы

async def run(c: Council, question: str, *, criteria: list[str] | None, context: str | None, followup_of: str,
              started: str, t0: float) -> SessionResult:
    sc = c.cfg.selection
    chair = c.cfg.member(c.cfg.chair)
    c._question = question  # чтобы узнать прежние заседания с тем же заданием
    docs = "\n".join(a.text for a in c.attachments if getattr(a, "kind", "") == "document")
    from ..splitter import heuristic_objects
    hint = list(c.fixed_objects) or heuristic_objects("\n".join([question, context or "", docs]))

    # 1. Рамка
    c._emit("labels", labels={FACT_CHECKER: search_label(c)})  # на экране — «поиск · Sonar Pro», а не «факт-чек»
    for st in ("discover", "screen", "sources", "lists"):  # свой предел поиска: найденное идёт модели на вход
        c.stage_search_limits[st] = (sc.search_uses, sc.search_results)
    c.stage_search_limits["sites"] = (SITES_BATCH, 3)
    c.stage_search_limits["dossier"] = (sc.dossier_batch, 5)  # досье: поиск по каждой компании пачки  # поиск сайтов: по поиску на компанию, нужна первая ссылка
    c._emit("stage", stage="framing", title="Рамка отбора: кто кандидат, признаки и веса, где искать")
    start0 = sc.start
    try:
        # этапы «Отбора» — свои имена в журнале и в истории длин ответов (не путать с «framing» и «verdict» других
        # режимов: короткий вывод отбора иначе занижал бы резерв длинного итога исследования)
        # что просит задание — найти кандидатов, проверить данный список или и то и другое — решает председатель:
        # названия в тексте бывают конкурентами, примерами и исключёнными, а не списком на проверку
        frame = await c._ask(chair, "frame",
                             S.frame_prompt(question, context, criteria, hint, start0, sc.max_attributes, sc.angles,
                                            conditions=c.user_conditions),
                             S.SelectionFrame, meta=META)
    except (ProviderError, InvalidResponse) as e:
        if not _soft(e):
            raise
        raise S.CouncilError(f"рамка отбора не получилась: {e}") from e
    if not frame.attributes:
        raise S.CouncilError("рамка отбора без признаков — нечего сравнивать")
    frame = S.keep_user_conditions(S.chair_screen_rules(frame), c.user_conditions)
    if c.user_conditions:
        c.requirements = list(c.user_conditions)  # в отчёте — как требования задания
    bench = {S.norm_name(b) for b in frame.benchmarks if S.norm_name(b)}
    named = list(c.fixed_objects) or (hint if start0 in ("check", "extend") and not frame.objects else [])
    seeds = [o for o in dict.fromkeys([*named, *frame.objects]) if S.norm_name(o) not in bench]
    if start0 != "auto":
        start = start0
    elif c.fixed_objects:  # объекты части серии — всегда проверка данного списка
        start = "check"
    else:
        start = frame.start or ("check" if len(seeds) >= 3 else "find")
    if start == "check" and not seeds:
        start = "find"  # проверять нечего — ищем
    log.info("%sотбор: председатель — «%s», кандидатов в задании %d, не кандидаты (конкуренты, исключённые): %s",
             c._tag, frame.start or "—", len(seeds), ", ".join(frame.benchmarks) or "—")
    frame = apply_frame_edits(frame, gate(c, "frame", {"frame": frame.model_dump()}))  # правку на остановке — как есть
    attrs = frame.attributes
    if not attrs:
        raise S.CouncilError("в рамке не осталось признаков — нечего сравнивать")
    top_n = sc.top_n or frame.top_n or 12  # первая группа: из настроек, из задания, иначе 12
    c._emit("selection_frame", frame=frame.model_dump(), start=start, seeds=len(seeds), method=sc.method)
    log.info("%sотбор: старт %s, признаков %d, объектов в задании %d", c._tag, start, len(attrs), len(seeds))

    # 2. Поиск кандидатов
    found_meta: dict[str, Any] = {}
    if start in ("find", "extend"):
        entities, found_meta = await discover(c, frame, seeds if start == "extend" else [])
    else:
        entities = S.merge_candidates([], seeds)
    if not entities:
        raise S.CouncilError("кандидатов не нашлось — уточните задание или дайте свой список")
    # предел списка: по очереди из каждого направления (а не «найденных чаще всего» — те, кого нашёл один поиск,
    # специалисты и сырьевики, иначе уходили первыми); сколько не вошло — видно на остановке
    # предел не меньше двойного размера таблицы из задания: часть кандидатов отсеется, а таблица должна набраться
    cap_c = max(sc.max_candidates, 2 * max(sc.shortlist, frame.shortlist, frame.top_n)) if sc.max_candidates else 0
    cut = max(0, len(entities) - cap_c) if cap_c else 0  # 0 — без предела
    # веса признаков этого задания — до первой сортировки (иначе предел резал по весам прошлого заседания)
    SCREEN_WEIGHTS.clear()
    SCREEN_WEIGHTS.update({a.id: max(0.5, float(a.weight)) for a in attrs})
    over: list[dict[str, Any]] = []  # не вошедшие в предел — в «требуют проверки» с причиной, а не бесследно
    cap_meta: dict[str, Any] = {}
    if cut:
        entities, over, cap_meta = cap_with_quota(diverse_order(entities), cap_c, frame.required_angles)
        log.info("%sотбор: кандидатов %d, предел %d — %d не вошли; место обязательным поискам: %d, без места: %d",
                 c._tag, cap_c + cut, cap_c, cut, cap_meta["reserved"], len(cap_meta["uncovered"]))
        c._emit("candidates_cut", shown=len(entities), cut=cut, limit=cap_c, reserved=cap_meta["reserved"],
                uncovered=cap_meta["uncovered"])
        found_meta["cap"] = {"limit": cap_c, "cut": cut, **cap_meta}
    if start in ("find", "extend"):
        dec = gate(c, "candidates", {"items": entities, "completeness": found_meta.get("completeness"), "cut": cut,
                                     "plan": found_meta.get("plan"),
                                     "groups": S.group_hints(entities),
                                     **({"dossier": {"per": dossier_price(c)}} if sc.method == "dossier" else {})})
        dec = remap_decision(dec, entities)
        if dec and dec.get("merge"):
            entities = S.merge_entities(entities, dec["merge"])
        entities = apply_list_edits(entities, dec)

    if sc.method == "dossier":  # досье на компанию одним поиском; лучших выбирают «Дебаты» по этому списку
        return await run_dossier(c, question, frame, start, entities, over, cap_c, found_meta,
                                 followup_of=followup_of, started=started, t0=t0)

    # 3. Отсев
    excluded: list[dict[str, Any]] = []
    experts_used: list[dict[str, Any]] = []
    screened: dict[str, dict[str, Any]] = {}
    screen_attrs = [a for a in attrs if a.screen]
    if sc.screen and screen_attrs and start != "check" and sc.screen_by == "pages":
        # сначала сайт, потом склейка: у кого нет своего сайта — ищем его (Sonar, пачками); карточки с одним сайтом —
        # одна компания. Так дубли, разошедшиеся по названиям, сходятся до отсева (и отсев не платит за каждый)
        from .. import registry as R
        known = registry_sites(c, R.market_of(question), entities, "sites:screen", "discover")  # сайт известен — не ищем
        if known:
            log.info("%sотбор: сайты %d кандидатов взяты из реестра рынка", c._tag, known)
        lost = sorted([e for e in entities if not own_site(e) and not e.get("_sites_tried")],
                      key=lambda e: -len(e.get("angles") or []))
        if lost:
            await find_sites(c, lost[:SCREEN_SITES])
        entities, n_site = S.merge_by_site(entities)
        if n_site:
            log.info("%sотбор: по общему сайту склеено %d карточек", c._tag, n_site)
            c._emit("warning", stage="screen", member="",
                    text=f"отсев: {n_site} карточек оказались дублями — у них один официальный сайт; склеены")
    if sc.screen and screen_attrs and start != "check":
        # торговое название (贸易, 进出口, Trading) — не повод исключать: у группы завод и экспортная фирма бывают
        # разными юрлицами. В отсев не идут (бесплатно), остаются «не выяснено» с вопросом и видны в отчёте в разделе
        # «требуют проверки»; в таблицу сами не попадают
        traders = {e["id"]: trader_name_of(e) for e in entities if not e.get("seed") and trader_name_of(e)}
        if traders:
            log.info("%sотбор: %d компаний с торговым названием — без отсева, «требуют проверки»", c._tag, len(traders))
            c._emit("warning", stage="screen", member="",
                    text=f"отсев: {len(traders)} компаний с торговым названием (贸易, 进出口, Trading) — не проверяются, "
                         "в отчёте среди «требуют проверки»")
        screened = await screen(c, frame, screen_attrs, [e for e in entities if e["id"] not in traders])
        for oid, nm in traders.items():
            screened[oid] = {"result": "unclear", "trader": True, "checks": [],
                             "reason": f"не выяснено: торговое название («{nm[:80]}») — есть ли свой завод или связь с ним"}
        for e in entities:
            r = screened.get(e["id"]) or {"result": "unclear", "reason": "отсев не дал ответа"}
            e["screen"] = r
        if sc.expert:
            experts_used = await expert_opinion(c, frame, screen_attrs, entities)
        # ваш список отсев не выбрасывает: вы сами назвали эти объекты — они идут на подробную проверку с пометкой;
        # «да» эксперта тоже не даёт исключить: проверка сказала «нет», эксперт «да» — в таблицу с пометкой
        excluded = [{"id": e["id"], "name": e["name"], "reason": e["screen"]["reason"]}
                    for e in entities if e["screen"]["result"] == "fail" and not e.get("seed") and not S.suits(e)]
    screened_on = bool(sc.screen and screen_attrs and start != "check")
    assign_statuses(entities, screen_attrs, screened_on)
    from .. import registry as R
    market = R.market_of(question)
    R.history(c.cfg.runs_dir, market, entities, getattr(c, "session_id", "") or "")  # что было в прежних заседаниях
    SCREEN_WEIGHTS.clear()
    SCREEN_WEIGHTS.update({a.id: max(0.5, float(a.weight)) for a in attrs})
    # Один принцип вместо пяти отсечек: у каждой компании статус по доказательствам — подходит (страница или эксперт),
    # вероятно (не подтверждено одно условие или её нашли 3+ поиска), не подходит (с цитатой), неизвестно. В
    # предложенный список идут ваши, «подходит» и «вероятно» — все; урезать можно на остановке. Бюджет («Проверять
    # подробно», число из задания) режет список сам, только когда остановки нет (бот) или число задано на экране
    # вопроса. Никто не пропадает: не вошедшие — в «требуют проверки» со статусом.
    task_n = max(frame.shortlist, frame.top_n) if frame.shortlist else 0
    pri = [e for e in entities if e.get("seed") or e.get("status") in ("fit", "likely")]
    if not screened_on or not sc.shortlist_only_pass or not any(e.get("status") in ("fit", "likely") for e in entities):
        pri = [e for e in entities if e.get("seed") or e.get("status") != "unfit"]
    pri = diverse_order(pri)
    keep_all = sorted([e for e in entities if e.get("seed") or e.get("status") != "unfit"], key=_order)
    limit = sc.shortlist or task_n or sc.max_deep or len(pri)
    cap = limit if sc.max_deep or sc.shortlist else len(pri)
    if sc.shortlist:          # число на экране вопроса — ваше прямое указание
        shortlist = pri[:sc.shortlist]
    elif not gate_on(c, "shortlist"):  # остановки нет — бюджет режет сам; остальные — «требуют проверки»
        shortlist = pri[:limit] if sc.max_deep else pri
    else:
        shortlist = pri
    log.info("%sотбор: статусы %s; предложено %d (предел для «урезать» %d)", c._tag,
             {k: sum(1 for e in entities if e.get("status") == k) for k in ("fit", "likely", "unfit", "unknown")},
             len(shortlist), limit)
    coverage = required_coverage(frame, keep_all, shortlist)  # для охвата категорий — и «не выяснено»
    added = [e for x in coverage for e in x.pop("_add")]
    if added:
        shortlist = shortlist + [e for e in dict((e["id"], e) for e in added).values() if e not in shortlist]
        log.info("%sотбор: охват обязательных поисков — добавлено %d кандидатов", c._tag, len(added))
    if coverage:
        c._emit("coverage", items=coverage)
    if start != "check":
        dec = gate(c, "shortlist", {"items": entities, "shortlist": [e["id"] for e in shortlist],
                                    "excluded": excluded, "coverage": coverage, "groups": S.group_hints(entities),
                                    "limit": min(limit, cap) if sc.max_deep else 0})
        if dec is not None:
            dec = remap_decision(dec, entities)
            if dec.get("merge"):
                entities = S.merge_entities(entities, dec["merge"])
            ids = [i for i in dec.get("keep") or [] if any(e["id"] == i for e in entities)]
            # добавленное вами по имени, если программа его уже нашла (под другим названием) — это тот же кандидат
            # с его страницами, а не новый пустой объект
            add = []
            for name in dec.get("add") or []:
                hit = _match_entity_strict(str(name), entities)
                if hit is not None:
                    hit["added"] = True
                    if hit["id"] not in ids:
                        ids.append(hit["id"])
                else:
                    add.append(name)
            shortlist = [e for i in ids for e in entities if e["id"] == i] + apply_list_edits([], {"add": add},
                                                                                                start_n=_max_id(entities))
            entities += [e for e in shortlist if e not in entities]
    keep_ids = {e["id"] for e in shortlist}
    excluded = [x for x in excluded if x["id"] not in keep_ids]  # возвращённые вами на остановке — не «исключены»
    pending = pending_list(entities, keep_ids, {x["id"] for x in excluded}, screen_attrs)
    if start != "check":  # реестр рынка: все кандидаты заседания со статусом — для следующих заседаний
        n_reg = R.update(c.cfg.runs_dir, market, _task_keys(question), getattr(c, "session_id", "") or "", entities)
        log.info("%sреестр рынка «%s»: обновлено %d компаний", c._tag, market, n_reg)
    pending += [{"id": e["id"], "name": e["name"], "names": (e.get("names") or [])[:4], "website": e.get("website") or "",
                 "location": e.get("location") or "", "found_by": [str(a) for a in (e.get("angles") or [])][:4],
                 "angles": len(e.get("angles") or []), "confirmed": [], "open": [], "passed": False, "page_pass": False,
                 "reason": f"не проверялся: за пределом «Кандидатов всего» ({cap_c}) — поднимите предел или включите "
                           "«Без предела кандидатов»"} for e in over]
    c._emit("shortlist", count=len(shortlist), excluded=len(excluded), total=len(entities),
            objects=[{"id": e["id"], "name": e["name"]} for e in shortlist])

    # 4. Подробное заполнение
    # страница, общая для трёх и более объектов, — список или каталог (выставка, реестр), а не страница завода:
    # её не считаем «уже найденной страницей объекта»
    freq: dict[str, int] = {}
    for e in shortlist:
        for u in {e.get("url") or "", *(e.get("urls") or [])}:
            if u:
                freq[u] = freq.get(u, 0) + 1
    c.list_urls = {u for u, k in freq.items() if k >= 3}
    # сайт → объект: страницу с сайта другого объекта таблицы не берём в источники этого (ZOOMSHEAL получил адрес
    # и «идентификацию» со страниц Shandong Yuwang)
    c.object_sites = {}
    for e in shortlist:
        st = S.site_of(e.get("website") or "")
        if st:
            c.object_sites.setdefault(st, e["id"])
    fillers = pick_fillers(c)
    c._emit("stage", stage="fill", title=f"Заполнение таблицы: {len(shortlist)} {_obj_word(len(shortlist))} × "
                                          f"{len(attrs)} признаков; читают {', '.join(m.name for m in fillers)}")
    rows: dict[str, dict[str, Any]] = {}
    sem = asyncio.Semaphore(sc.parallel)

    fprog = {"done": 0, "total": len(shortlist)}
    c._emit("progress", stage="fill", unit="объектов", **fprog)

    async def one(e: dict[str, Any]) -> None:
        async with sem:
            try:
                rows[e["id"]] = await fill_object(c, frame, attrs, e, fillers)
            finally:
                fprog["done"] += 1
                c._emit("progress", stage="fill", unit="объектов", **fprog)

    results = await asyncio.gather(*(one(e) for e in shortlist), return_exceptions=True)
    for r in results:
        if isinstance(r, (BudgetExceeded, OutOfCredits)):
            raise r
        if isinstance(r, BaseException) and not _soft(r):
            raise r

    # 5. Разбор спорного
    disputed = [(oid, a) for oid, row in rows.items() for a in attrs
                if (row["cells"].get(a.id) or {}).get("status") == "disputed"]
    if disputed and sc.skip_neutral_disputes:
        quiet = neutral_disputes(attrs, rows, top_n, sc.use_trust)
        if quiet:
            c._emit("disputes_neutral", cells=len(quiet), total=len(disputed))
            log.info("%sспорных ячеек, не меняющих первую группу и лидера: %d из %d — без судей", c._tag,
                     len(quiet), len(disputed))
    if any((row["cells"].get(a.id) or {}).get("status") == "disputed" and not row["cells"][a.id].get("neutral")
           for row in rows.values() for a in attrs):
        await resolve_disputes(c, frame, attrs, shortlist, rows, fillers)

    # 6. Решение: ранг, устойчивость, что выяснить — расчётом; вывод председателя
    # объекты, о которых не нашлось ни одного значения, — не в ранг (иначе стоят последними с нулём, как «худшие»)
    unchecked = [{"id": e["id"], "name": e["name"]} for e in shortlist if e["id"] in rows
                 and not any(cell.get("status") not in (None, "none") for cell in rows[e["id"]]["cells"].values())]
    for x in unchecked:
        rows.pop(x["id"], None)
    objects = [e for e in shortlist if e["id"] in rows]
    table = {oid: rows[oid]["cells"] for oid in rows}
    names = {e["id"]: e["name"] for e in objects}
    rank = S.ranking(attrs, table, use_trust=sc.use_trust)
    top_n = min(top_n or len(rank), len(rank))
    # допуск к победе — отдельно от баллов (аудит 13.12, S17); правила выключены в настройках — только баллы
    elig = S.eligibility(attrs, table, objects) if c.cfg.condition_rules else {}
    bad_rules = S.unparsed_rules(attrs) if elig else []
    if bad_rules:  # иначе условие молча «неизвестно» у всех (аудит D-03)
        c._emit("warning", stage="table", member="",
                text="правило не разобрано — условие не проверяется автоматически: " + "; ".join(
                    f"«{a.name}»: {a.knockout}" for a in bad_rules) + ". Запишите его как «менее 500 т/год», "
                    "«до 500», «от 100» или «нет»")
    sens = S.sensitivity(attrs, table, names, use_trust=sc.use_trust)
    voi = S.value_of_information(attrs, table, names, top_n, use_trust=sc.use_trust)
    sel = {"frame": frame.model_dump(), "start": start, "attributes": [a.model_dump() for a in attrs],
           "objects": objects, "table": table, "ranking": rank, "top_n": top_n, "sensitivity": sens, "voi": voi,
           "excluded": excluded, "unchecked": unchecked, "pending": pending, "experts": experts_used,
           "candidates": len(entities), "eligibility": elig,
           **({} if c.cfg.condition_rules else {"condition_rules": False}),
           "discovery": found_meta,
           "fillers": [m.name for m in fillers], "sources": sources_used(c, table, rows),
           "stats": cell_stats(table), "settings": sc.model_dump()}
    c._emit("ranked", ranking=rank[:30], names=names, top_n=top_n, stats=sel["stats"])
    c._emit("stage", stage="verdict", title="Вывод председателя по таблице")
    conclusion = None
    try:
        conclusion = await c._ask(
            chair, "conclusion",
            S.conclusion_prompt(frame, S.table_text(sel), "\n".join(f"- {names.get(v['object'])}: {v['text']}" for v in voi),
                                "\n".join(f"- {s['text']}" for s in sens),
                                "; ".join(f"{x['name']} ({x['reason'][:80]})" for x in excluded[:30]), top_n,
                                c.cfg.answer_size == "brief", _counts_text(len(entities), len(excluded), len(shortlist),
                                                                           len(objects))),
            S.Conclusion, meta=META, max_tokens=8000)  # этап в журнале — «conclusion» (см. рамку)
    except (ProviderError, InvalidResponse) as e:
        if not _soft(e):
            raise
        c.stats.setdefault(chair.name, MemberStats()).failures.append(f"verdict: {e}")
        c._emit("member_failed", stage="verdict", member=chair.name, error=str(e))
    win_id = S.table_winner(rank, elig)
    winner = names.get(win_id or "", "")
    why = conclusion.summary if conclusion else "Ранг посчитан по таблице; вывод председателя не получен."
    defects: list[str] = []
    if elig and win_id is None:  # нарушают все — победителя нет
        defects = [f"{names.get(r['object'])}: {S.gate_line(elig.get(r['object']))}" for r in rank[:10]]
    elif rank and win_id != rank[0]["object"]:
        why = (f"Первый по баллам — {names.get(rank[0]['object'])}, но у него нарушено обязательное условие "
               f"({S.gate_line(elig.get(rank[0]['object']))}); победитель — первый из допустимых. " + why)
    if win_id and (elig.get(win_id) or {}).get("status", "pass") != "pass":
        why += f"\n\nВыбор условный: {S.gate_line(elig[win_id])}."
    sel["winner"] = win_id or ""
    verdict = Verdict(winner=winner or (names.get(rank[0]["object"], "") if rank and win_id is None else ""),
                      final_answer=S.report_md(sel, conclusion), why=why,
                      risks=conclusion.risks if conclusion else [],
                      acceptable=not defects, decisive_defects=defects)
    sel["conclusion"] = conclusion.model_dump() if conclusion else None
    c._emit("verdict", verdict=verdict, ideas=[])
    if c.snapshot_dir and sc.snapshots:  # папка копий страниц — не больше предела; старые копии удаляются
        try:
            await asyncio.to_thread(trim_snapshots, c.snapshot_dir, sc.snapshot_mb)
        except OSError as e:
            log.warning("%sпапка копий страниц не очищена: %s", c._tag, e)
    return SessionResult(
        question=question, refined_question=frame.refined_question or question, criteria=[a.name for a in attrs],
        mode="selection", authors={}, initial_proposals={}, proposals={}, critiques={}, ballots={}, tally=[],
        verdict=verdict, stats=c.stats, transcript=c.transcript, started_at=started,
        duration_s=round(time.monotonic() - t0, 1), attachments=[a.meta() for a in c.attachments],
        image_notes=dict(c.image_notes), image_notes_by=c.image_notes_by, followup_of=followup_of,
        thread=c.history, chair_proposed=False, requirements=c.requirements, selection=sel,
        user_conditions=list(c.user_conditions))


def _word(n: int, one: str, few: str, many: str) -> str:
    n = abs(n) % 100
    return one if n % 10 == 1 and n != 11 else few if 2 <= n % 10 <= 4 and not 12 <= n <= 14 else many


def _obj_word(n: int) -> str:
    n = abs(n) % 100
    return "объект" if n % 10 == 1 and n != 11 else "объекта" if 2 <= n % 10 <= 4 and not 12 <= n <= 14 else "объектов"


def apply_frame_edits(frame: S.SelectionFrame, dec: dict[str, Any] | None) -> S.SelectionFrame:
    """Правка рамки человеком: веса, признаки отсева, удалённые и новые признаки."""
    if not dec:
        return frame
    attrs = []
    drop = set(dec.get("drop") or [])
    weights = dec.get("weights") or {}
    screen_ids = dec.get("screen")
    for a in frame.attributes:
        if a.id in drop:
            continue
        upd: dict[str, Any] = {}
        if a.id in weights:
            upd["weight"] = max(0.0, min(10.0, float(weights[a.id])))
        if screen_ids is not None:
            upd["screen"] = a.id in screen_ids
        attrs.append(a.model_copy(update=upd))
    for x in dec.get("add") or []:
        if isinstance(x, dict) and str(x.get("name", "")).strip():
            attrs.append(S.Attribute.model_validate(x))
        elif isinstance(x, str) and x.strip():
            attrs.append(S.Attribute(name=x.strip()))
    data = frame.model_dump()
    data["attributes"] = [a.model_dump() for a in attrs]
    return S.SelectionFrame.model_validate(data)


def _max_id(entities: list[dict[str, Any]]) -> int:
    return max((int(e["id"][1:]) for e in entities if str(e.get("id", "")).startswith("O") and e["id"][1:].isdigit()),
               default=0)


def apply_list_edits(entities: list[dict[str, Any]], dec: dict[str, Any] | None, start_n: int | None = None
                     ) -> list[dict[str, Any]]:
    """Правка списка человеком: убрать (drop), добавить своих (add)."""
    if not dec:
        return entities
    drop = set(dec.get("drop") or [])
    out = [e for e in entities if e["id"] not in drop]
    n = start_n if start_n is not None else _max_id(entities)  # новые номера — после самого большого (не после длины)
    known = {S.norm_name(x) for e in out for x in e.get("names") or [e["name"]]}
    for name in dec.get("add") or []:
        name = str(name).strip()
        if not name or S.norm_name(name) in known:
            continue
        n += 1
        known.add(S.norm_name(name))
        out.append({"id": f"O{n}", "name": name, "names": [name], "website": "", "location": "", "angles": ["ваш список"],
                    "seed": True, "added": True, "url": "", "quote": "", "why": "добавлено вами", "merged": False})
    return out


REQ_PACK = 20  # обязательных поисков в одном пакете


def plan_waves(required: list[str], others: list[str], waves_on: bool) -> list[dict[str, Any]]:
    """Волны поиска. Обязательные поиски задания — все, пакетами по REQ_PACK, их не пропускает никакая оценка полноты
    («must»); к последнему пакету — половина остальных направлений рамки, вторая половина — «optional»: её можно не
    искать, если список почти полон и контрольный поиск по ней не нашёл новых. Без обязательных первая волна — половина
    направлений (не меньше 4). waves_on=False — все направления сразу, без пропусков."""
    packs = [required[i:i + REQ_PACK] for i in range(0, len(required), REQ_PACK)]
    if not waves_on:
        if not packs:
            return [{"angles": list(others), "kind": "must"}] if others else []
        packs[-1] = packs[-1] + list(others)
        return [{"angles": p, "kind": "must"} for p in packs]
    half = -(-len(others) // 2) if packs else max(4, -(-len(others) // 2))
    head, tail = list(others[:half]), list(others[half:])
    if packs:
        packs[-1] = packs[-1] + head
    else:
        packs = [head] if head else []
    out = [{"angles": p, "kind": "must"} for p in packs if p]
    if tail:
        out.append({"angles": tail, "kind": "optional"})
    return out


def plan_summary(track: dict[str, dict[str, Any]], entities: list[dict[str, Any]]) -> dict[str, Any]:
    """План поиска для отчёта и экрана решения: по каждому направлению — статус, поисков, ответило, найдено и сколько
    нашло только оно (прирост уникальных); итоговые счётчики — выполнено, обязательных выполнено, не выполнены."""
    found: dict[str, int] = {}
    unique: dict[str, int] = {}
    for e in entities:
        srcs = {a.split(S.BY)[0] for a in e.get("angles") or [] if S.BY in a}
        for a in srcs:
            found[a] = found.get(a, 0) + 1
        if len(srcs) == 1:
            a = next(iter(srcs))
            unique[a] = unique.get(a, 0) + 1
    items = []
    for a, t in track.items():
        items.append({**t, "angle": a[:200], "found": found.get(a, 0), "unique": unique.get(a, 0)})
    req = [x for x in items if x["required"]]
    counts = {"total": len(items), "done": sum(1 for x in items if x["status"] == "done"),
              "required": len(req), "required_done": sum(1 for x in req if x["status"] == "done"),
              "skipped": sum(1 for x in items if x["status"] == "skipped"),
              "failed": sum(1 for x in items if x["status"] == "failed"),
              "not_done": [x["angle"][:120] for x in items if x["status"] != "done"][:12]}
    return {"items": items, "counts": counts}


async def discover(c: Council, frame: S.SelectionFrame, seeds: list[str]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Поиск кандидатов: каждое направление ищет отдельно; дубли склеиваются; полнота — по повторным находкам.
    Мало повторов (список далёк от полного) — ещё круг с новыми направлениями от председателя."""
    sc = c.cfg.selection
    chair = c.cfg.member(c.cfg.chair)
    # обязательные поиски задания — все, без среза (аудит 13.12, S04: 21-е направление с отдельным кандидатом
    # пропускалось): пакетами по REQ_PACK, чтобы ход и остановка по бюджету были видны по пакетам
    required = list(dict.fromkeys(frame.required_angles))
    others = [a for a in frame.angles[:sc.angles] if a not in required]
    angles = required + others or ["general web search for the candidates"]
    # кто ищет: модель поиска и (по умолчанию) все участники — каждый по всем направлениям, своим поисковиком
    hunters = discover_hunters(c)
    scouting = any(m.name.startswith("поиск ") for m in hunters)
    c.stage_search_engine["discover"] = "native" if scouting else sc.discover_engine
    if scouting or sc.discover_engine == "native":
        pool = list(sc.discover_engines) or ["exa"]
        # (своё имя: «others» — это направления; раньше здесь его перезаписывали списком моделей, и размер первой
        # волны зависел от числа моделей)
        no_native = [m for m in hunters if m.name != FACT_CHECKER and not has_native_search(m.model)]
        for i, m in enumerate(no_native):
            c.stage_search_engine[f"discover:{m.name}"] = pool[i % len(pool)]
        engines = {m.name: c.stage_search_engine.get(f"discover:{m.name}", "свой") for m in hunters
                   if m.name != FACT_CHECKER}
        log.info("%sпоиск кандидатов: поисковики %s", c._tag, engines)
    found: list[tuple[str, S.Candidate]] = []
    used: list[str] = []
    rounds_meta = []
    waves = plan_waves(required, others if required else angles, sc.discover_waves)
    frame_angles = list(angles)
    # план поиска: судьба каждого направления — выполнено, не ответило, пропущено и почему (аудит 13.12, S03/S04)
    track: dict[str, dict[str, Any]] = {a: {"angle": a, "required": a in required, "status": "planned", "searches": 0,
                                            "ok": 0, "found": 0, "reason": ""} for a in angles}
    wave_i = 0
    ctrl_new: int | None = None  # прирост контрольного поиска перед необязательной волной
    pairs = first_pairs = 0  # независимых поисков (направление · модель): по ним считается полнота
    strikes: dict[str, int] = {}  # сбоев подряд у модели на этом этапе
    gates: dict[str, asyncio.Semaphore] = {}
    # готовые списки компаний — до поиска по направлениям: найденное в них идёт в общий список как независимые источники
    listed, n_lists = await harvest_lists(c, frame, hunters)
    if listed:
        found.extend(listed)
        frame_angles.extend(dict.fromkeys(x[0].split(S.BY)[0] for x in listed))
        pairs += n_lists
        first_pairs += n_lists
    extra = sc.rounds - 1  # кругов с новыми направлениями от председателя после запланированных волн
    rnd = -1
    kind = "plan"
    while True:
        rnd += 1
        if rnd:
            comp = S.completeness(S.merge_candidates(found), pairs)
            share = comp["share"]
            if wave_i < len(waves) and waves[wave_i]["kind"] == "rest":
                # после контрольного поиска: он нашёл новых — список не полон, идём дальше; не нашёл — остальные
                # направления волны не нужны (полнота и контрольный поиск согласны)
                if not ctrl_new:
                    rest = waves[wave_i]["angles"]
                    for a in rest:
                        track[a].update(status="skipped", reason=f"список признан полным: полнота ≈ {share}, "
                                                                 "контрольный поиск не нашёл новых")
                    log.info("%sпоиск кандидатов: полнота %s, контрольный поиск без новых — остальные %d направлений "
                             "не нужны", c._tag, share, len(rest))
                    break
            elif wave_i < len(waves) and waves[wave_i]["kind"] == "optional":
                # остальные направления рамки пропускаем, только если список почти полон (≥ 90%) И контрольный поиск по
                # одному из них не принёс новых: оценка по повторам на малой выборке бывает 1,00 при одном найденном
                # (аудит 13.12, S03: четыре направления нашли одну и ту же компанию, пятое нашло бы вторую)
                if share is not None and share >= max(sc.saturation, 0.9):
                    w = waves[wave_i]
                    waves[wave_i:wave_i + 1] = [{"angles": w["angles"][:1], "kind": "control"},
                                                *([{"angles": w["angles"][1:], "kind": "rest"}] if w["angles"][1:] else [])]
            elif wave_i >= len(waves):
                # запланированное выполнено: новые направления от председателя — только если список далёк от полного
                if extra <= 0 or share is None or share >= sc.saturation:
                    break
                extra -= 1
        if wave_i < len(waves):
            angles = waves[wave_i]["angles"]
            kind = waves[wave_i]["kind"]
            wave_i += 1
        elif rnd:
            try:
                na = await c._ask(chair, "angles", S.angles_prompt(frame, used, comp["found"], comp["share"]),
                                  S.NewAngles, meta=META)
                angles = [a for a in na.angles if a not in used][:4]
            except (ProviderError, InvalidResponse) as e:
                if not _soft(e):
                    raise
                break
            if not angles:
                break
            kind = "new"
            for a in angles:
                track.setdefault(a, {"angle": a, "required": False, "status": "planned", "searches": 0, "ok": 0,
                                     "found": 0, "reason": "", "new": True})
        from_frame = all(a in frame_angles for a in angles)
        # новые направления председателя ищут «кроме уже найденных»; волны рамки — независимо (для оценки полноты)
        known = [e["name"] for e in S.merge_candidates(found)] if rnd and not from_frame else []
        per = len(hunters) if scouting or not sc.discover_models else min(len(hunters), sc.discover_models + 1)
        part = ("" if not rnd else " — контрольный поиск (найдёт ли новых?)" if kind == "control"
                else " — ещё круг" if kind == "new" else " — следующий пакет" if kind == "must" else " — вторая волна")
        c._emit("stage", stage="discover", title=f"Поиск кандидатов{part}: "
                                                 f"{len(angles)} {_word(len(angles), 'направление', 'направления', 'направлений')}, "
                                                 f"по каждому — {per} {_word(per, 'модель', 'модели', 'моделей')} "
                                                 f"(всего ищут: {', '.join(m.name for m in hunters)})",
                members=[m.name for m in hunters])
        plan = discover_plan(angles, hunters, 0 if scouting else sc.discover_models, shift=len(used))
        # дорогие разведчики (по умолчанию OpenAI) — только по обязательным поискам задания
        must = set(frame.required_angles)
        if must and sc.scouts_required_only:
            plan = [(a, m) for a, m in plan
                    if a in must or not any(m.model.startswith(p + "/") for p in sc.scouts_required_only)]
        left = {m.name: sum(1 for _, x in plan if x.name == m.name) for m in hunters}
        left = {k: v for k, v in left.items() if v}
        by = {k: {"done": 0, "total": v, "found": 0, "failed": 0} for k, v in left.items()}
        prog = {"done": 0, "total": len(plan), "round": rnd + 1}
        taken = {(a, m.name) for a, m in plan}
        before = len(S.merge_candidates(found)) if rnd else 0
        # находки — в ячейку своего пункта плана, в общий список — по порядку плана после всех поисков: иначе
        # порядок зависел от того, кто ответил первым, и при продолжении (ответы из журнала приходят сразу) склейка
        # названий и тексты следующих запросов отличались от сохранённых — поиск оплачивался заново (этап З)
        slots: list[list[tuple[str, S.Candidate]]] = [[] for _ in plan]

        def progress() -> None:
            now = len(S.merge_candidates(found + [x for sl in slots for x in sl]))
            c._emit("progress", stage="discover", unit="поисков", **prog, by=by,
                    found=now, new=now - before if rnd else None)

        progress()

        async def hunt(i: int, a: str, m: MemberConfig) -> Any:
            gate = gates.setdefault(m.name, asyncio.Semaphore(2))  # у модели не больше двух поисков сразу: успеем
            m_use = m                                              # заметить, что она сбоит, до остальных запросов
            try:
                async with gate:
                    if strikes.get(m.name, 0) >= 2:  # два сбоя подряд — дальше не платим за неё
                        sub = next((h for h in hunters if h.name != m.name and strikes.get(h.name, 0) < 2
                                    and (a, h.name) not in taken), None)
                        if sub is None:
                            raise ProviderError(f"{m.name}: пропущено после двух сбоев подряд")
                        log.info("%s%s сбоит — направление «%s» ищет %s", c._tag, m.name, a[:40], sub.name)
                        taken.add((a, sub.name))
                        m_use = sub
                    r = await c._ask(m_use, "discover", S.discover_prompt(frame, a, sc.per_angle, known, area=c.search_area), S.Candidates,
                                     meta={**META, "angle": a}, web_search=True)
                    strikes[m_use.name] = 0
                    if m_use is not m:
                        slots[i].extend((f"{a}{S.BY}{m_use.name}", x) for x in r.items)
                        if m_use.name in by:
                            by[m_use.name]["found"] += len(r.items)
                        c._emit("candidates_found", angle=a, by=m_use.name, count=len(r.items))
                        return S.Candidates()
                # источник находки — пара «направление · модель»: полнота считается по независимым находкам
                slots[i].extend((f"{a}{S.BY}{m.name}", x) for x in r.items)
                by[m.name]["found"] += len(r.items)
                c._emit("candidates_found", angle=a, by=m.name, count=len(r.items))
                return r
            except BaseException as err:
                by[m.name]["failed"] += 1
                if isinstance(err, (ProviderError, InvalidResponse)) and m_use is m:
                    strikes[m.name] = strikes.get(m.name, 0) + 1
                elif isinstance(err, (ProviderError, InvalidResponse)):
                    strikes[m_use.name] = strikes.get(m_use.name, 0) + 1
                raise
            finally:
                left[m.name] -= 1
                by[m.name]["done"] += 1
                prog["done"] += 1
                progress()
                if not left[m.name]:
                    c._emit("member_done", stage="discover", member=m.name)

        got = await asyncio.gather(*(hunt(i, a, m) for i, (a, m) in enumerate(plan)), return_exceptions=True)
        for sl in slots:
            found.extend(sl)
        ok_n = 0
        for (a, m), r in zip(plan, got):
            if isinstance(r, (BudgetExceeded, OutOfCredits)):
                raise r
            track[a]["searches"] += 1
            if isinstance(r, BaseException):
                if not _soft(r):
                    raise r
                c.stats.setdefault(m.name, MemberStats()).failures.append(f"discover: {a}: {r}")
                c._emit("member_failed", stage="discover", member=f"{m.name} ({a[:40]})", error=str(r))
            else:
                ok_n += 1
                track[a]["ok"] += 1
        for a in angles:
            t = track[a]
            t["status"] = "done" if t["ok"] else "failed" if t["searches"] else "skipped"
            if not t["searches"]:
                t["reason"] = "некому искать (разведчики этого направления отключены)"
            elif not t["ok"]:
                t["reason"] = "ни один поиск не ответил"
        used += angles
        # полнота — по ответившим поискам: несостоявшийся поиск не «независимая находка» (аудит 13.12, S03)
        pairs += ok_n
        if all(a in frame_angles for a in angles):
            first_pairs += ok_n
        gain = len(S.merge_candidates(found)) - before
        if kind == "control":
            ctrl_new = max(0, gain)
        rounds_meta.append({"angles": angles, "found": len(S.merge_candidates(found)), "searches": len(plan),
                            "ok": ok_n, "new": gain if rnd else None, "kind": kind})
    first_angles = set(frame_angles) or set(used)  # направления рамки и готовые списки (без новых от председателя)
    first = [x for x in found if x[0].split(S.BY)[0] in first_angles]
    comp = S.completeness(S.merge_candidates(first), first_pairs)
    # находки прежних запусков (поиск заново, обновление программы), которых нет среди нынешних, — добавляем:
    # однажды найденная компания не теряется
    # совпадение — по тем же правилам, что и склейка: общее слово («Biotech») или пустая строка после очистки — не
    # совпадение (иначе Ocean Aurora с алиасом «Biotech» пропадала, если сейчас нашлась Delta Sunrise с тем же)
    def keys(cd: S.Candidate) -> set[str]:
        return {S.norm_name(x) for x in [cd.name, cd.local_name, *cd.aliases] if x and S._name_key_ok(S.norm_name(x))}
    have = {k for _, cd in found for k in keys(cd)}
    old = prior_finds(c)
    if sc.reuse_sessions:
        q0 = getattr(c, "_question", "") or frame.refined_question

        def outside() -> list[list[Any]]:
            # и реестр рынка: компании прежних заседаний с тем же заданием, с их известными сайтами
            from .. import registry as R
            got = prior_sessions(c, q0) + R.finds_for(c.cfg.runs_dir, R.market_of(q0), _task_keys(q0))
            return [[a, cd.model_dump()] for a, cd in got]
        # один снимок на заседание: реестр пополняется (и этим же заседанием) — повтор не должен видеть другое
        for a, d in recorded(c, "discover:outside", "discover", outside):
            try:
                old.append((a, S.Candidate.model_validate(d)))
            except ValueError:
                continue
    # свои ответы этого запуска (при продолжении они же — из журнала) — не «прежние находки»: иначе при повторе
    # у компании появлялись другие названия, чем в первый раз, и запросы расходились с сохранёнными (этап З)
    def ident(cd: S.Candidate) -> tuple:
        return (cd.name, cd.local_name, tuple(cd.aliases), cd.website)
    now = {ident(cd) for _, cd in found}
    old = [(a, cd) for a, cd in old if ident(cd) not in now]
    prior = [(a, cd) for a, cd in old if not (keys(cd) & have)]
    # найдена снова — к нынешней находке добавляем прежние названия и источник (ссылку с цитатой)
    # названия — от ВСЕХ совпавших прежних находок, а не от первой: при продолжении первыми идут свои находки этого
    # заседания, и от порядка не должно зависеть, какие названия у компании (иначе запросы расходились с сохранёнными)
    old_by: dict[str, list[S.Candidate]] = {}
    for _, cd in old:
        for k in keys(cd):
            old_by.setdefault(k, []).append(cd)
    for i, (a, cd) in enumerate(found):
        wases = list({id(w): w for k in sorted(keys(cd)) for w in old_by.get(k, [])}.values())
        if not wases:
            continue
        extra = [x for w in wases for x in [w.name, w.local_name, *w.aliases] if x and x not in (cd.name, cd.local_name)]
        upd: dict[str, Any] = {"aliases": list(dict.fromkeys([*cd.aliases, *extra]))[:12]}
        was = next((w for w in wases if w.url), None)
        if not cd.url and was is not None:
            upd.update(url=was.url, quote=cd.quote or was.quote)
        found[i] = (a, cd.model_copy(update=upd))
    # найдена снова, но без сайта, а прежде сайт был — берём прежний (17.11 у IVC/艾兰得 сайт пропал после
    # повторного поиска, и отсев читал только список выставки)
    old_site: dict[str, str] = {}
    for _, cd in old:
        if S.site_of(cd.website) and not S.weak_source(cd.website):
            for x in [cd.name, cd.local_name, *cd.aliases]:
                if x and S._name_key_ok(S.norm_name(x)):  # общее слово («Biotech») — не ключ
                    old_site.setdefault(S.norm_name(x), cd.website)
    kept = 0
    for i, (a, cd) in enumerate(found):
        if S.site_of(cd.website) and not S.weak_source(cd.website):
            continue
        site = next((old_site[S.norm_name(x)] for x in [cd.name, cd.local_name, *cd.aliases]
                     if x and S._name_key_ok(S.norm_name(x)) and S.norm_name(x) in old_site), "")
        if site:
            found[i] = (a, cd.model_copy(update={"website": site}))
            kept += 1
    if kept:
        log.info("%sпоиск кандидатов: %d находкам возвращён сайт из прежних запусков", c._tag, kept)
    if prior:
        found.extend(prior)
        log.info("%sпоиск кандидатов: из прежних запусков возвращено %d находок", c._tag, len(prior))
        c._emit("warning", stage="discover", member="",
                text=f"поиск: {len(S.merge_candidates(prior))} компаний, найденных в прежних запусках и прежних заседаниях "
                     "с этим заданием, возвращены в список")
    entities = S.merge_candidates(found, seeds)
    bench = {S.norm_name(b) for b in frame.benchmarks if S.norm_name(b)}
    if bench:  # конкуренты и исключённые, названные в задании, — не кандидаты, даже если поиск их принёс
        entities = [e for e in entities if not any(S.norm_name(n) in bench for n in e.get("names") or [e["name"]])]
    for e in entities:  # какие модели нашли кандидата
        # кто нашёл: модели поиска по направлениям; найденное в готовом списке — «список: …» (а не читавшая модель)
        e["models"] = sorted({a.split(S.BY)[0] if a.startswith("список: ") else a.split(S.BY)[-1]
                              for a in e["angles"] if S.BY in a})
    entities.sort(key=lambda e: (not e["seed"], -len(e["angles"]), e["name"].lower()))
    for i, e in enumerate(entities, 1):
        e["id"] = f"O{i}"
    plan_out = plan_summary(track, entities)
    c._emit("candidates", count=len(entities), completeness=comp, merged=sum(1 for e in entities if e["merged"]),
            plan=plan_out["counts"])
    log.info("%sотбор: найдено %d кандидатов (оценка полноты %s)", c._tag, len(entities), comp.get("share"))
    return entities, {"completeness": comp, "rounds": rounds_meta, "angles": used, "plan": plan_out}


async def screen(c: Council, frame: S.SelectionFrame, attrs: list[S.Attribute], entities: list[dict[str, Any]]
                 ) -> dict[str, dict[str, Any]]:
    """Отсев: короткая проверка признаков отсева у всех кандидатов пачками — по скачанным страницам (pages) или
    поиском (search)."""
    if c.cfg.selection.screen_by == "pages":
        return await screen_pages(c, frame, attrs, entities)
    sc = c.cfg.selection
    c._emit("stage", stage="screen", title=f"Отсев: {len(entities)} кандидатов по {len(attrs)} признакам "
                                          f"({', '.join(a.name for a in attrs)})")
    order = stable(entities)
    batches = [order[i:i + sc.screen_batch] for i in range(0, len(order), sc.screen_batch)]
    prog = {"done": 0, "total": len(batches), "checked": 0, "objects": len(entities)}
    c._emit("progress", stage="screen", unit="пачек", **prog)

    async def check(b: list[dict[str, Any]]) -> Any:
        try:
            return await c._ask(searcher(c), "screen", S.screen_prompt(frame, attrs, b), S.ScreenBatch,
                                meta=bmeta(b), web_search=True)
        finally:
            prog["done"] += 1
            prog["checked"] += len(b)
            c._emit("progress", stage="screen", unit="пачек", **prog)

    got = await asyncio.gather(*(check(b) for b in batches), return_exceptions=True)
    out: dict[str, dict[str, Any]] = {}
    for b, r in zip(batches, got):
        if isinstance(r, (BudgetExceeded, OutOfCredits)):
            raise r
        if isinstance(r, BaseException):
            if not _soft(r):
                raise r
            c.stats[FACT_CHECKER].failures.append(f"screen: {r}")
            continue
        for row in r.rows:
            e = _match_entity(row.object, b)
            if not e:
                continue
            checks = [ch.model_copy(update={"attr": (S.match_attr(ch.attr, attrs) or S.Attribute(name=ch.attr)).id
                                            or ch.attr}) for ch in row.checks]
            result, reason = S.screen_decide(checks, attrs)
            out[e["id"]] = {"result": result, "reason": reason, "name": e["name"],
                            "checks": [x.model_dump() for x in S.accepted_checks(checks)],
                            "raw": [x.model_dump() for x in checks]}
            # адреса из отсева — уже найденные страницы объекта: при заполнении их не ищут заново
            e["urls"] = list(dict.fromkeys([*(e.get("urls") or []),
                                            *(x.url for x in checks if x.url.startswith(("http://", "https://")))]))[:10]
            if row.website and not e.get("website"):
                e["website"] = row.website
    await verify_screen_fails(c, out, frame, attrs)
    counts = {k: sum(1 for v in out.values() if v["result"] == k) for k in ("pass", "fail", "unclear")}
    c._emit("screened", **counts, total=len(entities))
    return out


COVER_MIN = 3  # задание обычно просит «3–5 кандидатов по каждой категории»


def required_coverage(frame: S.SelectionFrame, keep: list[dict[str, Any]], shortlist: list[dict[str, Any]]
                      ) -> list[dict[str, Any]]:
    """Сколько кандидатов каждого обязательного поиска задания (категория, тип производителя) попало в короткий
    список; меньше COVER_MIN — добавить лучших из этого поиска (по числу подтверждённых отсевом признаков).
    «_add» — кого добавить (вызывающий забирает)."""
    out = []
    taken = {e["id"] for e in shortlist}
    for ra in frame.required_angles:
        def has(e: dict[str, Any]) -> bool:
            return any(a.split(S.BY)[0] == ra for a in e.get("angles") or [])
        inn = [e for e in shortlist if has(e)]
        rest = [e for e in keep if has(e) and e["id"] not in taken]
        add = rest[:max(0, COVER_MIN - len(inn))]
        taken |= {e["id"] for e in add}
        out.append({"angle": ra[:160], "in": len(inn) + len(add), "found": len(inn) + len(rest), "added": len(add),
                    "_add": add})
    return out


SCREEN_WEIGHTS: dict[str, float] = {}  # веса признаков рамки для порядка короткого списка (ставит run)


def screen_passes(e: dict[str, Any]) -> float:
    """Насколько кандидат подтверждён отсевом — по ВЕСАМ рамки: подтверждённый признак весом 10 (готовые формы,
    сторонние заказы) значит больше, чем весом 2. Раньше считалось число подтверждений («заметность»), и крупный
    завод с подтверждёнными главными признаками уступал карточке с Alibaba (16.11, IVC)."""
    w = SCREEN_WEIGHTS
    got = sum((w.get(ch.get("attr") or "", 1.0) if w else 1.0)
              for ch in (e.get("screen") or {}).get("checks") or [] if ch.get("verdict") == "pass")
    # найден в официальном реестре, годовом отчёте или рейтинге — сильный признак настоящего завода
    if any(str(a).startswith("реестр:") for a in e.get("angles") or []):
        got += 3.0
    return got


def diverse_order(keep: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Порядок списка — по статусу и силе доказательств (_order). Раньше внутри ступени чередовали направления поиска,
    и при «урезать до N» заметные заводы уступали случайным из узких поисков (на данных 21.11: 8 контрольных
    компаний из 80 против 12 при порядке по доказательствам); охват категорий задания держит required_coverage."""
    return sorted(keep, key=_order)


def cap_with_quota(ordered: list[dict[str, Any]], cap: int, required: list[str]
                   ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """Предел списка с местом каждому обязательному поиску задания (аудит 13.12, S19): сначала по одному лучшему
    (в порядке ordered) кандидату из каждой выполнимой обязательной категории, ещё не представленной, затем остаток —
    по порядку. Кандидаты, найденные чаще (массовые), больше не вытесняют единственного профильного. Категорий больше
    предела — непокрытые названы («uncovered»). Порядок внутри оставленных — исходный."""
    def has(e: dict[str, Any], ra: str) -> bool:
        return any(str(a).split(S.BY)[0] == ra for a in e.get("angles") or [])
    keep_ids: list[str] = []
    uncovered: list[str] = []
    for ra in dict.fromkeys(required):
        if any(has(e, ra) for e in ordered if e["id"] in keep_ids):
            continue
        best = next((e for e in ordered if has(e, ra)), None)
        if best is None:
            continue  # поиск ничего не нашёл — место не нужно (это видно в плане поиска)
        if len(keep_ids) >= cap:
            uncovered.append(ra[:160])
            continue
        keep_ids.append(best["id"])
    reserved = len(keep_ids)
    for e in ordered:
        if len(keep_ids) >= cap:
            break
        if e["id"] not in keep_ids:
            keep_ids.append(e["id"])
    ids = set(keep_ids)
    keep = [e for e in ordered if e["id"] in ids]
    over = [e for e in ordered if e["id"] not in ids]
    return keep, over, {"reserved": reserved, "uncovered": uncovered}


def _counts_text(found: int, excluded: int, checked: int, ranked: int) -> str:
    """Для вывода председателя: сколько кандидатов найдено и сколько из них проверено подробно. Без этого он видит
    только таблицу и пишет «найдено 25 вместо 60–80», хотя найдено 151, а в таблицу взяли 25."""
    rest = max(0, found - excluded - checked)
    return (f"Counts: candidates found {found}; excluded at screening {excluded}; checked in detail (the table) {checked}"
            f"{f', of them ranked {ranked}' if ranked != checked else ''}; found but NOT checked in detail {rest} (a "
            "size limit of the table, not a lack of candidates). Do not confuse the number found with the table size.\n")


async def screen_pages(c: Council, frame: S.SelectionFrame, attrs: list[S.Attribute], entities: list[dict[str, Any]]
                       ) -> dict[str, dict[str, Any]]:
    """Отсев по страницам: программа скачивает страницу, где поиск нашёл кандидата (нет её — главную сайта), дешёвая
    модель по тексту решает «подходит / не подходит / не ясно» с цитатой. Без поиска — в разы дешевле, и ответ не
    пустой (поиск по пачке из пяти компаний почти всегда возвращал «не выяснено»). Не открылась страница —
    «не выяснено», кандидат остаётся.

    Кандидаты идут частями по SCREEN_CHUNK: часть скачивается (без браузера — он медленный, для отсева хватает
    обычной загрузки) и сразу читается, пока качается следующая; ход виден по кандидатам. Раньше все страницы
    (556 кандидатов — до 1500 страниц) качались разом до начала чтения: минуты без движения на экране, а общий
    предел времени загрузки обрывал большую часть."""
    sc = c.cfg.selection
    reader = quick(c, pick_fillers(c)[0])
    c._emit("stage", stage="screen", title=f"Отсев: {len(entities)} кандидатов по {len(attrs)} признакам "
                                          f"({', '.join(a.name for a in attrs)}) — читаем их страницы",
            members=[reader.name])
    # страница, общая для 3+ кандидатов (список выставки, ассоциации, обзор брокера), — не страница завода: по ней
    # отсев ничего не узнаёт (17.11 艾兰得, 金达威, 安琪, 科拓 «проверялись» по спискам выставок и вышли «не выяснено»)
    freq: dict[str, int] = {}
    for e in entities:
        for u in {e.get("url") or "", *(e.get("urls") or [])}:
            if u:
                freq[u] = freq.get(u, 0) + 1
    shared = set(getattr(c, "list_urls", set())) | {u for u, k in freq.items() if k >= 3}
    plan: dict[str, list[str]] = {}
    for e in entities:
        us = [u for u in [e.get("url") or "", *(e.get("urls") or [])] if u.startswith(("http://", "https://"))
              and u not in shared and not S.weak_source(u)]
        home = _home(e["website"]) if S.site_of(e.get("website") or "") else ""
        # страница про OEM / производство (если такая среди найденных) — в первую очередь: на ней и стоит то, что
        # спрашивает отсев; затем страница находки и главная — не больше двух
        us.sort(key=lambda u: not OEM_PAGE.search(u))
        plan[e["id"]] = list(dict.fromkeys(([us[0]] if us else []) + ([home] if home else [])))[:2]
    # своей страницы нет совсем (нашли только в списке) и сайт не указан — ищем официальный сайт сразу
    lost = [e for e in entities if not plan[e["id"]] and not own_site(e) and not e.get("_sites_tried")]
    if lost:
        lost.sort(key=lambda e: -len(e.get("angles") or []))
        await find_sites(c, lost[:SCREEN_SITES])
        for e in lost:
            if own_site(e):
                plan[e["id"]] = [_home(e["website"])]
    words = [w for a in attrs for w in [a.name, *a.keywords]]
    out: dict[str, dict[str, Any]] = {}
    prog = {"done": 0, "total": len(entities), "checked": 0, "objects": len(entities)}
    c._emit("progress", stage="screen", unit="кандидатов", **prog)
    stats = {"readable": 0}
    order = stable(entities)
    chunks = [order[k:k + SCREEN_CHUNK] for k in range(0, len(order), SCREEN_CHUNK)]
    gate_chunks = asyncio.Semaphore(SCREEN_CHUNKS_AT_ONCE)

    # кто не получил ответа у первой модели (сбой пачки или пропущен в ответе) — его дочитывает вторая
    fillers = pick_fillers(c)
    backup = quick(c, fillers[1]) if len(fillers) > 1 and fillers[1].name != fillers[0].name else None
    again: list[dict[str, Any]] = []
    all_texts: dict[str, list[tuple[str, str]]] = {}

    def unanswered(b: list[dict[str, Any]], why: str, who: Any, last: bool) -> None:
        """Кандидаты без ответа: первая модель — на дочитывание второй; вторая — «не выяснено» с причиной."""
        if not last and backup is not None:
            again.extend(b)
            return
        for e in b:
            out[e["id"]] = {"result": "unclear", "reason": f"не выяснено: {why}", "name": e["name"], "checks": []}

    async def check(b: list[dict[str, Any]], texts: dict[str, list[tuple[str, str]]], who: Any = None,
                    last: bool = False) -> None:
        who = who or reader
        try:
            # 5 кандидатов × 5 признаков с цитатами не помещались в 4000: обрывы и «рассуждения съели лимит» (16.11)
            r = await c._ask(who, "screen", S.screen_read_prompt(frame, attrs, b, texts), S.ScreenBatch,
                             meta=bmeta(b), max_tokens=8000)
        except (BudgetExceeded, OutOfCredits):
            raise
        except (ProviderError, InvalidResponse) as err:
            if not _soft(err):
                raise
            why = str(err)[:300]
            c.stats.setdefault(who.name, MemberStats()).failures.append(f"screen: {why}")
            log.warning("%sотсев: %s — пачка не проверена (%s): %s%s", c._tag, who.name,
                        ", ".join(e["name"][:40] for e in b), why,
                        f" — дочитает {backup.name}" if backup is not None and not last else "")
            c._emit("member_failed", stage="screen", member=f"{who.name} (отсев: {len(b)} кандидатов)",
                    error=why + (f" — дочитает {backup.name}" if backup is not None and not last else ""))
            unanswered(b, f"отсев не удался у {who.name} — {why[:160]}", who, last)
            return
        finally:
            if not last:
                prog["done"] += len(b)
                prog["checked"] += len(b)
                c._emit("progress", stage="screen", unit="кандидатов", **prog)
        for row in r.rows:
            e = _match_entity(row.object, b)
            if not e:
                continue
            checks = [ch.model_copy(update={"attr": (S.match_attr(ch.attr, attrs) or S.Attribute(name=ch.attr)).id
                                            or ch.attr}) for ch in row.checks]
            result, reason = S.screen_decide(checks, attrs)
            out[e["id"]] = {"result": result, "reason": reason, "name": e["name"],
                            "checks": [x.model_dump() for x in S.accepted_checks(checks)],
                            "raw": [x.model_dump() for x in checks]}
            if row.website and not e.get("website"):
                e["website"] = row.website
        # кандидат, по которому модель не вернула строки (пропустила или назвала иначе), — с причиной в журнале
        missed = [e for e in b if e["id"] not in out]
        if missed:
            got_names = [row.object[:40] for row in r.rows]
            then = f"дочитает {backup.name}" if backup is not None and not last else "они «не выяснено»"
            log.warning("%sотсев: в ответе %s нет строк для %s (модель вернула: %s) — %s", c._tag, who.name,
                        ", ".join(e["name"][:40] for e in missed), "; ".join(got_names) or "пусто", then)
            c._emit("warning", stage="screen", member=who.name,
                    text=f"отсев: {who.name} не ответила по {len(missed)} из {len(b)} кандидатов пачки "
                         f"({', '.join(e['name'][:30] for e in missed)}) — {then}")
            unanswered(missed, f"в ответе {who.name} нет строки по этому кандидату", who, last)

    async def chunk(ch: list[dict[str, Any]]) -> None:
        async with gate_chunks:
            pages = await fetch_pages(c, [u for e in ch for u in plan[e["id"]]], browser=False)
        texts: dict[str, list[tuple[str, str]]] = {}
        for e in ch:
            budget = sc.screen_chars
            got = []
            for u in plan[e["id"]]:
                t = (pages.get(u) or {}).get("text") or ""
                if t and budget > 300:
                    ex = S.excerpts(t, words + list(e.get("names") or [e["name"]]), min(budget, sc.screen_chars // 2 + 500))
                    budget -= len(ex)
                    got.append((u, ex))
            texts[e["id"]] = got
        all_texts.update(texts)
        readable = [e for e in ch if texts[e["id"]]]
        stats["readable"] += len(readable)
        for e in ch:
            if not texts[e["id"]]:
                out[e["id"]] = {"result": "unclear", "reason": "не выяснено: страницы кандидата не открылись",
                                "name": e["name"], "checks": []}
        if len(readable) < len(ch):
            prog["done"] += len(ch) - len(readable)
            prog["checked"] += len(ch) - len(readable)
            c._emit("progress", stage="screen", unit="кандидатов", **prog)
        batches = [readable[k:k + sc.screen_batch] for k in range(0, len(readable), sc.screen_batch)]
        got = await asyncio.gather(*(check(b, texts) for b in batches), return_exceptions=True)
        for r in got:
            if isinstance(r, BaseException):
                raise r

    done = await asyncio.gather(*(chunk(ch) for ch in chunks), return_exceptions=True)
    for r in done:
        if isinstance(r, BaseException):
            raise r
    await screen_second_look(c, frame, attrs, entities, plan, words, out, all_texts, check, stats)
    if again and backup is not None:  # вторая модель дочитывает тех, по кому первая не ответила
        log.info("%sотсев: %s дочитывает %d кандидатов, по которым не ответила %s", c._tag, backup.name, len(again),
                 reader.name)
        c._emit("warning", stage="screen", member=backup.name,
                text=f"отсев: {backup.name} дочитывает {len(again)} кандидатов, по которым не ответила {reader.name}")
        batches = [again[k:k + sc.screen_batch] for k in range(0, len(again), sc.screen_batch)]
        got = await asyncio.gather(*(check(b, all_texts, backup, True) for b in batches), return_exceptions=True)
        for r in got:
            if isinstance(r, BaseException):
                raise r
    await verify_screen_fails(c, out, frame, attrs)
    counts = {k: sum(1 for v in out.values() if v["result"] == k) for k in ("pass", "fail", "unclear")}
    c._emit("screened", **counts, total=len(entities))
    log.info("%sотбор: отсев по страницам — %s (страницы открылись у %d из %d)", c._tag, counts, stats["readable"],
             len(entities))
    return out


async def screen_second_look(c: Council, frame: S.SelectionFrame, attrs: list[S.Attribute],
                             entities: list[dict[str, Any]], plan: dict[str, list[str]], words: list[str],
                             out: dict[str, dict[str, Any]], all_texts: dict[str, list[tuple[str, str]]],
                             check: Any, stats: dict[str, int]) -> None:
    """Второй взгляд отсева. «Не выяснено» с открывшимися страницами — программа берёт со страниц кандидата ссылки
    «Контакты / О компании / Завод» (адрес площадки и формы на главной часто не пишут: 16.11 так «не выяснено» вышло
    у 285 из 556) и дочитывает их. Страницы, не открывшиеся без браузера, — открывает браузером (до
    SCREEN_BROWSER кандидатов: браузер медленный). Обновлённых кандидатов читает та же модель."""
    sc = c.cfg.selection
    unclear = [e for e in entities if (out.get(e["id"]) or {}).get("result") == "unclear"]
    # своего сайта нет (или указан чужой: новость, площадка, ассоциация) — модель поиска находит официальный сайт;
    # отсев дочитывает его главную и «Контакты / О компании» (16.11 так за бортом остались Sirio, Baihe)
    await find_sites(c, sorted([e for e in unclear if not own_site(e) and not e.get("_sites_tried")],
                               key=lambda e: -len(e.get("angles") or []))[:SCREEN_SITES])
    homes = {e["id"]: _home(e["website"]) for e in unclear if own_site(e)}
    if homes:
        await fetch_pages(c, list(homes.values()), browser=False)  # ссылки «Контакты / О компании» — с главной
    more: dict[str, list[str]] = {}
    for e in unclear:
        read = set(plan[e["id"]])
        h = homes.get(e["id"], "")
        cand = [h] if h and h not in read else []
        cand += [u for u0 in [*plan[e["id"]], h] if u0 for u in (c.page_meta.get(u0) or {}).get("links") or []
                 if u not in read]
        if cand:
            more[e["id"]] = list(dict.fromkeys(cand))[:3]
    closed = [e for e in unclear if not all_texts.get(e["id"]) and e["id"] not in more and plan[e["id"]]]
    closed.sort(key=lambda e: -len(e.get("angles") or []))  # браузер — тем, кого находили чаще
    closed = closed[:SCREEN_BROWSER]
    if not more and not closed:
        return
    log.info("%sотсев, второй взгляд: «Контакты / О компании» у %d, браузером — %d", c._tag, len(more), len(closed))
    c._emit("warning", stage="screen", member="",
            text=f"отсев: дочитываем «Контакты / О компании» у {len(more)} кандидатов"
                 + (f" и открываем браузером страницы ещё {len(closed)}, не открывшиеся с первого раза" if closed else ""))
    pages = await fetch_pages(c, [u for us in more.values() for u in us], browser=False) if more else {}
    if closed:
        pages.update(await fetch_pages(c, [u for e in closed for u in plan[e["id"]]], browser=True, retry_empty=True))
    redo: list[dict[str, Any]] = []
    for e in entities:
        urls = more.get(e["id"]) or (plan[e["id"]] if e in closed else [])
        got = []
        for u in urls:
            t = (pages.get(u) or {}).get("text") or ""
            if t:
                got.append((u, S.excerpts(t, words + list(e.get("names") or [e["name"]]), sc.screen_chars // 2)))
        if got:
            if e in closed:
                stats["readable"] += 1
            all_texts[e["id"]] = (all_texts.get(e["id"]) or []) + got
            redo.append(e)
    if not redo:
        return
    before = {e["id"]: out.get(e["id"]) for e in redo}
    for e in redo:
        out.pop(e["id"], None)
    batches = [redo[k:k + sc.screen_batch] for k in range(0, len(redo), sc.screen_batch)]
    got_all = await asyncio.gather(*(check(b, all_texts, None, True) for b in batches), return_exceptions=True)
    for r in got_all:
        if isinstance(r, BaseException):
            raise r
    better = 0
    for e in redo:
        new, old = out.get(e["id"]), before[e["id"]]
        # второй взгляд не может ухудшить: «не выяснено» с меньшим числом подтверждений — прежний ответ
        if new is None or (new["result"] == "unclear" and old and _passes(new) < _passes(old)):
            out[e["id"]] = old
        elif new["result"] != "unclear" or _passes(new) > _passes(old or {}):
            better += 1
    log.info("%sотсев, второй взгляд: прочитано %d, яснее стало у %d", c._tag, len(redo), better)


def own_site(e: dict[str, Any]) -> bool:
    """У кандидата указан его собственный сайт (не площадка, не новость, не ассоциация)."""
    w = e.get("website") or ""
    return bool(S.site_of(w)) and not S.weak_source(w)


def site_finder(c: Council) -> MemberConfig:
    """Кто ищет официальные сайты: Perplexity Sonar (поиск встроен, найденное не идёт во вход — в разы дешевле
    Haiku и GPT mini, у которых каждая найденная страница оплачивается как вход); нет его — модель поиска.
    17.11 Sonar Pro пачками по 10 и с запретом «если не уверен» нашёл сайт у 42 из 200 — теперь пачки по 5 и
    поиск по каждой компании отдельно."""
    try:
        hunters = discover_hunters(c)
    except Exception:  # noqa: BLE001 — без каталога моделей разведчиков нет
        hunters = []
    for m in hunters:
        if m.model == "perplexity/sonar":
            return m
    return searcher(c)


async def find_sites(c: Council, ents: list[dict[str, Any]]) -> int:
    """Официальные сайты кандидатов — пачками по SITES_BATCH через разведчика со своим поиском. Возвращает, у
    скольких нашёлся."""
    if not ents:
        return 0
    found = 0
    who = site_finder(c)

    async def one(b: list[dict[str, Any]]) -> int:
        try:
            r = await c._ask(who, "sites", S.sites_prompt(b), S.Candidates,
                             meta=bmeta(b), web_search=True, max_tokens=4000)
        except (BudgetExceeded, OutOfCredits):
            raise
        except (ProviderError, InvalidResponse) as err:
            if not _soft(err):
                raise
            log.warning("%sпоиск сайтов кандидатов не удался: %s", c._tag, err)
            return 0
        n = 0
        for e in b:
            e["_sites_tried"] = True
        for it in r.items:
            e = _match_entity(it.name, b)
            if e is not None and S.site_of(it.website) and not S.weak_source(it.website):
                e["website"] = it.website
                n += 1
        return n

    order = stable(ents)
    batches = [order[k:k + SITES_BATCH] for k in range(0, len(order), SITES_BATCH)]
    for r in await asyncio.gather(*(one(b) for b in batches), return_exceptions=True):
        if isinstance(r, BaseException):
            raise r
        found += r
    log.info("%sотсев: официальные сайты (%s) найдены у %d из %d кандидатов без своего сайта", c._tag, who.name,
             found, len(ents))
    c._emit("warning", stage="screen", member="",
            text=f"отсев: найдены официальные сайты у {found} из {len(ents)} кандидатов без своего сайта — читаем их")
    return found


def _passes(r: dict[str, Any]) -> int:
    return sum(1 for ch in (r or {}).get("checks") or [] if ch.get("verdict") == "pass")


SCREEN_BROWSER = 60        # сколько не открывшихся без браузера кандидатов открыть браузером при отсеве
SCREEN_SITES = 500         # скольким кандидатам без своего сайта искать официальный сайт (Sonar, ≈$0,006 за 3)
SITES_BATCH = 3            # компаний в одном поиске сайтов (по 10 нашлось 34% сайтов — модель ищет одну-две)
SCREEN_CHUNK = 25          # кандидатов в одной части отсева (скачать страницы → прочитать)
SCREEN_CHUNKS_AT_ONCE = 3  # частей, которые качаются одновременно (по 5 страниц каждая — 15 загрузок сразу)


async def verify_screen_fails(c: Council, out: dict[str, dict[str, Any]], frame: S.SelectionFrame | None = None,
                              attrs: list[S.Attribute] | None = None) -> int:
    """«Не подходит» на отсеве засчитывается, только если программа нашла цитату этого вердикта на скачанной
    странице. Не нашла (страница не открылась, цитата неточная или не оттуда) — кандидат «сомнительный» и остаётся:
    выбросить нужный завод хуже, чем лишний раз его проверить. Возвращает, сколько исключений отменено."""
    fails = {oid: r for oid, r in out.items() if r["result"] == "fail"}
    if not fails:
        return 0
    urls = list(dict.fromkeys(ch.get("url") or "" for r in fails.values() for ch in r["checks"]
                              if ch.get("verdict") == "fail" and (ch.get("url") or "").startswith(("http://", "https://"))))
    pages = await fetch_pages(c, urls) if urls and c.link_checker else {}
    undone = 0
    proven_all: dict[str, list[dict[str, Any]]] = {}
    for oid, r in fails.items():
        proven = [ch for ch in r["checks"] if ch.get("verdict") == "fail" and ch.get("quote")
                  and S.find_quote((pages.get(ch.get("url") or "") or {}).get("text") or "", ch["quote"]) >= 0]
        if proven:
            proven_all[oid] = proven
            continue
        undone += 1
        r.update(result="unclear", reason=f"не выяснено: «не подходит» без цитаты, найденной на странице ({r['reason'][:150]})")
    # цитата настоящая — но следует ли из неё исключение? (Henan, Zhengzhou → «не материковый Китай» — нет)
    ok = await confirm_screen_fails(c, out, proven_all, frame, attrs) if proven_all else set()
    for oid in proven_all:
        r = out[oid]
        if oid in ok:
            r["verified"] = True
            continue
        undone += 1
        r.update(result="unclear", reason=f"не выяснено: вторая модель не согласилась, что цитата исключает ({r['reason'][:150]})")
    if undone:
        log.info("%sотсев: %d из %d исключений отменено — цитата не найдена на странице", c._tag, undone, len(fails))
        c._emit("screen_undone", count=undone, total=len(fails))
    return undone


async def confirm_screen_fails(c: Council, out: dict[str, dict[str, Any]], proven: dict[str, list[dict[str, Any]]],
                               frame: S.SelectionFrame | None, attrs_l: list[S.Attribute] | None) -> set[str]:
    """Одна короткая проверка всех исключений другой моделью (самой дешёвой читающей): правило исключения + цитата →
    исключать или нет. Возвращает id, кого исключить. Сбой проверки — никого не исключаем (выбросить нужный завод
    хуже, чем лишний раз его проверить)."""
    attrs = {a.id: a for a in attrs_l or []}
    items: list[tuple[str, dict[str, Any]]] = [(oid, ch) for oid, chs in proven.items() for ch in chs]
    lines = []
    for i, (oid, ch) in enumerate(items, 1):
        a = attrs.get(ch.get("attr") or "")
        lines.append(f"{i}. {out[oid].get('name') or oid} — «{a.name if a else ch.get('attr')}», excluded if: "
                     f"{(a.knockout if a else '') or 'clearly does not fit'}; found value: {ch.get('value') or '—'}; "
                     f"quote: «{(ch.get('quote') or '')[:300]}»")
    prompt = (f"Screening check for a selection study{f': {frame.refined_question}' if frame else ''}.\n"
              "For each item decide whether the QUOTE really proves that the exclusion rule applies. Exclude only if it "
              "clearly does (e.g. a factory address in Henan does NOT prove «not mainland China» — it proves the opposite; "
              "silence or vagueness proves nothing).\n\n" + "\n".join(lines)
              + '\n\nReturn JSON: {"items": [{"n": 1, "exclude": true, "why": "short"}]}')
    try:
        who = pick_fillers(c)[0]
        res = await c._ask(quick(c, who), "screen_confirm", prompt, S.ScreenConfirm, meta=META, max_tokens=6000)
    except (ProviderError, InvalidResponse) as err:
        if not _soft(err):
            raise
        c._emit("member_failed", stage="screen", member="проверка отсева", error=str(err))
        return set()
    yes = {x.n for x in res.items if x.exclude}
    keep_ex: set[str] = set()
    for i, (oid, ch) in enumerate(items, 1):
        if i in yes:
            keep_ex.add(oid)
    return keep_ex


def _match_entity_strict(name: str, items: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Найденный кандидат с этим именем: совпадение имени (без форм собственности) с любым его названием или сайт."""
    n = S.norm_name(name)
    if not S._name_key_ok(n):
        return None
    site = S.site_of(name) if "." in name else ""
    for e in items:
        if any(S.norm_name(x) == n for x in e.get("names") or [e["name"]]) or (site and S.site_of(e.get("website") or "") == site):
            return e
    return None


def _names_same(name: str, e: dict[str, Any]) -> bool:
    """Ответ модели про эту компанию: имя совпадает (или одно содержит другое) с любым её названием, либо это её
    сайт. Без запасного «единственный в списке — значит он» (аудит 10.12, E06: досье чужой компании)."""
    n = S.norm_name(name)
    if not n:
        return False
    for x in e.get("names") or [e["name"]]:
        k = S.norm_name(x)
        if k and (k == n or (S._name_key_ok(n) and S._name_key_ok(k) and (n in k or k in n))):
            return True
    site = S.site_of(name) if "." in name else ""
    if site and S.site_of(e.get("website") or "") == site:
        return True
    return _mentions(name, e)


def _match_entity(name: str, items: list[dict[str, Any]]) -> dict[str, Any] | None:
    n = S.norm_name(name)
    for e in items:
        if any(S.norm_name(x) == n for x in e.get("names") or [e["name"]]):
            return e
    for e in items:
        if any(n and (n in S.norm_name(x) or S.norm_name(x) in n) for x in e.get("names") or [e["name"]] if S.norm_name(x)):
            return e
    return items[0] if len(items) == 1 else None


async def fill_object(c: Council, frame: S.SelectionFrame, attrs: list[S.Attribute], e: dict[str, Any],
                      fillers: list[MemberConfig]) -> dict[str, Any]:
    """Один объект: поиск источников → программа скачивает страницы → две модели заполняют ячейки по тексту →
    программа ищет каждую цитату на странице и сводит варианты."""
    sc = c.cfg.selection
    meta = {**META, "object": e["id"]}
    c._emit("object_filling", object=e["id"], name=e["name"])
    src = S.ObjectSources()
    # страницы, найденные при поиске кандидатов и отсеве, уже известны: поиск источников ищет только недостающие
    shared = getattr(c, "list_urls", set())
    known = list(dict.fromkeys(u for u in [e.get("url") or "", *(e.get("urls") or [])]
                               if u.startswith(("http://", "https://")) and u not in shared))
    need = max(0, sc.pages_per_object - len(known))
    if need:
        try:
            src = await c._ask(searcher(c), "sources", S.sources_prompt(frame, e, attrs, need, known),
                               S.ObjectSources, meta=meta, web_search=True)
        except (ProviderError, InvalidResponse) as err:
            if not _soft(err):
                raise
            c.stats[FACT_CHECKER].failures.append(f"sources {e['name']}: {err}")
            c._emit("member_failed", stage="sources", member=f"{FACT_CHECKER} ({e['name'][:40]})", error=str(err))
    if src.website and not S.site_of(e.get("website", "")):
        e["website"] = src.website
    urls = list(dict.fromkeys(known + [s.url for s in src.sources if s.url] + [x.url for x in src.cells if x.url]
                              + ([_home(e["website"])] if S.site_of(e.get("website", "")) else [])))
    sites = getattr(c, "object_sites", {}) or {}
    urls = [u for u in urls if sites.get(S.site_of(u), e["id"]) == e["id"]][:sc.pages_per_object + 2]
    pages = await fetch_pages(c, urls)
    words = [w for a in attrs for w in [a.name, *a.keywords]] + list(e.get("names") or [e["name"]])
    budget = sc.object_chars
    texts: list[tuple[str, str]] = []
    for u in urls:
        t = pages.get(u, {}).get("text") or ""
        if not t or budget <= 0:
            continue
        ex = S.excerpts(t, words, min(sc.page_chars, budget))
        budget -= len(ex)
        texts.append((u, ex))
    texts, cut = S.drop_repeats(texts)  # меню, подвалы, «о компании» — один раз, а не на каждой странице
    if cut:
        c.saved_chars = getattr(c, "saved_chars", 0) + cut
    if not texts:  # страницы не открылись — модели читают хотя бы цитаты, которые вернул поиск
        texts = [(x.url or "search", f"(search snippet) {x.quote}") for x in src.cells if x.quote]
    reads: dict[str, list[S.Cell]] = {"поиск": list(src.cells)}
    got_all: list[tuple[str, Any]] = []
    first, rest = fillers[0], fillers[1:]
    if sc.second_read == "always" or not rest:
        jobs = {m.name: c._ask(m, "fill", S.fill_prompt(frame, e, attrs, texts), S.ObjectCells, meta=meta) for m in fillers}
        got_all = list(zip(jobs, await asyncio.gather(*jobs.values(), return_exceptions=True)))
    else:
        # первое прочтение; второе — только по признакам, которые влияют на ранг и ещё не подтверждены дословной
        # цитатой из документа или с сайта компании (или не найдены). Всё подтверждено — второе не нужно
        r1 = (await asyncio.gather(c._ask(first, "fill", S.fill_prompt(frame, e, attrs, texts), S.ObjectCells, meta=meta),
                                   return_exceptions=True))[0]
        if isinstance(r1, (BudgetExceeded, OutOfCredits)):  # бюджет или баланс — второе прочтение не начинаем
            raise r1
        got_all.append((first.name, r1))
        firm: set[str] = set()
        if not isinstance(r1, BaseException):
            for a in attrs:
                x = next((x for x in r1.cells if (S.match_attr(x.attr, attrs) or S.Attribute(name="?")).id == a.id
                          and x.value.strip()), None)
                v = verify_option(c, x, first.name, e, pages, a) if x is not None else {}
                if v.get("found") and v.get("kind") in ("document", "official"):
                    firm.add(a.id)
        # первое прочтение не удалось — второе читает всё (иначе признаки «для сведения» остались бы без значения)
        todo = attrs if isinstance(r1, BaseException) else [a for a in attrs if a.scorable and a.id not in firm]
        if todo:
            m2 = rest[0]
            only = None if len(todo) == len(attrs) else [a.id for a in todo]
            r2 = (await asyncio.gather(c._ask(m2, "fill", S.fill_prompt(frame, e, attrs, texts, only=only),
                                              S.ObjectCells, meta=meta), return_exceptions=True))[0]
            got_all.append((m2.name, r2))
        else:
            c.skipped_reads = getattr(c, "skipped_reads", 0) + 1
    for name, r in got_all:
        if isinstance(r, (BudgetExceeded, OutOfCredits)):
            raise r
        if isinstance(r, BaseException):
            if not _soft(r):
                raise r
            c.stats.setdefault(name, MemberStats()).failures.append(f"fill {e['name']}: {r}")
            c._emit("member_failed", stage="fill", member=name, error=f"{e['name']}: {r}")
            continue
        reads[name] = list(r.cells)
    cells: dict[str, dict[str, Any]] = {}
    for a in attrs:
        options = []
        for who, cl in reads.items():
            for x in cl:
                if (S.match_attr(x.attr, attrs) or S.Attribute(name="?")).id != a.id or not x.value.strip():
                    continue
                options.append(verify_option(c, x, who, e, pages, a))
                break
        cells[a.id] = S.resolve_cell(a, options)
    st = {k: sum(1 for v in cells.values() if v["status"] == k) for k in (*S.STATUSES, "disputed")}
    c._emit("object_filled", object=e["id"], name=e["name"], pages=sum(1 for u in urls if pages.get(u, {}).get("text")),
            urls=len(urls), cells=live_cells(cells), **{f"n_{k}": v for k, v in st.items()})
    return {"cells": cells, "urls": urls, "website": e.get("website", "")}


def _home(site: str) -> str:
    s = site.strip()
    return s if s.startswith(("http://", "https://")) else "https://" + s


def verify_option(c: Council, x: S.Cell, who: str, e: dict[str, Any], pages: dict[str, dict[str, Any]],
                  attr: S.Attribute | None = None) -> dict[str, Any]:
    """Вариант ячейки: ищем его цитату на указанной странице, а если ссылки нет или там не нашлось — на других
    скачанных страницах объекта (модель могла перепутать адрес). Цитата засчитывается, только если она опора значения:
    не обрывок в пару слов, а у чисел и дат — то же число или год в самой цитате."""
    o = {"value": x.value, "unit": x.unit, "as_of": x.as_of, "url": x.url, "quote": x.quote, "note": x.note, "by": who,
         "found": False, "kind": ""}
    if x.quote and attr is not None and not S.quote_supports(attr, x.value, x.unit, x.quote):
        o["weak"] = True  # цитата не подтверждает само значение — ищем её, но не засчитываем
    if x.quote and not o.get("weak"):
        order = ([x.url] if x.url in pages else []) + [u for u in pages if u != x.url]
        for u in order:
            t = pages.get(u, {}).get("text") or ""
            pos = S.find_quote(t, x.quote)
            if pos >= 0:
                o.update(found=True, url=u, kind=S.source_kind(u, e.get("website", "")), context=S.context_at(t, pos),
                         fetched=pages[u].get("fetched", ""))
                break
    if not o["found"] and x.url:
        o["kind"] = S.source_kind(x.url, e.get("website", ""))
    return o


async def resolve_disputes(c: Council, frame: S.SelectionFrame, attrs: list[S.Attribute], objs: list[dict[str, Any]],
                           rows: dict[str, dict[str, Any]], fillers: list[MemberConfig]) -> None:
    """Совет решает только спорные ячейки: каждый судья выбирает вариант по цитатам; большинство, при равенстве —
    председатель. Выбранный вариант с найденной цитатой — подтверждён, без неё — «не подтверждено»."""
    judges = pick_judges(c, fillers)
    sc = c.cfg.selection
    by_id = {e["id"]: e for e in objs}
    work = []
    for oid, row in rows.items():
        ds = [(a, row["cells"][a.id]["options"]) for a in attrs if row["cells"].get(a.id, {}).get("status") == "disputed"
              and not row["cells"][a.id].get("neutral")]
        if ds:
            work.append((oid, ds))
    n = sum(len(ds) for _, ds in work)
    c._emit("stage", stage="dispute", title=f"Разбор спорного: {n} ячеек у {len(work)} {_obj_word(len(work))}; "
                                            f"решают {', '.join(m.name for m in judges)}")
    chair = c.cfg.chair

    async def batch(part: list[tuple[str, list[tuple[S.Attribute, list[dict[str, Any]]]]]]) -> None:
        """Споры нескольких объектов — одним запросом к каждому судье (раньше — по запросу на объект)."""
        votes: dict[str, dict[str, dict[str, tuple[str, str]]]] = {}
        # сначала столько судей, сколько нужно для большинства; согласны — остальные не нужны (их голос ничего не
        # изменит); остальных спрашиваем только о ячейках, где первые разошлись
        need = len(judges) // 2 + 1 if sc.judges_on_demand and len(judges) > 2 else len(judges)
        await ask(judges[:need], part, votes)
        if need < len(judges):
            open_part = []
            for oid, ds in part:
                left = []
                for a, opts in ds:
                    ch = [x[0] for x in (votes.get(oid, {}).get(a.id) or {}).values()]
                    if len(ch) < need or len(set(ch)) > 1:
                        left.append((a, opts))
                if left:
                    open_part.append((oid, left))
            if open_part:
                await ask(judges[need:], open_part, votes)
        for oid, ds in part:
            await one(oid, ds, votes.get(oid) or {})

    async def ask(who: list[MemberConfig], part: list[tuple[str, list[tuple[S.Attribute, list[dict[str, Any]]]]]],
                  votes: dict[str, dict[str, dict[str, tuple[str, str]]]]) -> None:
        prompt = S.disputes_prompt(frame, [(by_id[oid], ds) for oid, ds in part])
        jobs = {m.name: c._ask(m, "dispute", prompt, S.Rulings, meta={**META, "objects": [oid for oid, _ in part]})
                for m in who}
        got = await asyncio.gather(*jobs.values(), return_exceptions=True)
        for name, r in zip(jobs, got):
            if isinstance(r, (BudgetExceeded, OutOfCredits)):
                raise r
            if isinstance(r, BaseException):
                if not _soft(r):
                    raise r
                c.stats.setdefault(name, MemberStats()).failures.append(f"dispute: {r}")
                continue
            for it in r.items:
                key = it.key.strip()
                oid, _, ak = key.partition(":") if ":" in key else (part[0][0] if len(part) == 1 else "", "", key)
                ds = next((d for o, d in part if o == oid.strip()), None)
                if ds is None:
                    continue
                a = S.match_attr(ak.strip(), [x for x, _ in ds])
                if a:
                    votes.setdefault(oid.strip(), {}).setdefault(a.id, {})[name] = (_choice(it.choice), it.reason)
        for oid, ds in part:
            await one(oid, ds, votes.get(oid) or {})

    async def one(oid: str, ds: list[tuple[S.Attribute, list[dict[str, Any]]]],
                  votes: dict[str, dict[str, tuple[str, str]]]) -> None:
        for a, opts in ds:
            v = votes.get(a.id) or {}
            tally: dict[str, int] = {}
            for ch, _ in v.values():
                tally[ch] = tally.get(ch, 0) + 1
            best = max(tally.values(), default=0)
            top = [k for k, t in tally.items() if t == best]
            choice = (v.get(chair, ("",))[0] if len(top) > 1 and v.get(chair, ("",))[0] in top else
                      (top[0] if top else "none"))
            idx = ord(choice) - 97 if len(choice) == 1 else -1
            cell: dict[str, Any]
            if 0 <= idx < len(opts):
                o = opts[idx]
                cell = {"status": (o.get("kind") or "secondary") if o.get("found") else "unverified",
                        "value": o["value"], "unit": o.get("unit", ""), "as_of": o.get("as_of", ""),
                        "url": o.get("url", ""), "quote": o.get("quote", ""), "context": o.get("context", ""),
                        "options": opts}
            else:  # ни один вариант не подтверждён доказательствами — значение неизвестно
                cell = {"status": "none", "value": "", "options": opts}
            cell.update(ruled=True, votes={k: {"choice": x[0], "reason": x[1]} for k, x in v.items()})
            rows[oid]["cells"][a.id] = cell
        c._emit("object_ruled", object=oid, cells=live_cells({a.id: rows[oid]["cells"][a.id] for a, _ in ds}))

    size = 6  # объектов в одном запросе к судье
    res = await asyncio.gather(*(batch(work[i:i + size]) for i in range(0, len(work), size)), return_exceptions=True)
    for r in res:
        if isinstance(r, BaseException):
            raise r
    c._emit("disputes_done", cells=n)


def neutral_disputes(attrs: list[S.Attribute], rows: dict[str, dict[str, Any]], top_n: int,
                     use_trust: bool = True) -> list[tuple[str, str]]:
    """Спорные ячейки, от которых выбор не зависит: при любом из спорных значений (и без значения) первая группа —
    те же объекты, а лидер тот же (если первая группа — все объекты, то и весь порядок тот же). Такие ячейки совет не
    судит: в таблице — оба значения с пометкой «спорно, на выбор не влияет». Отмечает их и возвращает (объект, признак)."""
    # объекты без единого значения в ранг не идут (их уберут перед рангом) — и здесь не считаются
    table = {oid: row["cells"] for oid, row in rows.items()
             if any(cell.get("status") not in (None, "none") for cell in row["cells"].values())}
    n = len(table)
    k = min(top_n or n, n)

    def outcome(tb: dict[str, dict[str, dict[str, Any]]]) -> tuple[Any, ...]:
        order = [r["object"] for r in S.ranking(attrs, tb, use_trust=use_trust)]
        return tuple(order) if k >= n else (frozenset(order[:k]), order[0] if order else None)

    base = outcome(table)
    out = []
    by_id = {a.id: a for a in attrs}
    for oid, row in rows.items():
        if oid not in table:
            continue
        for aid, cell in list(row["cells"].items()):
            a = by_id.get(aid)
            if a is None or cell.get("status") != "disputed" or not a.scorable:
                continue
            opts = [o for o in cell.get("options") or [] if (o.get("value") or "").strip()]
            same = True
            for o in opts:
                alt = {**table[oid], aid: {"status": (o.get("kind") or "secondary") if o.get("found") else "unverified",
                                           "value": o["value"], "unit": o.get("unit", "")}}
                if outcome({**table, oid: alt}) != base:
                    same = False
                    break
            if same and opts:
                vals = list(dict.fromkeys(f"{o['value']}{(' ' + o['unit']) if o.get('unit') and o['unit'] not in o['value'] else ''}"
                                          for o in opts))
                cell.update(neutral=True, value=" / ".join(vals)[:200],
                            note="спорно, на выбор не влияет: при любом значении первая группа и лидер те же")
                out.append((oid, aid))
    return out


def _choice(raw: str) -> str:
    """Выбор судьи: буква варианта («a», «(b)», «Option C», «вариант c») или «none»."""
    t = (raw or "").strip().lower()
    if not t or re.match(r"^\W*(none|no option|нет|ни один|neither)", t):
        return "none"
    m = re.match(r"^\W*(?:option|вариант)?\s*\(?([a-z])\)?(?![a-z])", t)
    return m.group(1) if m else "none"


def live_cells(cells: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Ячейки для живой таблицы на сайте: статус, значение, единица, цитата (коротко)."""
    return {aid: {"status": c.get("status", "none"), "value": str(c.get("value") or "")[:120],
                  "unit": str(c.get("unit") or "")[:40], "quote": str(c.get("quote") or "")[:200],
                  "ruled": bool(c.get("ruled"))} for aid, c in cells.items()}


def sources_used(c: Council, table: dict[str, dict[str, Any]], rows: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Источники таблицы: адрес, когда скачан, открылся ли, уровень, номер копии (sha) и сколько ячеек на нём."""
    count: dict[str, int] = {}
    for row in table.values():
        for cell in row.values():
            if cell.get("url") and cell.get("status") in ("document", "official", "secondary"):
                count[cell["url"]] = count.get(cell["url"], 0) + 1
    urls = list(dict.fromkeys(u for r in rows.values() for u in r.get("urls") or []))
    out = []
    for u in urls:
        m = c.page_meta.get(u, {})
        out.append({"url": u, "fetched": m.get("fetched", ""), "status": m.get("status", ""), "sha": m.get("sha", ""),
                    "kind": S.source_kind(u), "cells": count.get(u, 0), "copy": S.sha(u) if m.get("sha") else ""})
    return out


def cell_stats(table: dict[str, dict[str, Any]]) -> dict[str, int]:
    out = {k: 0 for k in (*S.STATUSES, "disputed")}
    ruled = 0
    for row in table.values():
        for cell in row.values():
            out[cell.get("status", "none")] = out.get(cell.get("status", "none"), 0) + 1
            ruled += bool(cell.get("ruled"))
    out["ruled"] = ruled
    out["total"] = sum(v for k, v in out.items() if k != "ruled")
    return out


def rerank(sel: dict[str, Any], weights: dict[str, float] | None = None, use_trust: bool | None = None) -> dict[str, Any]:
    """Пересчёт готового отбора с другими весами (ползунки в отчёте) — без моделей и без денег."""
    attrs = [S.Attribute.model_validate(a) for a in sel["attributes"]]
    if weights:
        attrs = [a.model_copy(update={"weight": max(0.0, min(10.0, float(weights.get(a.id, a.weight))))}) for a in attrs]
    trust = sel.get("settings", {}).get("use_trust", True) if use_trust is None else use_trust
    names = {o["id"]: o["name"] for o in sel["objects"]}
    top_n = sel.get("top_n") or len(sel["objects"])
    rank = S.ranking(attrs, sel["table"], use_trust=trust)
    # допуск — заново при каждой смене весов: обязательное условие не превращается в вес (аудит 13.12, S17)
    elig = S.eligibility(attrs, sel["table"], sel["objects"]) if sel.get("condition_rules", True) else {}
    return {"ranking": rank, "eligibility": elig, "winner": S.table_winner(rank, elig),
            "first_group": S.first_group(rank, elig, top_n),
            "sensitivity": S.sensitivity(attrs, sel["table"], names, use_trust=trust),
            "voi": S.value_of_information(attrs, sel["table"], names, top_n, use_trust=trust), "names": names,
            "origin": {o["id"]: t for o in sel["objects"]
                       if (t := " · ".join(x for x in (S.origin_label(o), S.agree_label(o)) if x))},
            "weights": {a.id: a.weight for a in attrs}}



# ------------------------------------------------------------------------------------------------ досье

def dossier_member(c: Council) -> MemberConfig:
    """Кто собирает досье: модель из настроек (с поиском OpenRouter, если своего нет) или модель поиска."""
    sc = c.cfg.selection
    if not sc.dossier_model:
        return searcher(c)
    c.stats.setdefault(FACT_CHECKER, MemberStats())
    fc = c.cfg.fact_check
    return MemberConfig(name=FACT_CHECKER, model=sc.dossier_model, max_tokens=max(fc.max_tokens, 8000),
                        temperature=0.1, reasoning_effort="none")


# общие слова названий: по ним одна компания «узнавала» другую — «Alpha Pharmaceuticals» и «Beta Pharmaceuticals»
# (аудит 13.12, S06). Формы собственности и отраслевые слова снимают S.LEGAL*, здесь — остальные частые
NAME_GENERIC = re.compile(
    r"\b(labs?|laborator(?:y|ies)|capsules?|foods?|trading|traders?|chemicals?|medical|medicines?|life|naturals?|"
    r"nutraceuticals?|cosmetics?|enterprises?|global|solutions?|systems?|contract|specialty|speciality|plant|"
    r"factory|partners?|services?|supply|supplies|import|export|china|asia|europe|usa|new|first|best|"
    r"производство|производитель|торговый|дом|технологии|фарм|фарма|лаборатория|снабжение)\b")


def _name_words(n: str) -> list[str]:
    """Различительные слова одного названия: без форм собственности, отраслевых и общих слов. Ничего не осталось
    (название целиком из общих слов) — самое длинное слово, как раньше."""
    t = S.plain(n).translate(S._T2S)
    t = re.sub(r"[^\w\s]", " ", t)
    raw = [w for w in t.split() if w]
    t = S.LEGAL_ZH.sub(" ", t)
    for rx in (S.LEGAL, S.LEGAL_RU, S.LEGAL_INTL, NAME_GENERIC):
        t = rx.sub(" ", t)
    words = [w for w in t.split() if len(w) >= (2 if S.CJK.search(w) else 3)]
    if not words and raw:
        w = max(raw, key=len)
        words = [w] if len(w) >= 3 else []
    return list(dict.fromkeys(words))


def _name_tokens(e: dict[str, Any]) -> list[list[str]]:
    """Наборы различительных слов по каждому названию компании (основное, другие написания)."""
    out: list[list[str]] = []
    for n in [e.get("name") or "", *(e.get("names") or [])]:
        w = _name_words(n)
        if w and w not in out:
            out.append(w)
    return out


def _has_word(word: str, text: str) -> bool:
    if S.CJK.search(word):
        return word in text
    return re.search(rf"(?<![\w-]){re.escape(word)}(?![\w-])", text) is not None


def _mentions(text: str, e: dict[str, Any]) -> bool:
    """В тексте названа именно эта компания: для какого-то её названия есть все различительные слова (из трёх и
    более — хотя бы два). Одно общее слово («pharmaceuticals», «steel») — не совпадение."""
    t = S.plain(text)
    for words in _name_tokens(e):
        need = len(words) if len(words) <= 2 else 2
        if sum(_has_word(w, t) for w in words) >= need:
            return True
    return False


# страница самой компании прямо пишет, что она не производитель (аудит 13.12, S07: модель записала «своё
# производство», а на странице — «мы не производим, только перепродаём»). Проверяется, только если в задаче нужна
# собственная фабрика или производство
DENIES_PRODUCTION = re.compile(
    r"\b(?:we|it|company)\s+(?:do|does)\s+not\s+(?:manufactur|produc|make)\w*|\bno\s+(?:own\s+)?(?:factory|"
    r"production\s+(?:facility|site|plant))\b(?![\s-]*(?:minimum|direct|outlet|price))|\b(?:only|just|solely)\s+an?\s+(?:reseller|distributor|trader|"
    r"trading\s+company|agent)\b|\bnot\s+an?\s+manufacturer\b|не\s+(?:является|являемся)\s+производител\w*|"
    r"\b(?:мы|компания)\s+не\s+(?:производим|производит|изготавливаем|изготавливает)\b"
    r"(?!\s+(?:отход|выброс|шум|вред|загрязн))|собственного\s+производства\s+"
    r"(?:нет|не\s+имеем)|\bтолько\s+(?:перепрода\w*|дистрибьют\w*|дилер\w*)|我们不生产|没有工厂|仅为贸易|纯贸易")
NEEDS_PRODUCTION = re.compile(r"производ|фабрик|завод|изготов|manufactur|factory|producer|production|工厂|生产", re.I)


def _needs_production(frame: Any) -> bool:
    if frame is None:
        return False
    parts = [*(getattr(frame, "inclusion", None) or []), *(getattr(frame, "exclusion", None) or []),
             getattr(frame, "object_kind", "") or ""]
    parts += [f"{a.name} {a.knockout or ''}" for a in getattr(frame, "attributes", None) or [] if getattr(a, "screen", False)]
    return bool(NEEDS_PRODUCTION.search(" ".join(parts)))


def dossier_price(c: Council) -> float:
    """Примерная цена досье одной компании (для остановки «Кандидаты»): по каталогу цен, иначе — как у Sonar Pro."""
    sc = c.cfg.selection
    m = dossier_member(c).model
    p = c.pricing.get(m)
    b = sc.dossier_batch
    if p is None:
        return 0.014
    ppx = m.startswith("perplexity/")
    inp, out = 1800 + (0 if ppx else b * 5 * 1500), 650 * b
    return round((inp * p.prompt + out * p.completion + p.request + (0 if ppx else b * 5 * 0.004)) / b, 4)


async def check_dossier_links(c: Council, ents: list[dict[str, Any]], frame: Any = None) -> dict[str, int]:
    """Бесплатная проверка «подходит»: ссылки досье открываются и на странице есть название компании. Ни одна не
    открылась или открылась без названия компании — «под вопросом» (ссылки могли быть выдуманы или о другом).
    Страница компании прямо отрицает производство, а оно в задаче обязательно, — тоже «под вопросом»."""
    urls: dict[str, list[str]] = {}
    for e in ents:
        d = e.get("dossier") or {}
        xs = [u for u in [*(d.get("sources") or [])[:2], d.get("website") or e.get("website") or ""] if u]
        urls[e["id"]] = list(dict.fromkeys(xs))[:3]
    allu = [u for xs in urls.values() for u in xs]
    if not allu or not c.link_checker:
        return {"checked": 0, "dead": 0, "no_name": 0}
    pages = await fetch_pages(c, allu, browser=False)
    n = {"checked": 0, "dead": 0, "no_name": 0}
    production = _needs_production(frame)
    for e in ents:
        xs = urls.get(e["id"]) or []
        if not xs:
            continue
        n["checked"] += 1
        opened = [pages.get(u) or {} for u in xs if (pages.get(u) or {}).get("text")]
        if not opened:
            e["link"] = "dead"
            n["dead"] += 1
            continue
        named = [p for p in opened if _mentions(p["text"], e)] if _name_tokens(e) else opened
        if not named:
            e["link"] = "no_name"
            n["no_name"] += 1
            continue
        e["link"] = "ok"
        if production and (d := e.get("dossier") or {}).get("fit") in ("yes", "partly"):
            m = next((m for p in named if (m := DENIES_PRODUCTION.search(S.plain(p["text"])))), None)
            if m:
                e["page_denies"] = m.group(0)[:120]
                n["denied"] = n.get("denied", 0) + 1
    return n


async def collect_dossiers(c: Council, frame: S.SelectionFrame, ents: list[dict[str, Any]]) -> int:
    """Досье пачками по dossier_batch: одна модель с поиском, поиск по каждой компании. Возвращает, сколько собрано."""
    sc = c.cfg.selection
    who = dossier_member(c)
    order = stable(ents)
    batches = [order[k:k + sc.dossier_batch] for k in range(0, len(order), sc.dossier_batch)]
    sem = asyncio.Semaphore(max(2, sc.parallel * 2))
    prog = {"done": 0, "total": len(order)}
    c._emit("progress", stage="dossier", unit="компаний", **prog)

    async def one(b: list[dict[str, Any]]) -> int:
        async with sem:
            try:
                r = await c._ask(who, "dossier", S.dossier_prompt(frame, b), S.Dossiers, meta=bmeta(b),
                                 web_search=True, max_tokens=900 * len(b) + 1500)
            except (BudgetExceeded, OutOfCredits):
                raise
            except (ProviderError, InvalidResponse) as err:
                if not _soft(err):
                    raise
                log.warning("%sдосье не собраны (%d компаний): %s", c._tag, len(b), err)
                return 0
            finally:
                prog["done"] += len(b)
                c._emit("progress", stage="dossier", unit="компаний", **prog)
        got = 0
        for it in r.items:
            e = b[it.n - 1] if 1 <= it.n <= len(b) and (not it.name or _names_same(it.name, b[it.n - 1])) else None
            e = e or (next((x for x in b if _names_same(it.name, x)), None) if it.name else None)
            if e is None:
                bad = b[it.n - 1] if 1 <= it.n <= len(b) else None
                if bad is not None and not bad.get("dossier"):
                    bad["dossier_mismatch"] = it.name  # досье про другую компанию — не берём, кандидат «под вопросом»
                continue
            if e.get("dossier"):
                continue
            d = it.model_dump(exclude={"n"})
            if d["website"] and (not S.site_of(d["website"]) or S.weak_source(d["website"])):
                d["website"] = ""
            e["dossier"] = d
            if d["website"] and not own_site(e):
                e["website"] = d["website"]
            if d["location"] and not e.get("location"):
                e["location"] = d["location"]
            got += 1
        return got

    total = 0
    for r in await asyncio.gather(*(one(b) for b in batches), return_exceptions=True):
        if isinstance(r, BaseException):
            raise r
        total += r
    return total


def dossier_group(e: dict[str, Any]) -> str:
    """«Подходит» — только когда модель так считает И это подтверждено: досье собрано поиском (не по памяти), его
    ссылка открылась и на странице есть название компании, досье не спорит с досье склеенной карточки. Нет источника,
    страница не открылась или про другую компанию — «под вопросом» (аудит 10.12, E05)."""
    d = e.get("dossier") or {}
    fit = d.get("fit") or "unknown"
    if fit == "no" and not e.get("dossier_conflict"):
        # ваш список не выбрасываем; «не подходит» по памяти модели, без источника, — тоже не повод выбросить
        # (аудит 13.12, S08: «подходит» по памяти — под вопросом, значит и «не подходит» по памяти — под вопросом)
        return "maybe" if e.get("seed") or d.get("memory") else "unfit"
    if (fit == "yes" and not d.get("memory") and e.get("link") == "ok" and not e.get("dossier_conflict")
            and not e.get("page_denies")):
        return "fit"
    return "maybe"


def dossier_doubt(e: dict[str, Any]) -> str:
    """Почему «подходит» по мнению модели осталось «под вопросом» — для отчёта."""
    d = e.get("dossier") or {}
    if d.get("fit") not in ("yes", "no") or dossier_group(e) != "maybe":
        return ""
    if e.get("dossier_conflict"):
        return "досье склеенных карточек противоречат друг другу"
    if d.get("fit") == "no":
        return "«не подходит» — по памяти модели, без источника" if d.get("memory") and not e.get("seed") else ""
    if d.get("memory"):
        return "по памяти модели, без поиска"
    if e.get("page_denies"):
        return f"страница компании пишет обратное: «{e['page_denies']}»"
    return {"dead": "ссылки досье не открываются", "no_name": "на открытой странице нет названия компании",
            None: "нет источника, который можно открыть"}.get(e.get("link"), "подтверждение не проверено")


FIT_FULL = 60    # «подходят» в выводе председателя подробно; больше — сначала разбор частями по столько же
FIT_TOTAL = 200  # и коротко — до стольких
PART_LEADERS = 5  # лидеров из каждой части


async def review_fit_parts(c: Council, chair: MemberConfig, frame: S.SelectionFrame, ids: list[str],
                           byid: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Разбор длинного списка «подходят» частями по FIT_FULL с полными досье: председатель называет до PART_LEADERS
    сильнейших в каждой части, в том числе лидеров по разным критериям. Часть не ответила — её компании остаются в
    общем выводе коротко, а число неразобранных видно в охвате."""
    parts = [ids[i:i + FIT_FULL] for i in range(0, len(ids), FIT_FULL)]

    async def one(k: int, part: list[str]) -> list[tuple[str, str]] | None:
        rows = "\n".join(f"{n}. {byid[i]['name']}: {S.dossier_line(byid[i].get('dossier') or {}, 300)}"
                         for n, i in enumerate(part, 1))
        try:
            r = await c._ask(chair, "review_part", S.dossier_part_prompt(frame, rows, k + 1, len(parts), PART_LEADERS),
                             S.PartLeaders, meta={**META, "part": k + 1}, max_tokens=2000)
        except (ProviderError, InvalidResponse) as e:
            if not _soft(e):
                raise
            c.stats.setdefault(chair.name, MemberStats()).failures.append(f"review_part {k + 1}: {e}")
            return None
        return [(part[x.n - 1], x.why[:200]) for x in r.leaders[:PART_LEADERS] if 1 <= x.n <= len(part)]

    c._emit("stage", stage="verdict", title=f"Разбор «подходят» по частям: {len(ids)} компаний, {len(parts)} "
                                            f"{_word(len(parts), 'часть', 'части', 'частей')} по {FIT_FULL}")
    got = await asyncio.gather(*(one(k, p) for k, p in enumerate(parts)))
    leaders: list[str] = []
    why: dict[str, str] = {}
    for r in got:
        for i, w in r or []:
            if i not in why:
                leaders.append(i)
                why[i] = w
    ok = [p for p, r in zip(parts, got) if r is not None]
    return {"parts": len(parts), "reviewed": sum(len(p) for p in ok), "failed": len(parts) - len(ok),
            "leaders": leaders, "why": why}


async def run_dossier(c: Council, question: str, frame: S.SelectionFrame, start: str, entities: list[dict[str, Any]],
                      over: list[dict[str, Any]], cap_c: int, found_meta: dict[str, Any], *, followup_of: str,
                      started: str, t0: float) -> SessionResult:
    sc = c.cfg.selection
    chair = c.cfg.member(c.cfg.chair)
    attrs = frame.attributes
    from .. import registry as R
    market = R.market_of(question)
    known = registry_sites(c, market, entities, "sites:dossier", "discover")  # сайт уже известен — досье ищет точнее
    if known:
        log.info("%sотбор: сайты %d кандидатов взяты из реестра рынка", c._tag, known)
    R.history(c.cfg.runs_dir, market, entities, getattr(c, "session_id", "") or "")
    who = dossier_member(c)
    c._emit("stage", stage="dossier", title=f"Досье: {len(entities)} {_obj_word(len(entities))}, поиск в интернете по "
                                            f"каждой компании ({model_title(who.model)})")
    got = await collect_dossiers(c, frame, entities)
    mismatch = sum(1 for e in entities if not e.get("dossier") and e.get("dossier_mismatch"))
    for e in entities:
        if not e.get("dossier"):
            e["dossier"] = {"fit": "unknown", "sources": [],
                            "reason": (f"модель вернула досье другой компании («{e['dossier_mismatch']}»)"
                                       if e.get("dossier_mismatch") else "досье не собрано: поиск не ответил")}
    entities, n_site = S.merge_by_site(entities)  # одна компания под разными названиями — один сайт
    if n_site:
        log.info("%sотбор: по общему сайту склеено %d карточек", c._tag, n_site)
    for e in entities:
        e.setdefault("dossier", {"fit": "unknown", "reason": "досье не собрано", "sources": []})
    fit0 = [e for e in entities if (e.get("dossier") or {}).get("fit") == "yes"]
    links = await check_dossier_links(c, fit0, frame)
    if links["dead"]:
        c._emit("warning", stage="dossier", member="",
                text=f"досье: у {links['dead']} компаний с «подходит» ни одна ссылка не открылась — «под вопросом»")
    if links.get("denied"):
        c._emit("warning", stage="dossier", member="",
                text=f"досье: у {links['denied']} компаний с «подходит» страница самой компании пишет, что она не "
                     "производитель — «под вопросом»")
    groups: dict[str, list[str]] = {"fit": [], "maybe": [], "unfit": []}
    status_of = {"fit": "fit", "maybe": "unknown", "unfit": "unfit"}
    for e in sorted(entities, key=lambda e: (-evidence(e), e["name"].lower())):
        g = dossier_group(e)
        groups[g].append(e["id"])
        d = e["dossier"]
        e["status"] = "likely" if g == "maybe" and d.get("fit") in ("yes", "partly") else status_of[g]
        why = dossier_doubt(e)
        e["reason"] = (d.get("reason") or "") + (f" (под вопросом: {why})" if why else "")
    if start != "check":
        n_reg = R.update(c.cfg.runs_dir, market, _task_keys(question), getattr(c, "session_id", "") or "", entities)
        log.info("%sреестр рынка «%s»: обновлено %d компаний", c._tag, market, n_reg)
    mem = sum(1 for e in entities if (e.get("dossier") or {}).get("memory"))
    with_src = sum(1 for e in entities if (e.get("dossier") or {}).get("sources") or (e.get("dossier") or {}).get("website"))
    # раздельно: сколько получили досье, у скольких есть источник, сколько страниц открылось с названием компании,
    # сколько «подходит» подтверждено (аудит 10.12, E05: «проверено 3» при нуле источников)
    stats = {"total": len(entities), "searched": got - mem if got >= mem else got, "memory": mem,
             "with_sources": with_src, "mismatch": mismatch,
             "opened": sum(1 for e in entities if e.get("link") == "ok"),
             "fit": len(groups["fit"]), "maybe": len(groups["maybe"]), "unfit": len(groups["unfit"]), **links}
    log.info("%sотбор по досье: собрано %d из %d; подходят %d, под вопросом %d, нет %d", c._tag, got, len(entities),
             stats["fit"], stats["maybe"], stats["unfit"])
    pending = [{"id": e["id"], "name": e["name"], "website": e.get("website") or "",
                "reason": f"не проверялся: за пределом «Кандидатов всего» ({cap_c})"} for e in over]
    keep = [e for e in entities if e["id"] in set(groups["fit"]) | set(groups["maybe"]) | set(groups["unfit"])]
    sel = {"method": "dossier", "frame": frame.model_dump(), "start": start, "attributes": [a.model_dump() for a in attrs],
           "objects": keep, "groups": groups, "table": {}, "ranking": [], "top_n": 0, "sensitivity": [], "voi": [],
           "excluded": [{"id": e["id"], "name": e["name"], "reason": e.get("reason") or ""}
                        for e in keep if e["id"] in groups["unfit"]],
           "unchecked": [], "pending": pending, "experts": [], "candidates": len(entities), "discovery": found_meta,
           "fillers": [], "sources": [], "stats": {}, "dossier_stats": stats, "dossier_model": who.model,
           "settings": sc.model_dump()}
    c._emit("dossiers", groups={k: len(v) for k, v in groups.items()}, stats=stats)
    c._emit("stage", stage="verdict", title="Вывод председателя по списку")
    byid = {e["id"]: e for e in keep}

    def strength(i: str) -> tuple:
        e = byid[i]
        d = e.get("dossier") or {}
        return (not e.get("seed"), e.get("link") != "ok", -len(d.get("sources") or []), d.get("memory", False))

    def lines(ids: list[str], full: int, total: int) -> str:
        """Председатель видит всех: первые full — подробно, следующие до total — коротко, порядок — по силе
        подтверждения, а не по алфавиту (аудит 13.12, S09: 61-й «подходит» с лучшей мощностью не попадал в вывод)."""
        out = [f"- {byid[i]['name']}: {S.dossier_line(byid[i].get('dossier') or {}, 300 if k < full else 140)}"
               for k, i in enumerate(ids[:total])]
        if len(ids) > total:
            out.append(f"- … and {len(ids) - total} more (not shown here for size; the user sees them in the full list)")
        return "\n".join(out)
    fit_ids = sorted(groups["fit"], key=strength)
    # длинный список «подходят» — сначала по частям с полными досье, лидеры частей — первыми в общем выводе: никто
    # не теряется из-за размера запроса, у всех частей одни критерии (аудит 13.12, S09)
    review = await review_fit_parts(c, chair, frame, fit_ids, byid) if len(fit_ids) > FIT_FULL else {}
    lead = [i for i in review.get("leaders") or [] if i in byid]
    order = lead + [i for i in fit_ids if i not in set(lead)]
    note = ""
    if review:
        note = (f" All {review['reviewed']} of {len(fit_ids)} fit companies were compared in {review['parts']} parts with "
                f"full dossiers; the {len(lead)} leaders of the parts come first below (others are listed briefly).")
    sel["review"] = {"fit": len(fit_ids), "parts": review.get("parts", 0), "reviewed": review.get("reviewed", 0),
                     "failed_parts": review.get("failed", 0), "leaders": lead,
                     "why": review.get("why") or {}, "shown_full": min(len(order), max(FIT_FULL, len(lead))),
                     "shown": min(len(order), FIT_TOTAL)}
    conclusion = None
    try:
        conclusion = await c._ask(
            chair, "conclusion",
            S.dossier_conclusion_prompt(frame, lines(order, max(FIT_FULL, len(lead)), FIT_TOTAL),
                                        lines(sorted(groups["maybe"], key=strength), 30, 80),
                                        f"Found {len(entities)} candidates: fit {stats['fit']}, unclear {stats['maybe']}, "
                                        f"do not fit {stats['unfit']}.{note}", c.cfg.answer_size == "brief"),
            S.Conclusion, meta=META, max_tokens=6000)
    except (ProviderError, InvalidResponse) as e:
        if not _soft(e):
            raise
        c.stats.setdefault(chair.name, MemberStats()).failures.append(f"verdict: {e}")
        c._emit("member_failed", stage="verdict", member=chair.name, error=str(e))
    verdict = Verdict(winner="", final_answer=S.dossier_report_md(sel, conclusion),
                      why=(conclusion.summary if conclusion else
                           f"Подходят {stats['fit']}, под вопросом {stats['maybe']}, не подходят {stats['unfit']}."),
                      risks=conclusion.risks if conclusion else [])
    sel["conclusion"] = conclusion.model_dump() if conclusion else None
    c._emit("verdict", verdict=verdict, ideas=[])
    return SessionResult(
        question=question, refined_question=frame.refined_question or question, criteria=[a.name for a in attrs],
        mode="selection", authors={}, initial_proposals={}, proposals={}, critiques={}, ballots={}, tally=[],
        verdict=verdict, stats=c.stats, transcript=c.transcript, started_at=started,
        duration_s=round(time.monotonic() - t0, 1), attachments=[a.meta() for a in c.attachments],
        image_notes=dict(c.image_notes), image_notes_by=c.image_notes_by, followup_of=followup_of,
        thread=c.history, chair_proposed=False, requirements=c.requirements, selection=sel,
        user_conditions=list(c.user_conditions))
