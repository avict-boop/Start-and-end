"""Анонимизация, разбор JSON из ответов и подсчёт голосов."""
from __future__ import annotations

import json
from typing import Any
import random
import re
import string
from dataclasses import dataclass
from statistics import mean

from .schemas import CritiqueSet

# strict=False: модели часто ставят обычные переводы строк внутри длинных строк — это не ошибка по смыслу.
_decoder = json.JSONDecoder(strict=False)
_TRAILING_COMMA = re.compile(r",(\s*[}\]])")


def _first_object(chunk: str) -> dict | None:
    """Самый большой JSON-объект верхнего уровня в тексте. Не первый: модель с поиском пишет текст между шагами
    и может сначала выдать маленький черновой объект, а полный ответ — после (12.11 у kimi так в варианты попал
    черновик из одной фразы вместо готового ответа)."""
    best: tuple[int, dict] | None = None
    pos = 0
    while True:
        m = re.compile(r"\{").search(chunk, pos)
        if m is None:
            break
        try:
            obj, end = _decoder.raw_decode(chunk, m.start())
        except json.JSONDecodeError:
            pos = m.start() + 1
            continue
        if isinstance(obj, dict):
            if best is None or end - m.start() > best[0]:
                best = (end - m.start(), obj)
            pos = end  # вложенные объекты этого объекта не рассматриваем отдельно
        else:
            pos = m.start() + 1
    return best[1] if best else None


def extract_json(text: str) -> dict:
    """Достаёт первый JSON-объект из ответа модели.

    Терпимо к типичным вольностям моделей: ```json```-обёртка, текст до и после,
    переводы строк внутри строк, лишняя запятая перед } или ].
    """
    fence = re.search(r"```(?:json|JSON)?\s*(\{.*\})\s*```", text, re.S)
    candidates = [fence.group(1)] if fence else []
    candidates.append(text)
    for chunk in candidates:
        for variant in (chunk, _TRAILING_COMMA.sub(r"\1", chunk)):
            obj = _first_object(variant)
            if obj is not None:
                return obj
    if text.count("{") > text.count("}"):
        raise ValueError("JSON-объект оборван (похоже, ответ обрезан по лимиту токенов)")
    raise ValueError("в ответе не найден корректный JSON-объект")


def assign_labels(names: list[str], rng: random.Random) -> dict[str, str]:
    """Перемешивает авторов и выдаёт им метки A, B, C… Возвращает label -> author."""
    shuffled = names[:]
    rng.shuffle(shuffled)
    return {string.ascii_uppercase[i]: name for i, name in enumerate(shuffled)}


def normalize_label(raw: str) -> str:
    s = str(raw).strip().upper()
    s = re.sub(r"^(PROPOSAL|OPTION|ВАРИАНТ|ПРЕДЛОЖЕНИЕ)\s*", "", s)
    return s.strip(" .:()[]\"'")


class Ranking(list):
    """Порядок бюллетеня. tied_from — с этой позиции варианты делят последнее место: голосующий их не назвал
    (неполный рейтинг, аудит B-01 — раньше такой голос отклонялся целиком и оплачивался заново)."""

    def __init__(self, items: Any = (), tied_from: int | None = None) -> None:
        super().__init__(items)
        self.tied_from = tied_from


def as_ranking(ranking: list[str], unranked: list[str] | None = None) -> list[str]:
    """Бюллетень для подсчёта: неназванные варианты (unranked) — в конце, на общем последнем месте."""
    if not unranked:
        return ranking
    head = [l for l in ranking if l not in unranked]
    return Ranking(head + [l for l in unranked if l not in head], tied_from=len(head))


def _pos(r: list[str]) -> dict[str, int]:
    """Место каждого варианта в бюллетене (неназванные — одно общее место)."""
    t = getattr(r, "tied_from", None)
    return {l: (i if t is None or i < t else t) for i, l in enumerate(r)}


def normalize_ranking(ranking: list[str], expected: list[str], *, partial: bool = False) -> list[str]:
    """Ранжирование по меткам. partial — неполный рейтинг принимается (хотя бы один вариант назван): неназванные
    делят последнее место (Ranking.tied_from)."""
    out: list[str] = []
    for r in ranking:
        label = normalize_label(r)
        if label in expected and label not in out:
            out.append(label)
    missing = [l for l in expected if l not in out]
    if missing and partial and out:
        return Ranking(out + missing, tied_from=len(out))
    if missing:
        raise ValueError(f"в ранжировании нет вариантов {missing}; нужно ранжировать ровно {expected}")
    return out


def unranked_of(r: list[str]) -> list[str]:
    t = getattr(r, "tied_from", None)
    return list(r[t:]) if t is not None else []


def _crit_key(name: str) -> str:
    return " ".join(re.sub(r"[^\w]+", " ", str(name).casefold().replace("ё", "е")).split())


def normalize_critique(cs: CritiqueSet, expected: list[str], criteria: list[str]) -> CritiqueSet:
    """Проверяет, что оценены все нужные варианты по всем критериям, и приводит ключи к эталону."""
    by_label = {}
    for review in cs.reviews:
        label = normalize_label(review.label)
        if label not in expected:
            continue
        # ключ — только по названию критерия (регистр, «ё», знаки и пробелы не важны). Сопоставление по порядку
        # убрано: переведённые «Риск, Стоимость» молча становились «Cost, Risk» наоборот (аудит 13.12, №12) —
        # пусть модель повторит ответ с точными названиями
        keyed = {_crit_key(k): k for k in review.scores}
        fixed: dict[str, float] = {}
        for crit in criteria:
            k = keyed.get(_crit_key(crit))
            if k is None:
                raise ValueError(f"для варианта {label} нет оценки по критерию '{crit}'; ключи \"scores\" — ровно "
                                 f"названия критериев без перевода: {', '.join(repr(c) for c in criteria)}")
            fixed[crit] = review.scores[k]
        by_label[label] = review.model_copy(update={"label": label, "scores": fixed})
    missing = [l for l in expected if l not in by_label]
    if missing:
        raise ValueError(f"нет отзывов на варианты {missing}; нужно оценить ровно {expected}")
    # шкала 0–100 вместо 1–10 (аудит, B-02): весь отзыв в 0…100 и хоть одна оценка больше 10 — пересчёт ÷10
    # с пометкой, а не отказ после трёх оплаченных попыток
    allv = [v for l in expected for v in by_label[l].scores.values()]
    note = ""
    if allv and any(v > 10 for v in allv) and all(0 <= v <= 100 for v in allv):
        note = "оценки даны по шкале 0–100 — пересчитаны в 1–10 (÷10)"
        for l in expected:
            rv = by_label[l]
            by_label[l] = rv.model_copy(update={"scores": {k: min(10.0, max(1.0, round(v / 10, 1)))
                                                           for k, v in rv.scores.items()}})
    for l in expected:
        for crit, v in by_label[l].scores.items():
            if not 1 <= v <= 10:
                raise ValueError(f"оценка {v} по '{crit}' для {l} вне диапазона 1-10")
    return CritiqueSet(reviews=[by_label[l] for l in expected], scale_note=note)


def scale_warnings(critiques: dict[str, CritiqueSet]) -> list[tuple[str, str]]:
    """(участник, текст) — у кого оценки пересчитаны из другой шкалы."""
    return [(name, cs.scale_note) for name, cs in critiques.items() if getattr(cs, "scale_note", "")]


@dataclass
class TallyRow:
    label: str
    borda: float  # 0..1, среднее по бюллетеням
    avg_score: float | None  # средняя оценка в критике 1..10
    first_places: int
    ballots: int
    pairwise: float = 0.0  # попарные сравнения (Копленд): побед минус поражений над другими вариантами
    tie_break: str = ""    # чем решена ничья по Шульце с вариантом ниже: borda | pairwise | label
    schulze: int = 0       # скольких соперников вариант побеждает по методу Шульце (сильнейшие пути)


EPS = 1e-9


def pairwise_scores(candidates: list[str], ballots: dict[str, list[str]]) -> dict[str, float]:
    """Счёт Копленда по бюллетеням: для каждой пары X, Y — кто выше в большинстве бюллетеней, где есть оба.

    Победа = +1, поражение = −1, равенство = 0. Бюллетени неполные (без своего варианта),
    поэтому пара сравнивается только там, где встречаются оба варианта.
    """
    pos = [_pos(r) for r in ballots.values()]
    score = {c: 0.0 for c in candidates}
    for i, x in enumerate(candidates):
        for y in candidates[i + 1:]:
            x_up = sum(1 for p in pos if x in p and y in p and p[x] < p[y])
            y_up = sum(1 for p in pos if x in p and y in p and p[y] < p[x])
            if x_up > y_up:
                score[x] += 1
                score[y] -= 1
            elif y_up > x_up:
                score[y] += 1
                score[x] -= 1
    return score


def pairwise_matrix(candidates: list[str], ballots: dict[str, list[str]]) -> dict[tuple[str, str], int]:
    """d[X, Y] — в скольких бюллетенях X стоит выше Y (учитываются только бюллетени, где есть оба)."""
    pos = [_pos(r) for r in ballots.values()]
    return {(x, y): sum(1 for p in pos if x in p and y in p and p[x] < p[y])
            for x in candidates for y in candidates if x != y}


def schulze_wins(candidates: list[str], ballots: dict[str, list[str]]) -> dict[str, int]:
    """Метод Шульце: для каждого варианта — скольких соперников он побеждает.

    Сила прямой победы X над Y — d[X,Y], если d[X,Y] > d[Y,X], иначе 0. Сила пути — его самое слабое звено,
    p[X,Y] — сильнейший путь из X в Y. X выше Y, если p[X,Y] > p[Y,X]. Это отношение транзитивно,
    поэтому число побеждённых соперников задаёт порядок. Метод выбирает победителя Кондорсе, если он есть
    (вариант, который выигрывает у каждого один на один), и устойчив к похожим вариантам («клонам»).
    """
    d = pairwise_matrix(candidates, ballots)
    p = {(x, y): (d[x, y] if d[x, y] > d[y, x] else 0) for x in candidates for y in candidates if x != y}
    for k in candidates:
        for i in candidates:
            if i == k:
                continue
            for j in candidates:
                if j in (i, k):
                    continue
                p[i, j] = max(p[i, j], min(p[i, k], p[k, j]))
    return {x: sum(1 for y in candidates if y != x and p[x, y] > p[y, x]) for x in candidates}


def tally(
    candidates: list[str],
    ballots: dict[str, list[str]],
    critiques: dict[str, CritiqueSet],
) -> list[TallyRow]:
    """Итоги голосования.

    Порядок: метод Шульце (кто выигрывает в прямых сравнениях); при равенстве — нормированный балл Борда
    (1-е место в бюллетене = 1, последнее = 0, среднее по бюллетеням; нормировка нужна, потому что участник
    не голосует за себя и бюллетени разной длины), затем попарный счёт Копленда, затем метка (метки случайны —
    это жребий). Средняя оценка критики в порядке не участвует: она дана версиям до последней доработки.
    """
    points: dict[str, list[float]] = {c: [] for c in candidates}
    firsts = {c: 0 for c in candidates}
    for ranking in ballots.values():
        n = len(ranking)
        t = getattr(ranking, "tied_from", None)
        for i, label in enumerate(ranking):
            if label in points:
                # неназванные делят последнее место: средний балл оставшихся мест
                at = i if t is None or i < t else (t + n - 1) / 2
                points[label].append(1.0 if n == 1 else (n - 1 - at) / (n - 1))
        if ranking and ranking[0] in firsts:
            firsts[ranking[0]] += 1

    scores: dict[str, list[float]] = {c: [] for c in candidates}
    for cs in critiques.values():
        for r in cs.reviews:
            if r.label in scores and r.scores:
                scores[r.label].append(mean(r.scores.values()))
    pair = pairwise_scores(candidates, ballots)
    sch = schulze_wins(candidates, ballots)

    rows = [
        TallyRow(
            label=c,
            borda=mean(points[c]) if points[c] else 0.0,
            avg_score=mean(scores[c]) if scores[c] else None,
            first_places=firsts[c],
            ballots=len(points[c]),
            pairwise=pair[c],
            schulze=sch[c],
        )
        for c in candidates
    ]
    rows.sort(key=lambda r: (-r.schulze, -round(r.borda, 9), -r.pairwise, r.label))
    for a, b in zip(rows, rows[1:]):
        if a.schulze == b.schulze:
            a.tie_break = ("borda" if abs(a.borda - b.borda) >= EPS else
                           "pairwise" if a.pairwise != b.pairwise else "label")
    return rows


TIE_NAME = {"borda": "балл Борда", "pairwise": "попарный счёт", "critique": "оценка критики",
            "label": "жребий (метки вариантов случайны)"}
ORDER_NOTE = ("Порядок: метод Шульце — кто выигрывает в прямых сравнениях (сколько соперников побеждает); "
              "при равенстве — балл Борда, затем попарный счёт, затем жребий. "
              "Оценка критики показана для сведения и на порядок не влияет: она дана версиям до доработки.")


def agreement(ballots: dict[str, list[str]], leaders: list[str] | None = None) -> dict | None:
    """Согласие совета: средний коэффициент Кендалла τ между бюллетенями по общим вариантам.

    leaders — два первых варианта по итогу: сколько бюллетеней сравнили их напрямую (leaders_compared). При нуле
    вывод о согласии по лидерам запрещён (аудит 13.12, №04): τ = 1 там значит лишь совпадение по остальным парам.

    τ = (согласных пар − несогласных пар) / все пары; 1 — одинаковый порядок, 0 — нет связи, −1 — обратный.
    Классический W Кендалла не подходит: в каждом бюллетене нет своего варианта, поэтому сравниваем
    бюллетени попарно только на общих вариантах (нужно хотя бы 2 общих).
    """
    lists = [r for r in ballots.values() if len(r) >= 2]
    taus: list[float] = []
    for i, a in enumerate(lists):
        for b in lists[i + 1:]:
            t = _tau(a, b)
            if t is not None:
                taus.append(t)
    if not taus:
        return None
    tau = mean(taus)
    level = "high" if tau >= 0.6 else "medium" if tau >= 0.3 else "low"
    out = {"tau": round(tau, 3), "level": level, "pairs": len(taus), "ballots": len(lists)}
    return with_leaders(out, ballots, leaders)


def with_leaders(a: dict | None, ballots: dict[str, list[str]], leaders: list[str] | None) -> dict | None:
    """Добавляет к согласию, сколько бюллетеней сравнили двух лидеров напрямую (для старых заседаний — по итогу)."""
    if not a or "leaders_compared" in a or not leaders or len(leaders) < 2:
        return a
    x, y = leaders[:2]
    # оба не названы (неполный рейтинг) — голосующий их не сравнивал
    compared = sum(1 for r in ballots.values() if x in r and y in r and _pos(r)[x] != _pos(r)[y])
    return {**a, "leaders": [x, y], "leaders_compared": compared}


def agreement_unset(a: dict | None) -> bool:
    """Лидеров не сравнил напрямую ни один судья: о согласии по лидерам говорить нельзя."""
    return bool(a) and a.get("leaders_compared") == 0


AGREEMENT_NAME = {"high": "высокое", "medium": "среднее", "low": "низкое"}
AGREEMENT_HINT = {
    "high": "модели в основном одинаково упорядочили варианты (это согласие, а не гарантия правоты)",
    "medium": "модели частично расходятся в оценке вариантов",
    "low": "мнения совета разошлись — относитесь к решению осторожно и посмотрите особые мнения",
}


UNSET_HINT = "о согласии по лидерам судить нельзя: напрямую их не сравнил ни один судья"


def agreement_text(a: dict | None) -> str:
    if not a:
        return "—"
    if agreement_unset(a):
        x, y = (a.get("leaders") or ["", ""])[:2]
        return f"не установлено — {x} и {y} напрямую не сравнил ни один судья (τ по остальным парам = {a['tau']:.2f})"
    return f"{AGREEMENT_NAME[a['level']]} (τ = {a['tau']:.2f})"


def agreement_prompt(a: dict | None) -> str:
    """Строка о согласии для председателя (по-английски, как весь запрос)."""
    if not a:
        return ""
    if agreement_unset(a):
        x, y = (a.get("leaders") or ["", ""])[:2]
        return (f"NOT ESTABLISHED for the leaders: no ballot compared {x} and {y} directly (tau over the other pairs = "
                f"{a['tau']:.2f}). Do not claim that the council agreed on the leaders.")
    return (f"{a['level']} (mean Kendall tau between ballots = {a['tau']:.2f}; 1 = identical rankings, "
            "0 = unrelated)")


def agreement_hint(a: dict) -> str:
    return UNSET_HINT if agreement_unset(a) else AGREEMENT_HINT[a["level"]]


def tally_text(rows: list[TallyRow]) -> str:
    lines = []
    for i, r in enumerate(rows, 1):
        avg = f"{r.avg_score:.1f}" if r.avg_score is not None else "—"
        tie = f", tie broken by {r.tie_break}" if r.tie_break else ""
        lines.append(f"{i}. {r.label}: schulze wins={r.schulze}, borda={r.borda:.2f}, pairwise={r.pairwise:+.0f}, "
                     f"critique={avg} (pre-revision, info only), first places={r.first_places}/{r.ballots}{tie}")
    return "\n".join(lines)


def _tau(a: list[str], b: list[str]) -> float | None:
    """τ Кендалла двух порядков на их общих элементах (нужно хотя бы 2 общих)."""
    common = [x for x in a if x in b]
    if len(common) < 2:
        return None
    pa, pb = _pos(a), _pos(b)
    conc = disc = 0
    for i in range(len(common)):
        for j in range(i + 1, len(common)):
            x, y = common[i], common[j]
            if pa[x] == pa[y] or pb[x] == pb[y]:
                continue  # неназванные делят место — эта пара ни согласна, ни нет
            if (pa[x] < pa[y]) == (pb[x] < pb[y]):
                conc += 1
            else:
                disc += 1
    return (conc - disc) / (conc + disc) if conc + disc else None


def ballot_flags(rows: list[TallyRow], ballots: dict[str, list[str]]) -> dict[str, dict]:
    """Бюллетени, заметно расходящиеся с мнением остальных (возможное стратегическое голосование).

    Для каждого бюллетеня из 3+ вариантов строим общий порядок по ОСТАЛЬНЫМ бюллетеням (без него самого) и
    сравниваем: τ < 0 — порядок скорее обратный общему; «лидер последним» — вариант, который остальные
    ставят первым, у голосующего на последнем месте. Это только пометка: голос не отбрасывается.
    """
    del rows  # общий порядок считается без проверяемого бюллетеня, чтобы он не влиял сам на себя
    out: dict[str, dict] = {}
    for voter, ranking in ballots.items():
        if len(ranking) < 3:
            continue
        others = {v: r for v, r in ballots.items() if v != voter}
        if not others:
            continue
        order = [r.label for r in tally(sorted({l for r in others.values() for l in r} | set(ranking)), others, {})]
        order = [l for l in order if l in ranking]
        t = _tau(ranking, order)
        flags = []
        if t is not None and t < 0:
            flags.append("against")
        tail = unranked_of(ranking) or [ranking[-1]]
        if order and len(tail) == 1 and tail[0] == order[0]:
            flags.append("leader_last")
        if flags:
            out[voter] = {"tau": round(t, 2) if t is not None else None, "flags": flags, "consensus_top": order[0]}
    return out


FLAG_NAME = {"against": "порядок почти обратный общему мнению",
             "leader_last": "ставит на последнее место вариант, который остальные считают лучшим"}


def leader_without(candidates: list[str], ballots: dict[str, list[str]], critiques: dict[str, CritiqueSet],
                   skip: set[str]) -> str | None:
    """Лидер голосования без указанных бюллетеней (проверка устойчивости). None — если бюллетеней не остаётся."""
    rest = {v: r for v, r in ballots.items() if v not in skip}
    if not rest:
        return None
    return tally(candidates, rest, critiques)[0].label



def co_leaders(rows: list[TallyRow]) -> list[str]:
    """Варианты, разделившие первое место: равны по Шульце, Борда и попарному счёту (их различает только жребий)."""
    if not rows:
        return []
    top = rows[0]
    return [r.label for r in rows if r.schulze == top.schulze and abs(r.borda - top.borda) < EPS
            and r.pairwise == top.pairwise]


def decisive_ballots(candidates: list[str], ballots: dict[str, list[str]],
                     critiques: dict[str, CritiqueSet]) -> dict[str, str]:
    """Решающие голоса: голосующий -> кто был бы лидером без его бюллетеня (только если лидер сменился)."""
    if len(ballots) < 2:
        return {}
    lead = tally(candidates, ballots, critiques)[0].label
    out = {}
    for voter in ballots:
        alt = leader_without(candidates, ballots, critiques, {voter})
        if alt and alt != lead:
            out[voter] = alt
    return out


def coverage(candidates: list[str], ballots: dict[str, list[str]]) -> dict[str, int] | None:
    """Сколько раз сравнивалась каждая пара вариантов (в скольких бюллетенях есть оба): минимум и максимум."""
    if len(candidates) < 2:
        return None
    counts = [sum(1 for r in ballots.values() if x in r and y in r)
              for i, x in enumerate(candidates) for y in candidates[i + 1:]]
    return {"min": min(counts), "max": max(counts), "options": len(candidates), "ballots": len(ballots)}
