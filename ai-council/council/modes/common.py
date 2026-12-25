"""Общие этапы «классических» режимов — подробного обсуждения, быстрого ответа и выбора из вариантов.

Каждый этап — функция, которой передаётся заседание (Council): через него идут запросы к моделям, учёт денег,
события для сайта, журнал для паузы. Порядок этапов задаёт файл режима (debate.py, quick.py,
evaluate.py); исследование устроено иначе — research.py.
"""
from __future__ import annotations

import asyncio
import json
import re
import string
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .. import conditions as C
from .. import prompts
from ..client import OutOfCredits, ProviderError
from ..config import MemberConfig
from ..schemas import (
    Ballot,
    CritiqueSet,
    FactCheck,
    Framing,
    Proposal,
    RequirementList,
    Revision,
    Verdict,
)
from ..session import (
    FACT_CHECKER,
    IDEAS_MAX,
    BudgetExceeded,
    CouncilError,
    InvalidResponse,
    SessionResult,
    _critique_notes,
    _letters,
    has_answer,
    _normalize_revision,
    check_substance,
    listed_ideas,
    merge_user_conditions,
    normalize_ideas,
    normalize_status,
)
from ..voting import (
    FLAG_NAME,
    agreement,
    agreement_prompt,
    ballot_flags,
    co_leaders,
    coverage,
    decisive_ballots,
    leader_without,
    normalize_critique,
    scale_warnings,
    normalize_label,
    as_ranking,
    normalize_ranking,
    unranked_of,
    tally,
    tally_text,
)

if TYPE_CHECKING:
    from ..session import Council


@dataclass
class Board:
    """Что известно о заседании по ходу этапов: вопрос, варианты, авторы, критика, голоса."""

    question: str
    refined: str
    criteria: list[str]
    req: list[str] | None
    context: str | None
    mode: str
    web: bool = True                                          # участники с поиском ищут
    web_note: str = ""                                        # своё задание для поиска в режиме (иначе общее)
    notes: dict[str, str] = field(default_factory=dict)       # добавка режима к заданию этапа
    persona: dict[str, dict[str, str]] = field(default_factory=dict)  # роль автора (подставляется в задание)
    authors: dict[str, str | None] = field(default_factory=dict)
    proposals: dict[str, Proposal] = field(default_factory=dict)
    initial: dict[str, Proposal] = field(default_factory=dict)
    critiques: dict[str, CritiqueSet] = field(default_factory=dict)
    ballots: dict[str, Ballot] = field(default_factory=dict)
    conds: list[dict[str, str]] = field(default_factory=list)  # условия к варианту (R-номера — по списку требований)
    kept: dict[str, str] = field(default_factory=dict)         # исходная версия, сохранённая отдельным вариантом → чья
    switched: set[str] = field(default_factory=set)            # авторы, сменившие подход при доработке
    meta: dict[str, Any] = field(default_factory=dict)         # добавка к meta запросов предложения и доработки
    extra_check: Any = None                                   # своя проверка варианта режима (после общей)
    min_letters: int | None = None                            # короче — заглушка (в «Креативе» название — ответ)

    def checked(self, p: Any, c: Any = None) -> Any:
        """Проверка режима; к ответу из журнала (уже оплаченному) — нет: дозаявка к нему не запрашивается."""
        return self.extra_check(p) if self.extra_check and not getattr(c, "_replaying", False) else p

    @property
    def label_of(self) -> dict[str, str]:
        """Участник → его основной вариант (сохранённая исходная версия — не основной)."""
        return {name: l for l, name in self.authors.items() if name and l not in self.kept}

    def note(self, stage: str, name: str = "") -> str:
        text = self.notes.get(stage, "")
        return text.format(**self.persona[name]) if text and name in self.persona and "{role}" in text else text

    def others(self, name: str) -> dict[str, Proposal]:
        """Чужие варианты: свой участник не видит в списке на оценку."""
        return {l: p for l, p in self.proposals.items() if self.authors[l] != name}


async def frame(c: Council, question: str, criteria: list[str] | None, context: str | None,
                mode: str, *, note: str = "", default_criteria: list[str] | None = None) -> Board:
    """0. Постановка: уточнённый вопрос, критерии, обязательные требования (если критерии не заданы)."""
    chair = c.cfg.member(c.cfg.chair)
    refined = question
    if criteria:
        criteria = [x.strip() for x in criteria if x.strip()]
        # критерии заданы вручную — постановки нет, но обязательные условия запроса всё равно нужны (аудит 13.12, №06:
        # без них вариант со сроком 23 дня при «строго не более 10 дней» выигрывал без единого возражения)
        c._emit("stage", stage="framing", title="Обязательные условия запроса")
        try:
            rl = await c._ask(chair, "framing", prompts.requirements_only(question, context, c.cfg.max_requirements)
                              + note, RequirementList)
            c.requirements = rl.requirements[:c.cfg.max_requirements]
            c.requirement_kinds = rl.requirement_kinds[:c.cfg.max_requirements]
            c._input_gaps(rl.input_gaps, chair)
        except (ProviderError, InvalidResponse) as e:
            if isinstance(e, OutOfCredits):
                raise
            c.stats[chair.name].failures.append(f"framing: {e}")
            c._emit("member_failed", stage="framing", member=chair.name, error=str(e))
    else:
        c._emit("stage", stage="framing", title="Постановка задачи и критерии")
        try:
            framing = await c._ask(chair, "framing", prompts.framing(question, context, c.cfg.max_requirements) + note,
                                   Framing)
            refined = framing.refined_question.strip() or question
            criteria = [x.strip() for x in framing.criteria if x.strip()]
            c.requirements = framing.requirements[:c.cfg.max_requirements]
            c.requirement_kinds = framing.requirement_kinds[:c.cfg.max_requirements]
            c._input_gaps(framing.input_gaps, chair)
        except (ProviderError, InvalidResponse) as e:
            if isinstance(e, OutOfCredits):
                raise
            c.stats[chair.name].failures.append(f"framing: {e}")
            c._emit("member_failed", stage="framing", member=chair.name, error=str(e))
            criteria = []
        criteria = criteria or default_criteria or ["Эффективность", "Реалистичность", "Риски"]
    if c.user_conditions:  # условия из поля формы — первыми и дословно, что бы ни выделила постановка
        c.requirements, c.requirement_kinds = merge_user_conditions(c.requirements, c.requirement_kinds,
                                                                    c.user_conditions)
    c._emit("framing", refined_question=refined, criteria=criteria, requirements=c.requirements,
            requirement_kinds=c.requirement_kinds, user_conditions=c.user_conditions)
    c.head = prompts.head(refined, question, c.requirements)
    return Board(question=question, refined=refined, criteria=criteria, req=c.requirements or None,
                 context=context, mode=mode, conds=C.conditions_of(c.requirements, c.requirement_kinds))


async def propose(c: Council, b: Board) -> None:
    """1–2. Независимые предложения вслепую и анонимные метки A, B, C…"""
    members = c.cfg.active_members
    chair = c.cfg.member(c.cfg.chair)
    # Председатель по умолчанию не предлагает свой вариант (нет конфликта «автор и судья»),
    # если без него хватает участников для кворума.
    proposers = [m for m in members if m.name != chair.name] if c.chair_judge else members
    c._emit("stage", stage="proposal", title="Независимые предложения", chair_proposes=not c.chair_judge)
    got = await c._parallel(
        "proposal",
        {m.name: c._ask(m, "proposal", prompts.proposal(b.refined, b.criteria, b.context, b.question, c.compact, req=b.req)
                        + b.note("proposal", m.name)
                        + ((b.web_note or prompts.WEB_NOTE) if m.web_search and b.web else prompts.NO_WEB_NOTE),
                        Proposal,
                        check=lambda p: b.checked(check_substance(p, compact=bool(c.compact), need=b.min_letters), c),
                        web_search=m.web_search and b.web, meta=dict(b.meta) or None)
         for m in proposers},
    )
    need = c._quorum(len(proposers), b.mode)
    if len(got) < need:
        raise CouncilError(f"нет кворума: ответили {len(got)} из {len(proposers)}, нужно {need}")
    labels = c._labels(got)
    b.authors = dict(labels)
    b.proposals = {l: got[name] for l, name in labels.items()}
    b.initial = dict(b.proposals)
    c._emit("proposals", proposals=b.proposals, authors=b.authors)


def user_options(c: Council, b: Board, options: list[str]) -> None:
    """Варианты пользователя («Выбор из вариантов») вместо предложений моделей."""
    options = [o for o in options if o.strip()]
    if not 2 <= len(options) <= 26:
        raise CouncilError("для оценки нужно от 2 до 26 вариантов")
    b.authors = {string.ascii_uppercase[i]: None for i in range(len(options))}
    b.proposals = {l: Proposal(title=opt.strip().splitlines()[0][:80], summary=opt.strip())
                   for l, opt in zip(b.authors, options)}
    b.initial = dict(b.proposals)
    c._emit("proposals", proposals=b.proposals, authors=b.authors)


async def critique(c: Council, b: Board, title: str) -> None:
    """3. Анонимная критика чужих вариантов (у каждого судьи свой порядок — гасит эффект позиции)."""
    members = c.cfg.active_members
    c._emit("stage", stage="critique", title=title)
    jobs = {}
    for m in members:
        if c._sits_out(m, "critique", members):
            continue
        target = c._shuffled(b.others(m.name))
        if not target:
            continue
        expected = list(target)
        jobs[m.name] = c._ask(
            m, "critique",
            prompts.critique(b.refined, b.criteria, target, b.question, bool(c.compact), req=b.req, context=b.context) + b.note("critique", m.name),
            CritiqueSet,
            check=lambda cs, e=expected: normalize_critique(cs, e, b.criteria),
            meta={"labels": expected, "criteria": b.criteria},
        )
    b.critiques = await c._parallel("critique", jobs)
    for name, note in scale_warnings(b.critiques):
        c._emit("warning", stage="critique", member=name, text=note)


async def revise(c: Council, b: Board, title: str) -> None:
    """4. Доработка: каждый автор улучшает свой вариант по критике и чужим вариантам."""
    members = c.cfg.active_members
    c._emit("stage", stage="revision", title=title)
    label_of = b.label_of
    jobs = {}
    for m in members:
        own = label_of.get(m.name)
        if own is None:
            continue
        feedback = [{"scores": rv.scores, "strengths": rv.strengths, "weaknesses": rv.weaknesses}
                    for reviewer, cs in b.critiques.items() if reviewer != m.name
                    for rv in cs.reviews if rv.label == own]
        jobs[m.name] = c._ask(
            m, "revision",
            prompts.revision(b.refined, b.criteria, own, b.proposals[own], feedback, b.others(m.name), b.question,
                             c.compact, req=b.req, context=b.context) + b.note("revision", m.name)
            + ((b.web_note or prompts.WEB_NOTE) if m.web_search and b.web else prompts.NO_WEB_NOTE),
            Revision,
            web_search=m.web_search and b.web,
            check=lambda r, prev=b.proposals[own]: b.checked(check_substance(_normalize_revision(r), previous=prev,
                                                                             compact=bool(c.compact), need=b.min_letters), c),
            meta={"label": own, **b.meta},
        )
    revised = await c._parallel("revision", jobs)
    for name, rev in revised.items():
        b.proposals[label_of[name]] = rev
    # сменил подход: так сказал сам автор или его текст теперь дословно совпадает с чужим вариантом
    texts = {l: C._norm(p.summary) for l, p in b.proposals.items()}
    for name, rev in revised.items():
        own = label_of[name]
        if getattr(rev, "position", "") == "switched" or any(t == texts[own] for l, t in texts.items() if l != own):
            b.switched.add(name)
    c._emit("revisions", revised={label_of[n]: p for n, p in revised.items()})


def keep_originals(c: Council, b: Board) -> None:
    """Исходная версия автора, сменившего при доработке подход, идёт в голосование отдельным вариантом — если у
    запроса есть обязательные условия и такого текста среди вариантов больше нет (аудит 13.12, №06: при доработке
    все перешли на план «23 дня», и единственный план «9 дней» при условии «не более 10 дней» пропал из выбора).
    Её автор, как и за свой основной вариант, за неё не голосует; буквальные копии не добавляются."""
    if not b.conds or not b.switched or not c.cfg.condition_rules:
        return
    texts = {C._norm(p.summary) for p in b.proposals.values()}
    free = [x for x in string.ascii_uppercase if x not in b.proposals]
    added: dict[str, Proposal] = {}
    for name in sorted(b.switched):
        own = b.label_of.get(name)
        orig = b.initial.get(own or "")
        if orig is None or not free or C._norm(orig.summary) in texts:
            continue
        now = _letters(b.proposals[own].summary)
        if now > 1500 and _letters(orig.summary) < now * 0.2:
            continue  # не другой подход, а короткий черновик или отказ («без поиска ответить не могу»)
        texts.add(C._norm(orig.summary))
        new = free.pop(0)
        p = Proposal.model_validate({**orig.model_dump(), "title": f"{orig.title} (исходная версия {own})"})
        b.proposals[new], b.initial[new], b.authors[new], b.kept[new] = p, p, name, own
        added[new] = p
    if added:
        c._emit("kept_originals", proposals=added, authors={l: b.authors[l] for l in added}, source=dict(b.kept))
        c._emit("warning", stage="revision", member="",
                text="при доработке сменили подход авторы " + ", ".join(b.kept[l] for l in added)
                     + " — их исходные версии тоже идут в голосование: " + ", ".join(added)
                     + " (проверка обязательных условий выберет из всех)")


@dataclass
class Count:
    """Итоги голосования: таблица, согласие, спорные бюллетени, ничья лидеров, решающие голоса."""

    rows: list[Any]
    agree: dict[str, Any] | None
    flags: dict[str, Any]
    robust: str | None
    tied: list[str]
    decisive: dict[str, str]
    cover: dict[str, Any]
    notes: str = ""
    elig: dict[str, dict[str, Any]] = field(default_factory=dict)  # статусы обязательных условий по вариантам
    enforce: bool = True  # условия влияют на выбор (настройка condition_rules); иначе статусы — для сведения

    @property
    def leader(self) -> str:
        return self.rows[0].label

    @property
    def excluded(self) -> set[str]:
        """Варианты с установленным нарушением обязательного условия (правила выключены — никто)."""
        return C.excluded(self.elig) if self.enforce else set()

    @property
    def ok_rows(self) -> list[Any]:
        """Порядок голосования без вариантов с установленным нарушением (если подходящие есть)."""
        return [r for r in self.rows if r.label not in self.excluded]

    @property
    def ok_leader(self) -> str:
        """Лучший по голосам среди подходящих; если не подходит ни один — лидер голосования."""
        ok = self.ok_rows
        return ok[0].label if ok else self.leader

    @property
    def ok_tied(self) -> list[str]:
        ok = self.ok_rows
        return co_leaders(ok) if ok else self.tied


def count(c: Council, b: Board, rankings: dict[str, list[str]], *, decisive_notes: bool = True,
          **extra: Any) -> Count:
    """Подсчёт голосов и диагностика бюллетеней; событие «tally» для сайта."""
    labels = list(b.proposals)
    rows = tally(labels, rankings, b.critiques)
    flags = ballot_flags(rows, rankings)
    k = Count(rows=rows, agree=agreement(rankings, [r.label for r in rows[:2]]), flags=flags,
              robust=leader_without(labels, rankings, b.critiques, set(flags)) if flags else None,
              tied=co_leaders(rows), decisive=decisive_ballots(labels, rankings, b.critiques),
              cover=coverage(labels, rankings))
    c._emit("tally", rows=rows, authors=b.authors, agreement=k.agree, ballot_flags=flags,
            leader_without_flagged=k.robust, co_leaders=k.tied if len(k.tied) > 1 else [], decisive=k.decisive,
            coverage=k.cover, **extra)
    if decisive_notes and k.decisive:
        k.notes += ("decisive ballots (the leader changes without one of them): "
                    + ", ".join(f"without {v} the leader would be {alt}" for v, alt in k.decisive.items()) + ". ")
    if flags:
        parts = [f"{n} ({'; '.join(FLAG_NAME[f] for f in fl['flags'])})" for n, fl in flags.items()]
        if decisive_notes:
            k.notes += ("ballots strongly diverging from the others' consensus: " + ", ".join(parts)
                        + (f". Without them the leader would be {k.robust}" if k.robust and k.robust != rows[0].label
                           else ". Without them the leader stays the same"))
        else:
            k.notes = "ballots strongly diverging from the others: " + ", ".join(parts)
    return k


async def vote(c: Council, b: Board, *, keep: bool = False) -> Count:
    """5. Голосование: каждый ранжирует чужие варианты (за свой голосовать нельзя)."""
    members = c.cfg.active_members
    c._emit("stage", stage="vote", title="Голосование")
    jobs = {}
    for m in members:
        if c._sits_out(m, "vote", members):
            continue
        target = c._shuffled(b.others(m.name))
        if not target:
            continue
        expected = list(target)

        def check_ballot(bl: Ballot, e: list[str] = expected) -> Ballot:
            ids = {x["id"] for x in b.conds}
            marks = {l: {r: m for r, m in v.items() if r in ids} for l, v in bl.conditions.items() if l in e}
            rk = normalize_ranking(bl.ranking, e, partial=True)  # неполный рейтинг — не повод платить за повтор
            return bl.model_copy(update={"ranking": list(rk), "unranked": unranked_of(rk),
                                         "conditions": {l: v for l, v in marks.items() if v}})

        jobs[m.name] = c._ask(m, "vote",
                              prompts.vote(b.refined, b.criteria, target, b.question, bool(c.compact), req=b.req,
                                           keep=keep, context=b.context, conds=b.conds) + b.note("vote", m.name),
                              Ballot, check=check_ballot,
                              meta={"labels": expected, "conditions": [x["id"] for x in b.conds]})
    b.ballots = await c._parallel("vote", jobs)
    k = count(c, b, {n: as_ranking(bl.ranking, bl.unranked) for n, bl in b.ballots.items()})
    k.elig = C.judge(b.conds, b.proposals, b.authors, b.ballots)
    k.enforce = c.cfg.condition_rules
    if k.elig:
        c._emit("conditions", items=b.conds, options=k.elig, **({} if k.enforce else {"enforced": False}))
        if not k.enforce:
            c._emit("warning", stage="vote", member="",
                    text="правила выбора по обязательным условиям выключены в настройках: нарушения показаны для "
                         "сведения и на выбор не влияют")
    need = (len(jobs) + 1) // 2 if len(jobs) >= 3 else len(jobs)
    if len(b.ballots) < need:  # кворум голосования (аудит 10.12: итог «как обычно» по одному бюллетеню из пяти)
        c._emit("warning", stage="vote", member="",
                text=f"проголосовали {len(b.ballots)} из {len(jobs)}: голосование неполное, итог — с оговоркой")
        k.notes = (f"ONLY {len(b.ballots)} of {len(jobs)} ballots were received — the vote is NOT representative; "
                   "say so in why and do not present the ranking as the council's consensus. " + (k.notes or ""))
    return k


SOURCE_LIKE = re.compile(r"(?:https?://|www\.)\S{3,}|\b[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}(?:/\S*)?\b", re.I)


async def fact_check(c: Council, question: str, proposals: dict[str, Proposal], rows: list[Any], *,
                     labels: list[str] | None = None, known: dict[str, dict] | None = None) -> dict[str, dict]:
    """5½. Проверка ключевых фактов лидеров голосования моделью с поиском (если включена). Сбой не прерывает.
    labels — проверить именно эти варианты (выбранный председателем не из проверенных лидеров); known — уже
    проверенные: событие для сайта несёт все результаты вместе."""
    fc = c.cfg.fact_check
    if not fc.enabled or not (rows or labels):
        return {}
    targets = labels or [r.label for r in rows[:fc.top]]
    checker = MemberConfig(name=FACT_CHECKER, model=fc.model, max_tokens=fc.max_tokens, temperature=0.1,
                           reasoning_effort="none")
    c._emit("stage", stage="factcheck",
            title=(f"Проверка фактов выбранного варианта {', '.join(targets)}" if labels
                   else f"Проверка фактов: варианты {', '.join(targets)}"),
            targets=targets, model=fc.model)

    def status(x: Any) -> str:
        st = normalize_status(x.status)
        # «подтверждено» без единого источника — это память модели, а не проверка (аудит 10.12); источник — ссылка
        # или адрес сайта, а не «нет данных» (аудит 13.12, №09)
        return ("unclear" if st == "confirmed" and not [u for u in (x.sources or []) if SOURCE_LIKE.search(str(u))]
                else st)

    def check(r: FactCheck) -> FactCheck:
        return r.model_copy(update={"claims": [x.model_copy(update={"status": status(x)})
                                               for x in r.claims if x.claim.strip()][:fc.max_claims]})

    jobs = [c._ask(checker, "factcheck", prompts.factcheck(question, l, proposals[l], fc.max_claims), FactCheck,
                   check=check, meta={"label": l}) for l in targets]
    results = await asyncio.gather(*jobs, return_exceptions=True)
    out: dict[str, dict] = {}
    for label, res in zip(targets, results):
        if isinstance(res, (BudgetExceeded, OutOfCredits)):
            raise res
        if isinstance(res, BaseException):
            c.stats[FACT_CHECKER].failures.append(f"factcheck: {label}: {res}")
            c._emit("member_failed", stage="factcheck", member=f"{FACT_CHECKER} ({label})", error=str(res))
            c.fact_failed[label] = str(res)[:300]
            continue
        out[label] = res.model_dump()
        c.fact_failed.pop(label, None)
        if labels:
            out[label]["after_verdict"] = True
    c._emit("factcheck", results={**(known or {}), **out}, model=fc.model, failed=dict(c.fact_failed))
    return out


async def recheck_winner(c: Council, b: Board, v: Verdict, facts: dict[str, dict]) -> None:
    """Председатель выбрал вариант не из проверенных лидеров (опровергнуто основание лидеров) — проверить и его, если
    хватает бюджета; иначе сказать, что он не проверен (аудит 13.12, №09). Итог уже написан: результат показывается
    рядом с ним, а не меняет его молча."""
    w = v.winner
    if not c.cfg.fact_check.enabled or not facts or not w or w in facts or w not in b.proposals:
        return
    try:
        got = await fact_check(c, b.refined, b.proposals, [], labels=[w], known=facts)
    except (BudgetExceeded, OutOfCredits) as e:
        c._emit("warning", stage="factcheck", member="",
                text=f"факты выбранного варианта {w} не проверены — он не входил в проверенных лидеров, а на проверку "
                     f"не хватило бюджета ({e})")
        return
    facts.update(got)
    refuted = [x for x in (got.get(w) or {}).get("claims", []) if x.get("status") == "refuted"]
    if refuted:
        c._emit("warning", stage="factcheck", member="",
                text=f"у выбранного варианта {w} проверка после итога опровергла: "
                     + "; ".join(str(x.get("claim", "")) for x in refuted[:3]) + " — председатель этого не видел")


async def verdict(c: Council, b: Board, k: Count, facts: dict[str, dict], ideas: list[dict[str, Any]], *,
                  allow_none: bool = False, from_voters: bool = False) -> Verdict:
    """6. Итог председателя: победитель (по голосованию, иной — только с причиной) и полный ответ."""
    chair = c.cfg.member(c.cfg.chair)
    c._emit("stage", stage="verdict", title="Итоговое решение председателя")
    valid = list(b.proposals)
    # вариант с установленным нарушением обязательного условия победить не может, пока есть подходящие: «решение
    # совета» — лучший по голосам среди подходящих, и переход к нему — не отступление (аудит 13.12, Г1)
    excl = k.excluded
    allowed = [l for l in valid if l not in excl]
    none_fit = bool(k.elig) and not allowed
    leader = k.ok_leader
    tied = k.ok_tied
    follow = c.cfg.chair_follows_vote
    ideas_text = "\n".join(f"{i['id']} (from {i['label']}): {i['idea']}" for i in listed_ideas(ideas))
    idea_ids = [i["id"] for i in listed_ideas(ideas)]
    checks = [0]
    cond_text = "\n".join(x for x in (C.block(b.conds, k.elig),
                                      C.rule(k.elig, [r.label for r in k.rows]) if k.enforce else C.INFO_ONLY if k.elig else "") if x)
    if leader != k.leader:
        cond_text += (f"\nThe voting leader {k.leader} is excluded by a hard condition: the council's decision is the "
                      f"best-ranked option without a violation, {leader}.")

    def check_verdict(v: Verdict) -> Verdict:
        w = normalize_label(v.winner)
        if w not in valid:
            raise ValueError(f"winner must be one of the labels {valid}, got '{v.winner}'")
        if w in excl and allowed:
            raise ValueError(
                f"option {w} has an established violation of a hard condition "
                f"({'; '.join(C.issues(k.elig[w], lang='en'))}) and cannot be the winner; choose one of "
                f"{', '.join(allowed)}")
        deviation = v.deviation.strip()
        if w == leader or (len(tied) > 1 and w in tied) or none_fit:
            deviation = ""  # лидер или один из разделивших первое место — это не отступление
        elif follow and not deviation_ok(deviation):
            raise ValueError(
                f"the winner must be the voting leader {leader}; choosing {w} requires 'deviation' in the form "
                f"'<fact|risk|process>: which specific fact, risk or condition, its basis and how it changes the "
                f"choice' — a bare code word like 'risk' is not a reason. Otherwise set winner to {leader}")
        if not has_answer(v.final_answer):
            raise ValueError('"final_answer" is empty or a placeholder ("...") — write the complete final answer')
        checks[0] += 1
        decided = normalize_ideas(v.ideas, idea_ids, strict=checks[0] <= c.cfg.json_retries)
        upd: dict[str, Any] = {"winner": w, "deviation": deviation, "ideas": decided}
        if none_fit:  # нарушают все: «подходящих нет» — не на усмотрение председателя
            upd["acceptable"] = False
            upd["decisive_defects"] = v.decisive_defects or none_fit_defects(b, k)
        return v.model_copy(update=upd)

    try:
        v = await c._ask(
            chair, "verdict",
            prompts.verdict(b.refined, b.criteria, b.proposals, tally_text(k.rows), _critique_notes(b.critiques),
                            b.question,
                            agreement_prompt(k.agree),
                            prompts.factcheck_block(facts), k.notes, leader=leader, follow_vote=follow,
                            compact=bool(c.compact), req=b.req, co_leaders=tied if len(tied) > 1 else None,
                            context=b.context,
                            ideas=ideas_text, allow_none=allow_none or none_fit, from_voters=from_voters,
                            brief=c.cfg.answer_size == "brief", conditions=cond_text) + b.note("verdict")
            + (prompts.CHAIR_WEB_NOTE if chair.web_search and b.web else ""),
            Verdict, check=check_verdict, max_tokens=c.verdict_tokens(chair), web_search=chair.web_search and b.web,
            meta={"labels": valid, "leader": leader, "ideas": idea_ids, "excluded": sorted(excl)},
        )
    except (ProviderError, InvalidResponse) as e:
        if isinstance(e, OutOfCredits):
            raise
        # Председатель недоступен — итог по результатам голосования без синтеза.
        c.stats[chair.name].failures.append(f"verdict: {e}")
        c._emit("member_failed", stage="verdict", member=chair.name, error=str(e))
        v = fallback_verdict(b, k, checks_needed=allow_none or bool(b.conds), head=chair_failure(e))
    decide_ideas(c, v, ideas)
    await recheck_winner(c, b, v, facts)
    return mark_new_numbers(c, b, v, facts, k)


NUM_RE = re.compile(r"\d{1,3}(?:[ \u00a0\u202f]\d{3})+(?:[.,]\d+)?|\d+(?:[.,]\d+)?")
CHAIR_MARK = "добавлено председателем"


def _num_key(raw: str) -> str:
    """Число без разделителей: «1 200», «1200» и «1200.0» — одно и то же; «1,5» и «1.5» — тоже."""
    digits = re.sub(r"\D", "", re.sub(r"[.,]0+$", "", raw))
    return digits.lstrip("0") or "0"


# число с единицей — заметно и когда оно маленькое: «48 млрд ₽», «маржа 37 %», «+5 п.п.» (аудит C-02)
UNIT_AFTER = re.compile(r"\s?(?:%|п\.\s?п\.|процент|млн|млрд|трлн|тыс|₽|руб|\$|€|¥|юан|долл|usd|eur|rub|cny|"
                        r"million|billion|trillion|bn\b|mln\b)", re.I)
CUR_BEFORE = re.compile(r"[$€¥₽£]\s?$")


def new_numbers(answer: str, sources: list[str], *, units: bool = False) -> list[str]:
    """Заметные числа итога (от 100, кроме годов 1900–2100, и дроби из 3+ цифр; с units — и любое число с
    процентом, множителем или валютой), которых нет ни в одном материале заседания, — без строк, где председатель
    сам пометил «добавлено председателем» (аудит CORE-07)."""
    have = {_num_key(m) for src in sources for m in NUM_RE.findall(src or "")}
    out: list[str] = []
    for line in str(answer or "").splitlines():
        if CHAIR_MARK in line.casefold():
            continue
        for mm in NUM_RE.finditer(line):
            m = mm.group(0)
            frac = bool(re.search(r"[.,]\d", m))
            whole = int(re.sub(r"\D", "", re.split(r"[.,](?=\d+$)", m)[0]) or 0)
            big = len(re.sub(r"\D", "", m)) >= 3 if frac else whole >= 100 and not 1900 <= whole <= 2100
            if not big and units:
                big = bool(UNIT_AFTER.match(line, mm.end()) or CUR_BEFORE.search(line[:mm.start()]))
            if big and _num_key(m) not in have and m.strip() not in out:
                out.append(m.strip())
    return out[:8]


def mark_new_numbers(c: Council, b: Board, v: Verdict, facts: dict[str, dict], k: Count) -> Verdict:
    """Числа, которые председатель добавил в итог сам и не пометил, — предупреждение «проверьте» (итог не меняется)."""
    if v.unfinished:
        return v
    dump = lambda x: json.dumps(x, ensure_ascii=False, default=str)  # noqa: E731
    sources = [b.question, b.refined, b.context or "", "\n".join(b.req or []), tally_text(k.rows), dump(facts),
               *(dump(p.model_dump()) for p in [*b.proposals.values(), *b.initial.values()]),
               *(dump(cs.model_dump()) for cs in b.critiques.values()),
               *(a.text for a in c.attachments if getattr(a, "text", "")), *(c.image_notes or {}).values(),
               dump(c.history)]
    found = new_numbers(v.final_answer, sources)
    if found:
        c._emit("warning", stage="verdict", member="",
                text=f"в итоге есть числа, которых нет в материалах заседания: {', '.join(found)} — проверьте их")
    return v.model_copy(update={"new_numbers": found})


def none_fit_defects(b: Board, k: Count) -> list[str]:
    """Почему не подходит ни один вариант — установленные нарушения по каждому (с цитатой)."""
    return [f"{l}: " + "; ".join(x for x in C.issues(k.elig[l], b.conds) if " — нет" in x)
            for l in [r.label for r in k.rows] if l in k.elig]


DEVIATION_RE = re.compile(r"^\W*(fact|risk|process)\b\W*(.*)$", re.I | re.S)


def deviation_ok(text: str) -> bool:
    """Отступление от лидера голосования: код причины и конкретное пояснение, а не одно слово «risk»
    (аудит 13.12, №10)."""
    m = DEVIATION_RE.match(text or "")
    return bool(m) and _letters(m.group(2)) >= 20


def chair_failure(e: BaseException) -> str:
    """Почему нет итога председателя (аудит, B-04): не ответил (сбой связи, модель недоступна) или ответил, но ответ
    не прошёл проверку — он оплачен, и писать «не ответил» неверно."""
    if isinstance(e, InvalidResponse):
        why = re.sub(r"^.*?некорректный ответ после \d+ попыт\w*:\s*", "", str(e), count=1, flags=re.S).strip()
        why = " ".join(why.split())
        return f"{REJECTED_WHY} ({why[:240]}{'…' if len(why) > 240 else ''})" if why else REJECTED_WHY
    return FALLBACK_WHY


def fallback_verdict(b: Board, k: Count, *, checks_needed: bool = False, head: str = "") -> Verdict:
    """Председатель не ответил — итог НЕ завершён. Лидер голосования показан как есть, без синтеза. Ничья остаётся
    ничьей: оба варианта в одном порядке при любом порядке ввода, «выбор председателя» не выдумывается. Пригодность
    не утверждается — её никто не проверил (аудит 13.12, №01, №02). Если голосующие отметили обязательные условия,
    действует та же проверка, что для председателя: вариант с установленным нарушением не показывается решением, а
    если нарушают все — подходящих нет."""
    head = head or FALLBACK_WHY
    gone = "ответ председателя не прошёл проверку" if head.startswith(REJECTED_WHY) else "председатель не ответил"
    none_fit = bool(k.elig) and not k.ok_rows
    lead = k.ok_leader
    tied = sorted(k.ok_tied, key=lambda x: (b.proposals[x].summary, x)) if len(k.ok_tied) > 1 and not none_fit else []
    top = b.proposals[lead]
    if none_fit:
        body = ("Ни один вариант не выполняет обязательные условия запроса — по отметкам голосующих у каждого есть "
                f"установленное нарушение. Ближе всех по голосам — «{top.title}»:\n\n{top.summary}")
        why = f"{head}; подходящих вариантов нет — у каждого установлено нарушение обязательного условия."
        return Verdict(winner=k.leader, final_answer=body, why=why, risks=list(top.risks), acceptable=False,
                       decisive_defects=none_fit_defects(b, k), unfinished=gone)
    if tied:
        # без меток: метки зависят от порядка ввода, а текст итога не должен (тот же состав — тот же ответ)
        body = (f"Первое место по голосам делят несколько вариантов ({len(tied)}) — выбор между ними не сделан.\n\n"
                + "\n\n---\n\n".join(f"**{b.proposals[x].title}**\n\n{b.proposals[x].summary}" for x in tied))
        why = f"{head}; по голосам первое место делят {', '.join(tied)} — выбор между ними не сделан."
    else:
        body = top.summary
        why = (f"{head}; первое место — по голосованию, итог не синтезирован." if lead == k.leader else
               f"{head}; лидер голосования {k.leader} нарушает обязательное условие — показан лучший по "
               f"голосам из подходящих, {lead}; итог не синтезирован.")
    checked = any(x["judged"] for e in k.elig.values() for x in e["items"].values())  # хоть одна отметка голосующих
    if checks_needed and not checked:
        why += " Соответствие обязательным условиям никто не проверил."
    elif checked and k.elig.get(lead, {}).get("status", "pass") != "pass":
        why += " Не всё подтверждено: " + "; ".join(C.issues(k.elig[lead], b.conds)) + "."
    risks = list(dict.fromkeys(r for x in (tied or [lead]) for r in b.proposals[x].risks))
    return Verdict(winner=lead, final_answer=body, why=why, risks=risks,
                   unfinished=gone
                   + ("; пригодность не проверена" if checks_needed and not checked else ""))


FALLBACK_WHY = "Председатель не ответил"
REJECTED_WHY = "Ответ председателя не прошёл проверку"


def decide_ideas(c: Council, v: Any, ideas: list[dict[str, Any]]) -> None:
    """Решение председателя по каждой идее «стоит сохранить» — в список идей; событие «verdict»."""
    apply_idea_decisions(v, ideas)
    c._emit("verdict", verdict=v, ideas=ideas)


def apply_idea_decisions(v: Any, ideas: list[dict[str, Any]]) -> None:
    """Решения председателя — в список идей; идеи сверх предела перечня председатель не видел (№07/08)."""
    by_id = {d.id: d for d in getattr(v, "ideas", None) or []}
    for i in ideas:
        d = by_id.get(i["id"])
        if not i.get("listed", True):
            i["decision"], i["reason"] = "not_addressed", f"сверх предела перечня для председателя ({IDEAS_MAX})"
        else:
            i["decision"], i["reason"] = (d.decision, d.reason) if d else ("not_addressed", "")


def result(c: Council, b: Board, k: Count, v: Any, ideas: list[dict[str, Any]], *, facts: dict[str, dict],
           started: str, t0: float, followup_of: str, **extra: Any) -> SessionResult:
    """Итог заседания для отчётов, архива и статистики."""
    return SessionResult(
        question=b.question, refined_question=b.refined, criteria=b.criteria, mode=b.mode, authors=b.authors,
        initial_proposals=b.initial, proposals=b.proposals, critiques=b.critiques, ballots=b.ballots, tally=k.rows,
        verdict=v, stats=c.stats, transcript=c.transcript, started_at=started,
        duration_s=round(time.monotonic() - t0, 1), attachments=[a.meta() for a in c.attachments],
        image_notes=dict(c.image_notes), image_notes_by=c.image_notes_by, followup_of=followup_of,
        thread=c.history, agreement=k.agree, chair_proposed=not c.chair_judge and b.mode != "evaluate",
        ballot_flags=k.flags, leader_without_flagged=k.robust, requirements=c.requirements,
        requirement_kinds=c.requirement_kinds, kept_originals=dict(b.kept),
        conditions=({"items": b.conds, "options": k.elig} | ({} if k.enforce else {"enforced": False})) if b.conds else {},
        co_leaders=k.tied if len(k.tied) > 1 else [], decisive=k.decisive, coverage=k.cover,
        fact_check=facts, fact_checker=c.cfg.fact_check.model if facts or c.fact_failed else "", ideas=ideas,
        fact_failed=dict(c.fact_failed),
        user_conditions=list(c.user_conditions), **extra,
    )
