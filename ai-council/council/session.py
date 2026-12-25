"""Оркестратор заседания совета: этапы 0–6, кворум, бюджет, стенограмма."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import random
import re
import string
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, TypeVar

from pydantic import BaseModel

log = logging.getLogger("council.session")

from . import prompts
from .checkpoint import Journal, call_key
from .client import Completion, KeyLimit, LLMClient, OutOfCredits, ProviderError, RetryBudgetStop
from .config import CouncilConfig, MemberConfig, Mode
from .attachments import Attachment, documents_block, image_parts, images_note
from .inflight import InFlight
from .filerefs import FIX_MESSAGE, refs_in
from .schemas import Ballot, CritiqueSet, ImageNotes, Proposal, Revision, SupplementNeeded, Verdict
from .voting import (
    TallyRow,
    assign_labels,
    extract_json,
)

T = TypeVar("T", bound=BaseModel)
EventHandler = Callable[..., None]



CACHE_SPLIT = "\n\u2063\u2063\n"  # метка общего начала запроса (council.selection.CACHE_SPLIT)

class CouncilError(RuntimeError):
    pass


class StagePause(CouncilError):
    """Пауза на границе этапов: все обращения прошлого этапа закончены (ничего оплаченного не обрывается),
    следующий ещё не начат. Так заседание останавливают, чтобы повторить не ответивших."""


class BudgetExceeded(CouncilError):
    pass


class InvalidResponse(CouncilError):
    pass


class FileRefError(ValueError):
    """Ответ ссылается на файл, которого не существует, вместо самого содержимого."""


@dataclass
class MemberStats:
    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost: float = 0.0
    failures: list[str] = field(default_factory=list)
    cached_tokens: int = 0  # входные токены, прочитанные из кэша провайдера
    reasoning_tokens: int = 0  # из выходных — скрытые рассуждения (если провайдер сообщает)
    reasoning_off: bool = False  # рассуждения выключались: модель тратила на них весь лимит ответа


@dataclass
class SessionResult:
    question: str
    refined_question: str
    criteria: list[str]
    mode: Mode
    authors: dict[str, str | None]  # label -> имя участника (None для вариантов пользователя)
    initial_proposals: dict[str, Proposal]
    proposals: dict[str, Proposal]  # финальные версии
    critiques: dict[str, CritiqueSet]  # последний раунд: рецензент -> отзывы
    ballots: dict[str, Ballot]
    tally: list[TallyRow]
    verdict: Verdict
    stats: dict[str, MemberStats]
    transcript: list[dict[str, Any]]
    started_at: str
    duration_s: float
    attachments: list[dict[str, Any]] = field(default_factory=list)  # описания вложений (без содержимого)
    image_notes: dict[str, str] = field(default_factory=dict)         # картинка -> текстовое описание
    image_notes_by: str = ""
    followup_of: str = ""                                             # id заседания, к которому это уточнение
    request: dict[str, Any] = field(default_factory=dict)             # исходные настройки запуска (для «Повторить»)
    thread: list[dict[str, Any]] = field(default_factory=list)        # предыдущие вопросы и решения цепочки
    agreement: dict[str, Any] | None = None                           # согласие совета (средний τ Кендалла)
    chair_proposed: bool = True                                       # был ли у председателя свой вариант
    ballot_flags: dict[str, dict[str, Any]] = field(default_factory=dict)  # подозрительные бюллетени
    leader_without_flagged: str | None = None                         # лидер без них (если пометки есть)
    fact_check: dict[str, dict[str, Any]] = field(default_factory=dict)    # метка -> итоги проверки фактов
    fact_checker: str = ""                                            # модель, проверявшая факты
    fact_failed: dict[str, str] = field(default_factory=dict)         # метка -> почему факты не удалось проверить
    requirements: list[str] = field(default_factory=list)             # жёсткие требования запроса
    requirement_kinds: list[str] = field(default_factory=list)        # condition | task | format по каждому требованию
    conditions: dict[str, Any] = field(default_factory=dict)          # условия к варианту и статусы по вариантам
    kept_originals: dict[str, str] = field(default_factory=dict)      # сохранённая исходная версия → чья (метка)
    co_leaders: list[str] = field(default_factory=list)               # ничья за 1-е место (если была)
    decisive: dict[str, str] = field(default_factory=dict)            # голосующий -> лидер без его бюллетеня
    coverage: dict[str, int] | None = None                            # сколько раз сравнивались пары
    ideas: list[dict[str, Any]] = field(default_factory=list)         # идеи «стоит сохранить» и решение по ним
    research: dict[str, Any] = field(default_factory=dict)           # режим «Исследование»: рамки, реестр, подвопросы
    selection: dict[str, Any] = field(default_factory=dict)          # режим «Отбор»: признаки, таблица, ранг
    creative: dict[str, Any] = field(default_factory=dict)           # режим «Креатив»: пул идей и охват
    user_conditions: list[str] = field(default_factory=list)        # обязательные условия из поля формы (этап Е)
    run: dict[str, Any] = field(default_factory=dict)                # журнал прогона: версия, настройки, входы (этап З)

    @property
    def total_cost(self) -> float:
        return sum(s.cost for s in self.stats.values())

    def to_dict(self) -> dict[str, Any]:
        dump = lambda d: {k: v.model_dump() for k, v in d.items()}  # noqa: E731
        return {
            "question": self.question,
            "refined_question": self.refined_question,
            "criteria": self.criteria,
            "mode": self.mode,
            "authors": self.authors,
            "initial_proposals": dump(self.initial_proposals),
            "proposals": dump(self.proposals),
            "critiques": dump(self.critiques),
            "ballots": dump(self.ballots),
            "tally": [r.__dict__ for r in self.tally],
            "verdict": self.verdict.model_dump(),
            "stats": {k: v.__dict__ for k, v in self.stats.items()},
            "total_cost_usd": self.total_cost,
            "started_at": self.started_at,
            "duration_s": self.duration_s,
            "attachments": self.attachments,
            "image_notes": self.image_notes,
            "image_notes_by": self.image_notes_by,
            "followup_of": self.followup_of,
            "request": self.request,
            "thread": self.thread,
            "agreement": self.agreement,
            "chair_proposed": self.chair_proposed,
            "ballot_flags": self.ballot_flags,
            "leader_without_flagged": self.leader_without_flagged,
            "fact_check": self.fact_check,
            "fact_checker": self.fact_checker,
            "fact_failed": self.fact_failed,
            "requirements": self.requirements,
            "requirement_kinds": self.requirement_kinds,
            "conditions": self.conditions,
            "kept_originals": self.kept_originals,
            "co_leaders": self.co_leaders,
            "decisive": self.decisive,
            "coverage": self.coverage,
            "ideas": self.ideas,
            "research": self.research,
            "selection": self.selection,
            "creative": self.creative,
            "user_conditions": self.user_conditions,
            "run": self.run,
            "transcript": self.transcript,
        }


class Council:
    def __init__(
        self,
        config: CouncilConfig,
        client: LLMClient,
        *,
        on_event: EventHandler | None = None,
        seed: int | None = None,
        vision: dict[str, bool | None] | None = None,
        journal: Journal | None = None,
        labels: dict[str, str] | None = None,
        link_checker: Callable[[list[str]], Awaitable[dict[str, Any]]] | None = None,
        pricing: dict[str, Any] | None = None,
        stage_out: dict[str, Any] | None = None,
        key_limit: Callable[[], Awaitable[dict[str, Any] | None]] | None = None,
        shared_dir: Any = None,
        session_id: str = "",
    ) -> None:
        """labels — метки вариантов, как в прошлом прогоне («доделать» заседание из архива: ответы из стенограммы
        ссылаются на эти метки)."""
        """vision: модель -> умеет ли принимать картинки (из каталога OpenRouter); неизвестно — пробуем."""
        self.cfg = config
        self.client = client
        if hasattr(client, "provider_sort"):  # какого поставщика той же модели выбирать (быстрый / дешёвый)
            client.provider_sort = config.provider_sort
            client.cheap_open = config.cheap_open_models
            client.cheap_wait = float(config.cheap_wait_s)
        self.on_event = on_event or (lambda *a, **k: None)
        if seed is None and session_id:
            # порядок меток и вариантов у судей — тот же при продолжении и «Доделать»: иначе запросы отличаются
            # от сохранённых, и все этапы оплачиваются заново (12.11 «Доделать» прогнал всё заседание ещё раз)
            import zlib
            seed = zlib.crc32(session_id.encode("utf-8"))
        self.rng = random.Random(seed)
        self.seed = seed
        # своя температура для этапов режима (например, «Креатив»: выше на предложениях и доработке)
        self.stage_temperature: dict[str, float] = {}
        # Журнал для приостановки: готовые ответы при продолжении берутся из него, а не у модели (см. checkpoint.py)
        self.journal = journal or Journal(None)
        self.budget = config.max_cost_usd  # можно поднять на ходу: set_budget()
        self._budget_warned = False
        self.replayed = 0  # сколько ответов взято из журнала
        self._in_flight = 0      # запросы к моделям, отправленные и ещё не вернувшиеся (резерв бюджета)
        self._reserved = 0.0     # оценка их цены
        self.pricing = pricing or {}  # модель -> estimate.Price (каталог OpenRouter): резерв по конкретному запросу
        # каталог цен ожидался (настоящие модели), но цены модели в нём нет — резерв по прошлым запросам (аудит E-01)
        self._pricing_expected = pricing is not None
        self._price_warned = False
        self._stage_cost_hist = {k: float(v) for k, v in ((stage_out or {}).get("cost_max") or {}).items()
                                 if isinstance(v, (int, float)) and v > 0}  # самый дорогой запрос этапа в прошлом
        self._stage_cost_max: dict[str, float] = {}  # самый дорогой запрос этапа в этом заседании
        self._max_request_cost = 0.0
        # оборванные ответы, цену которых поставщик не сообщил: в лимит идёт их оценка, а не ноль (аудит E-02)
        self._unknown_est = 0.0
        self._format_failed: set[str] = set()  # участники, не справившиеся с форматом (аудит B-03)
        # сколько токенов модели обычно пишут на этапе (по прошлым заседаниям) — резерв выхода без перестраховки
        self.stage_out = {k: v for k, v in (stage_out or {}).items() if isinstance(v, (int, float))}
        # сколько каждая модель писала на длинных этапах в прошлых заседаниях; и её потолок по каталогу
        self.model_out: dict[str, dict[str, int]] = dict((stage_out or {}).get("by_model") or {})
        self.model_max_out: dict[str, int] = {}
        # общий учёт лимита ключа для всех заседаний: остаток лимита и запросы всех идущих заседаний
        self.key_limit = key_limit
        self.shared = InFlight(shared_dir, session_id) if shared_dir and session_id else None
        # дата и время старта — метка заседания в журнале; 4 знака от полного номера различают заседания, начатые
        # в одну секунду (части серии) — название тут не годится: оно само может кончаться цифрой («…из-3»)
        import zlib
        self._tag = (f"[{session_id[:15]}·{zlib.crc32(session_id.encode()) & 0xFFFF:04x}] " if session_id else "")
        self.session_id = session_id
        self._key_left: float | None = None
        self._key_at = 0.0
        self._key_spent = 0.0
        self._requests_done = 0
        self._fresh_stage = ""   # первый этап, где ответ пришлось получать от модели (не из журнала)
        # журнал прогона (этап З): отпечаток входов, что в них изменилось с прошлого запуска, текущий этап, остановка
        self.inputs: dict[str, Any] = {}
        self.input_changes: list[str] = []
        self.stage_now = ""
        self.last_stop: dict[str, Any] | None = None
        self.link_checker = link_checker  # проверка ссылок реестра (в демо и тестах — нет)
        self.page_cache: dict[str, str] = {}
        # сводное заседание серии: реестры частей [(номер части, реестр)] — входят в общий реестр как проверенные
        self.inherited: list[tuple[int, dict[str, Any]]] = []
        self.conflict_scope: dict[str, Any] = {}  # охват поиска противоречий сводки серии (этап Д2)
        self.user_conditions: list[str] = []  # обязательные условия из поля формы (этап Е)
        self.search_area = ""  # «Где искать» с формы
        # можно ли председателю разбить большое задание на серию (не у частей серии и не у сводного отчёта)
        self.allow_split = False
        # куда отдавать текст рассуждений, пока модель думает (сайт показывает его вживую; не сохраняется)
        self.thought_sink: Callable[..., None] | None = None
        # остановиться перед следующим этапом (повторить не ответивших) — ставит сайт по кнопке
        self.pause_at_stage = False
        # объекты, заданные программой (часть серии — только свои, сводка — все); иначе их находит постановка задачи
        # режим «Отбор»: остановки «проверьте список» (ставит сайт), решения человека по ним (из запроса),
        # папка копий скачанных страниц, сведения о страницах (когда скачана, открылась ли)
        self.review_enabled = False
        self.stage_search_engine: dict[str, str] = {}  # этап -> поисковик (иначе — общий из настроек)
        self.stage_search_limits: dict[str, tuple[int, int]] = {}  # этап -> (поисков, результатов) — иначе общие
        self.review_decisions: dict[str, Any] = {}
        self.force_gates: set[str] = set()  # «Отбор»: остановки, к которым вернулись (показать, даже если выключены)
        self.snapshot_dir: Any = None
        self.page_meta: dict[str, dict[str, Any]] = {}
        self.fixed_objects: list[str] = []  # текст страниц, скачанных программой (ссылки авторов) — по адресу
        self._replaying = False
        self.forced_labels = dict(labels or {})
        self._seen: dict[tuple[str, str], int] = {}  # (этап, участник) -> сколько обращений уже было
        self._sem = asyncio.Semaphore(config.max_concurrency)
        self._narrow = asyncio.Semaphore(2)  # (прежнее; очередь у границы бюджета — _budget_gate)
        self._narrow_busy = 0
        self._gate = asyncio.Event()
        self.stats: dict[str, MemberStats] = {m.name: MemberStats() for m in config.active_members}
        if config.fact_check.enabled:
            self.stats[FACT_CHECKER] = MemberStats()
        self.transcript: list[dict[str, Any]] = list(self.journal.transcript)
        for c in self.journal.costs:  # деньги, потраченные до приостановки, остаются в счёте заседания
            st = self.stats.setdefault(c.get("member", "?"), MemberStats())
            st.calls += int(c.get("calls") or 0)
            st.prompt_tokens += int(c.get("prompt") or 0)
            st.completion_tokens += int(c.get("completion") or 0)
            st.cached_tokens += int(c.get("cached") or 0)
            st.cost += float(c.get("cost") or 0)
        self._last_call_emit: dict[tuple[str, str], tuple[str, float]] = {}
        self.vision = vision or {}
        self.attachments: list[Attachment] = []
        self.image_notes: dict[str, str] = {}
        self.image_notes_by = ""
        self.history: list[dict[str, Any]] = []
        self.chair_judge = False  # председатель без своего варианта (только судья и автор итога)
        self.head = ""            # общее начало запросов этапов 1–6 (вопрос) — для кэша провайдера
        self.requirements: list[str] = []  # жёсткие требования запроса (из постановки задачи)
        self.requirement_kinds: list[str] = []  # по каждому: condition (к варианту) | task (к работе) | format (к ответу)
        self.fact_failed: dict[str, str] = {}  # метка -> почему факты не удалось проверить (проверка была включена)
        # «Компактные варианты»: число слов для участников (0 — обычный режим, полный формат у всех)
        self.compact = config.compact_proposals and config.compact_words or 0

    # ------------------------------------------------------------------ helpers

    @property
    def total_cost(self) -> float:
        return sum(s.cost for s in self.stats.values())

    @property
    def _spent(self) -> float:
        """Потрачено — для лимита бюджета: с оценкой ответов, цену которых поставщик не сообщил (аудит E-02)."""
        return self.total_cost + self._unknown_est

    def _note_cost(self, stage: str, cost: float, unknown: int, est: Callable[[], float]) -> None:
        """Цена запроса — в историю этапа (резерв без каталога цен), неизвестная цена — оценкой в лимит."""
        if cost > 0:
            self._stage_cost_max[stage] = max(self._stage_cost_max.get(stage, 0.0), cost)
            self._max_request_cost = max(self._max_request_cost, cost)
        if unknown:
            self._unknown_est += max(est(), 0.0) * unknown

    QUIET_EVENTS = {"call", "cost"}  # их пишет _call и учёт расходов — в журнал по-своему

    def _log_event(self, event: str, data: dict[str, Any]) -> None:
        """Каждое событие заседания — в журнал программы: этапы и предупреждения — главное, остальное — подробно."""
        if event in self.QUIET_EVENTS:
            return
        if event == "stage":
            log.info("%s▶ этап %s: %s", self._tag, data.get("stage"), data.get("title"))
        elif event in ("warning", "member_failed"):
            log.warning("%s⚠ %s %s (%s): %s", self._tag, event, data.get("member", ""), data.get("stage", ""),
                        data.get("text") or data.get("error"))
        elif event == "tally":
            rows = data.get("rows") or []
            log.info("%sголосование: %s; согласие %s; ничья %s; решающие %s; спорные бюллетени %s", self._tag,
                     ", ".join(f"{getattr(r, 'label', '?')}={getattr(r, 'borda', 0):.2f}" for r in rows[:8]),
                     (data.get("agreement") or {}).get("level"), data.get("co_leaders") or "—",
                     data.get("decisive") or "—", list((data.get("ballot_flags") or {}).keys()) or "—")
        elif event == "verdict":
            v = data.get("verdict")
            log.info("%sитог: победитель %s, отступление «%s», известно %d, неизвестно %d, идей %d", self._tag,
                     getattr(v, "winner", "?"), getattr(v, "deviation", "")[:120], len(getattr(v, "known", []) or []),
                     len(getattr(v, "unknown", []) or []), len(data.get("ideas") or []))
        elif event == "ledger":
            led = data.get("ledger") or {}
            st: dict[str, int] = {}
            for c in led.get("claims") or []:
                st[c.get("status", "")] = st.get(c.get("status", ""), 0) + 1
            log.info("%sреестр: утверждений %d %s, источников %d, отложено %d", self._tag, len(led.get("claims") or []),
                     st, len(led.get("evidence") or []), len(led.get("deferred") or []))
        elif event in ("budget", "budget_warning", "links", "factcheck", "framing", "lenses", "followup"):
            log.info("%s%s: %s", self._tag, event, _short(data))
        else:
            log.debug("%s%s: %s", self._tag, event, _short(data))

    def _emit(self, event: str, **data: Any) -> None:
        if event == "stage":
            self.stage_now = str(data.get("stage") or self.stage_now)
        if event == "stage" and self.pause_at_stage:
            self.pause_at_stage = False
            raise StagePause("остановлено после этапа, чтобы повторить не ответивших")
        try:
            self._log_event(event, data)
        except Exception:  # noqa: BLE001 — журнал не должен мешать заседанию
            pass
        try:
            self.on_event(event, **data)
        except Exception:  # обработчик интерфейса не должен ронять заседание
            pass

    def _call(self, member: str, stage: str, phase: str, started: float, **data: Any) -> None:
        """Событие о ходе одного обращения к модели (для живого индикатора в интерфейсах).

        Фазы: queued → sent → thinking → writing → checking → done | retry | failed.
        Частые обновления «думает/пишет» прореживаются, смена фазы отправляется сразу.
        """
        now = time.monotonic()
        key = (member, stage)
        last = self._last_call_emit.get(key)
        if last and last[0] == phase and phase in ("thinking", "writing") and now - last[1] < 0.8:
            return
        self._last_call_emit[key] = (phase, now)
        if phase in ("done", "failed", "retry"):
            (log.warning if phase in ("failed", "retry") else log.info)(
                "%s%s %s · %s · %.1f с%s", self._tag, {"done": "✓", "failed": "✗", "retry": "↻"}[phase], member, stage,
                now - started, f" · {data['detail']}" if data.get("detail") else "")
        elif phase == "queued":
            log.debug("%s… %s · %s ждёт свободного слота", self._tag, member, stage)
        self._emit("call", member=member, stage=stage, phase=phase, elapsed=round(now - started, 1), **data)

    def _thought(self, member: str, stage: str, call: int, text: str | None, hidden: bool = False) -> None:
        """Рассуждение одного обращения — в показ вживую (text=None: обращение закончилось, его текст не нужен).
        У одной модели на этапе бывает несколько обращений сразу (пачки проверки утверждений) — они раздельно."""
        if self.thought_sink is None:
            return
        try:
            self.thought_sink(member, stage, text, hidden, call)
        except Exception:  # noqa: BLE001 — показ мыслей не должен мешать заседанию
            pass

    def _account(self, member: MemberConfig, comp: Completion) -> None:
        s = self.stats[member.name]
        s.calls += 1
        s.prompt_tokens += comp.prompt_tokens
        s.completion_tokens += comp.completion_tokens
        s.cached_tokens += getattr(comp, "cached_tokens", 0) or 0
        s.cost += comp.cost
        s.reasoning_tokens += getattr(comp, "reasoning_tokens", 0) or 0
        if getattr(comp, "reasoning_off", False) and not s.reasoning_off:
            s.reasoning_off = True
            self._emit("warning", stage="", member=member.name,
                       text="модель тратила весь лимит на скрытые рассуждения — они выключены, отвечает без них")
        self.journal.cost(member.name, 1, comp.prompt_tokens, comp.completion_tokens,
                          getattr(comp, "cached_tokens", 0) or 0, comp.cost)
        self._emit("cost", member=member.name, total=self.total_cost)
        self._warn_budget(self._spent)

    BUDGET_WARN = 0.8  # при такой доле потраченного бюджета интерфейс предлагает его поднять

    def _warn_budget(self, committed: float) -> None:
        """Предупреждение «бюджет почти исчерпан» (интерфейс предлагает поднять лимит). committed — потрачено вместе
        с запросами в работе и следующим запросом: резерв бюджета ставит паузу раньше, чем потрачено 80%, и
        предупреждение должно прийти до паузы, а не после."""
        if not self._budget_warned and self.budget and committed >= self.budget * self.BUDGET_WARN:
            self._budget_warned = True
            self._emit("budget_warning", spent=round(self.total_cost, 4), budget=self.budget)

    def set_budget(self, budget: float) -> None:
        """Поднять (или изменить) лимит бюджета прямо во время заседания."""
        self.budget = float(budget)
        self._budget_warned = self._spent >= self.budget * self.BUDGET_WARN
        self._emit("budget", budget=self.budget, spent=round(self.total_cost, 4))
        self._wake_gate()  # бюджет подняли — ждавшие «по два» запускаются сразу

    NARROW = 2  # у границы бюджета — столько запросов одновременно

    def _wake_gate(self) -> None:
        ev, self._gate = self._gate, asyncio.Event()
        ev.set()

    @contextlib.asynccontextmanager
    async def _budget_gate(self, name: str, stage: str, started: float):
        """У границы бюджета (потрачено 80%) запросы идут по NARROW: меньше «в полёте» — меньше перерасход. Ждущий
        виден на экране с причиной; бюджет подняли — очередь снимается сразу."""
        told = False
        while self._budget_warned and self._narrow_busy >= self.NARROW:
            if not told:
                told = True
                self._call(name, stage, "queued", started,
                           detail="бюджет заседания почти исчерпан — запросы идут по два; поднимите бюджет, и он "
                                  "запустится сразу")
            await self._gate.wait()
        self._narrow_busy += 1
        try:
            yield
        finally:
            self._narrow_busy -= 1
            self._wake_gate()

    def _log(self, entry: dict[str, Any]) -> None:
        self.transcript.append(entry)
        self.journal.entry(entry)

    async def _ask(
        self,
        member: MemberConfig,
        stage: str,
        user_prompt: str,
        schema: type[T],
        *,
        check: Callable[[T], T] | None = None,
        meta: dict[str, Any] | None = None,
        content: list[dict[str, Any]] | None = None,
        web_search: bool = False,
        max_tokens: int | None = None,
        web_fetch: int = 0,
    ) -> T:
        if stage == "factcheck":
            system = prompts.FACTCHECK_SYSTEM.format(language=self.cfg.language)
        elif stage == "arbitration":
            from . import research
            system = research.ARBITRATION_SYSTEM.format(language=self.cfg.language)
        elif stage in ("discover", "screen", "sources"):
            from . import selection
            system = selection.SEARCH_SYSTEM.format(language=self.cfg.language)
        else:
            # Одна и та же для участника на всех этапах: провайдеры кэшируют одинаковое начало запроса
            # (системная инструкция + вложения + вопрос), и повторное чтение стоит дешевле.
            system = prompts.system(
                member.name,
                self.cfg.language,
                devil=member.name == self.cfg.devil_advocate,
                chair=member.name == self.cfg.chair,
                judge_only=self.chair_judge,
            )
        base_messages = [{"role": "system", "content": system},
                         {"role": "user", "content": content or self._with_attachments(member, stage, user_prompt)}]
        messages = list(base_messages)
        meta = {"stage": stage, "member": member.name, **(meta or {})}
        key = call_key(member.model, stage, schema.__name__, base_messages)
        n = self._seen.get((stage, member.name), 0)
        self._seen[(stage, member.name)] = n + 1
        cached = self.journal.results.get(key)
        loose = cached is None
        if loose and self._fresh_stage and self._fresh_stage != stage:
            # раньше на другом этапе ответ пришлось получать заново — его вход изменился, и ответы этого этапа
            # из журнала (по номеру обращения) могли быть даны на другой вход: спрашиваем заново
            loose = False
            cached = None
        if loose:  # запрос изменился (обновление программы) или «доделать» из архива: ответ того же участника
            cached = self.journal.loose.get((stage, member.name, n))  # на том же этапе по порядку обращений
            was = self.journal.loose_model.get((stage, member.name, n), "")
            had = self.journal.loose_objects.get((stage, member.name, n))
            # старая запись без списка пачки — не знаем, о ком ответ: по номеру не подставляем (точное совпадение
            # запроса выше по-прежнему подставляется бесплатно)
            want = (meta or {}).get("batch") if isinstance((meta or {}).get("batch"), list) else (meta or {}).get("objects")
            if cached is not None and isinstance(want, list) and (had is None or list(had) != list(want)):
                # ответ был про другую пачку кандидатов (состав пачек изменился: добавились кандидаты, нашлись сайты)
                # — не подставляем: 21.11 так к пачке «Ersha Pharma, İSOPHARMA…» подставлялся ответ о других
                # компаниях, и они выходили «модель не ответила»
                log.info("%s%s · %s#%d — сохранённый ответ был о другой пачке кандидатов: спрашиваем заново",
                         self._tag, member.name, stage, n)
                cached = None
            if cached is not None and was and not same_model(was, member.model):
                # участнику сменили модель — старый ответ дала другая модель, его не подставляем (аудит F02)
                log.info("%s%s · %s#%d — в сохранённом ответ модели %s, сейчас %s: спрашиваем заново",
                         self._tag, member.name, stage, n, was, member.model)
                cached = None
        if cached is not None:  # ответ уже получен и оплачен раньше
            try:
                obj = schema.model_validate(cached)
                if check:  # и при точном совпадении: правила проверки могли стать строже (аудит 10.12)
                    self._replaying = True  # проверки формата — да, «сократите» к оплаченному ответу — нет
                    try:
                        obj = check(obj)  # тот же ли набор меток и критериев — иначе спросим заново
                    finally:
                        self._replaying = False
            except ValueError:
                obj = None
            if obj is not None:
                self.replayed += 1
                log.info("%s⟲ %s · %s#%d — ответ из сохранённого (%s), без оплаты", self._tag, member.name, stage, n,
                         "по номеру обращения" if loose else "точное совпадение запроса")
                self._call(member.name, stage, "done", time.monotonic(), detail="из сохранённого",
                           cost=round(self.stats[member.name].cost, 6))
                return obj
        if key in self.journal.failures:  # участник не справился до приостановки — ход заседания тот же
            log.info("%s⟲ %s · %s — сбой из сохранённого: %s", self._tag, member.name, stage, self.journal.failures[key][:200])
            raise InvalidResponse(self.journal.failures[key])
        if not self._fresh_stage and stage not in ("describe",):
            self._fresh_stage = stage
        try:
            obj = await self._ask_model(member, stage, schema, base_messages, messages, meta, check, web_search, n,
                                        max_tokens, web_fetch, call_id=key[:16])
        except (InvalidResponse, ProviderError) as e:
            if not isinstance(e, OutOfCredits):
                self.journal.fail(key, str(e), stage)
            raise
        self.journal.ok(key, obj.model_dump(), stage)
        return obj

    async def _ask_model(self, member: MemberConfig, stage: str, schema: type[T], base_messages: list, messages: list,
                         meta: dict[str, Any], check: Callable[[T], T] | None, web_search: bool = False,
                         call_n: int = 0, max_tokens_override: int | None = None, web_fetch: int = 0,
                         call_id: str = "") -> T:
        """call_id — отпечаток запроса (первые 16 знаков ключа журнала): в стенограмму, «хеш входа» обращения."""
        # участник уже не справился с форматом на прежнем этапе — дальше один запрос без исправлений (аудит B-03:
        # такой участник получал по 3 платных запроса на каждом этапе); итог председателя — со всеми попытками
        retries = 0 if member.name in self._format_failed and stage != "verdict" else self.cfg.json_retries
        max_tokens = max_tokens_override or member.max_tokens or self.cfg.max_tokens
        if stage in ("proposal", "revision", "verdict") and not member.max_tokens:
            max_tokens = self.learned_limit(member, stage, max_tokens)
        # служебные этапы — с потолком: короче не станут (реальные ответы в разы меньше), а резерв на балансе меньше
        stage_cap = {"framing": self.cfg.framing_max_tokens, "critique": self.cfg.critique_max_tokens,
                     "vote": self.cfg.vote_max_tokens}.get(stage, 0)
        if stage_cap and not max_tokens_override:
            max_tokens = min(max_tokens, stage_cap)
        temperature = member.temperature if member.temperature is not None else self.cfg.temperature
        if stage in self.stage_temperature:
            temperature = max(temperature, self.stage_temperature[stage])
        if stage in self.JUDGE_STAGES and self.cfg.judge_temperature is not None:
            temperature = self.cfg.judge_temperature  # оценки и итог — с меньшей случайностью
        effort = member.reasoning_effort or self.cfg.reasoning_effort
        if stage == "vote" and self.cfg.vote_reasoning:
            effort = self.cfg.vote_reasoning  # ранжирование готовых вариантов — без глубоких скрытых рассуждений
        cap = {"critique": self.cfg.critique_reasoning, "revision": self.cfg.revision_reasoning}.get(stage) or ""
        if cap and effort != "none":  # потолок: понижает «high», но не повышает «low» и не включает выключенное
            order = ["none", "minimal", "low", "medium", "high"]
            if effort not in order or order.index(effort) > order.index(cap):
                effort = cap
        error = ""
        started = time.monotonic()
        name = member.name

        def progress(ev: dict[str, Any]) -> None:
            ev = dict(ev)
            # текст рассуждения — только для показа вживую: в события (их пишут на диск) он не попадает
            th, th_hidden = ev.pop("thought", ""), ev.pop("thought_hidden", False)
            if th or th_hidden:
                self._thought(name, stage, call_n, th, bool(th_hidden))
            phase = ev.pop("phase", "")
            if phase == "sent" and ev.get("attempt", 1) > 1:
                ev["detail"] = f"попытка {ev['attempt']}"
            self._call(name, stage, phase, started, **ev)

        attempt = 0          # попытки получить корректный ответ (исправление формата, ссылки на файлы)
        continuations = 0    # продолжения длинного ответа, упёршегося в лимит (попытками не считаются)
        acc = ""             # уже полученная часть ответа, который продолжается
        while attempt <= retries:
            sent = time.monotonic()  # длительность попытки: от отправки до ответа (в стенограмму)
            if self._spent >= self.budget:
                log.warning("%sбюджет $%g исчерпан (потрачено $%.4f) — пауза", self._tag, self.budget, self.total_cost)
                raise BudgetExceeded(
                    f"достигнут лимит бюджета ${self.budget:g} (потрачено ${self.total_cost:.4f})"
                )
            cost_est = self._call_estimate(member, messages, max_tokens, web_search, stage) if self.cfg.budget_reserve else 0.0
            await self._check_key(cost_est)
            if self.cfg.budget_reserve:  # лимит можно поднять прямо в обработчике (тогда проверка ниже — с новым)
                self._warn_budget(self._spent + self._reserved + cost_est)
            log.debug("%sрезерв: %s · %s — этот запрос ≈$%.4f, в работе ≈$%.4f (%d), потрачено $%.4f из $%g",
                      self._tag, name, stage, cost_est, self._reserved, self._in_flight, self.total_cost, self.budget)
            if self.cfg.budget_reserve and self._spent + self._reserved + cost_est >= self.budget:
                log.warning("%sрезерв бюджета: %s · %s не помещается (≈$%.4f) — пауза", self._tag, name, stage, cost_est)
                raise BudgetExceeded(
                    f"бюджет ${self.budget:g} будет превышен: потрачено ${self.total_cost:.4f}, запросы в работе "
                    f"({self._in_flight}) — около ${self._reserved:.2f}, этот запрос — около ${cost_est:.2f}. Пауза, "
                    f"чтобы не превысить лимит; поднимите бюджет примерно до "
                    f"${self._spent + self._reserved + cost_est + 0.5:.2f} и продолжите")
            if self._sem.locked():
                self._call(name, stage, "queued", started, detail="ждёт свободного слота")
            try:
                async with self._sem:
                    # пока запрос ждал свободного слота, другие могли занять остаток бюджета: проверяем ещё раз —
                    # уже с их резервом (аудит F01: три запроса по $0,40 при лимите $1 уходили все)
                    if self.cfg.budget_reserve and self._spent + self._reserved + cost_est >= self.budget:
                        log.warning("%sрезерв бюджета после очереди: %s · %s не помещается (≈$%.4f) — пауза",
                                    self._tag, name, stage, cost_est)
                        raise BudgetExceeded(
                            f"бюджет ${self.budget:g} будет превышен: потрачено ${self.total_cost:.4f}, запросы в работе "
                            f"({self._in_flight}) — около ${self._reserved:.2f}, этот запрос — около ${cost_est:.2f}. "
                            f"Пауза, чтобы не превысить лимит; поднимите бюджет примерно до "
                            f"${self._spent + self._reserved + cost_est + 0.5:.2f} и продолжите")
                    # у границы бюджета запросы идут по два: меньше запросов «в полёте» — меньше превышение лимита
                    async with self._budget_gate(name, stage, started):
                        extra: dict[str, Any] = ({"web_search": True, "web_tools": self.cfg.web_tools,
                                                  "search_engine": self.stage_search_engine.get(
                                                      f"{stage}:{name}",
                                                      self.stage_search_engine.get(stage, self.cfg.search_engine)),
                                                  "search_uses": self.stage_search_limits.get(
                                                      stage, (self.cfg.search_uses, 0))[0],
                                                  # председатель при итоге читает всё заседание — его поиск с пределом
                                                  "search_unlimited": self.cfg.search_unlimited
                                                  and stage in ("proposal", "revision"),
                                                  "search_results": self.stage_search_limits.get(
                                                      stage, (0, self.cfg.search_results))[1]} if web_search else {})
                        if web_fetch:
                            extra["web_fetch"] = web_fetch
                        if self.cfg.json_mode and not acc:  # продолжение обрывка — не JSON-объект целиком
                            extra["json_mode"] = True

                        def can_retry(spent_cost: float, attempts: int, est: float = cost_est) -> bool:
                            """Повтор внутри клиента — тоже платная отправка: помещается ли ещё одна попытка в лимит
                            (резерв этого запроса уже в _reserved и есть цена следующей попытки; аудит 13.12, T1)."""
                            nxt = est or spent_cost / max(1, attempts)
                            return self._spent + spent_cost + max(0.0, self._reserved - est) + nxt <= self.budget
                        extra["can_retry"] = can_retry
                        log.info("%s→ %s [%s] · %s#%d · попытка %d%s: вход ≈%d зн., предел %s, t=%s, рассуждения %s%s%s%s",
                                 self._tag, name, member.model, stage, call_n, attempt + 1,
                                 f" · продолжение {continuations}" if acc else "",
                                 sum(len(m["content"]) if isinstance(m["content"], str) else 0 for m in messages),
                                 max_tokens, temperature, effort or "по умолчанию",
                                 " · поиск" if web_search else "", f" · страниц {web_fetch}" if web_fetch else "",
                                 " · JSON" if extra.get("json_mode") else "")
                        # резерв ставится сразу за проверкой, без ожиданий между ними: очередь «по два» у границы
                        # бюджета могла отпустить запрос, когда остаток уже заняли другие (аудит 10.12)
                        if self.cfg.budget_reserve and self._spent + self._reserved + cost_est > self.budget:
                            log.warning("%sрезерв бюджета перед отправкой: %s · %s не помещается (≈$%.4f) — пауза",
                                        self._tag, name, stage, cost_est)
                            raise BudgetExceeded(
                                f"бюджет ${self.budget:g} будет превышен: потрачено ${self.total_cost:.4f}, запросы в "
                                f"работе ({self._in_flight}) — около ${self._reserved:.2f}, этот запрос — около "
                                f"${cost_est:.2f}. Пауза, чтобы не превысить лимит; поднимите бюджет примерно до "
                                f"${self._spent + self._reserved + cost_est + 0.5:.2f} и продолжите")
                        self._in_flight += 1
                        self._reserved += cost_est
                        if self.shared:
                            self.shared.set(self._reserved)
                        sent = time.monotonic()
                        try:
                            comp = await self._complete(member, messages, temperature, max_tokens, effort, meta, progress,
                                                        extra)
                        finally:
                            self._in_flight -= 1
                            self._reserved = max(0.0, self._reserved - cost_est)
                            if self.shared:
                                self.shared.set(self._reserved)
                        self._requests_done += 1
            except ProviderError as e:
                if e.spent is not None:  # неудачные попытки тоже стоят денег
                    self._account(member, e.spent)
                    self._note_cost(stage, e.spent.cost, getattr(e.spent, "cost_unknown", 0) or 0,
                                    lambda: cost_est or self._call_estimate(member, messages, max_tokens, web_search,
                                                                            stage))
                    if e.spent.cost or e.spent.prompt_tokens:  # и видны в расходах по этапам как повторы
                        self.transcript.append({"stage": stage, "member": member.name, "model": member.model,
                                                "requested": member.model, "attempt": attempt + 1, "call": call_n,
                                                "raw": "", "error": str(e)[:300], "parsed": None,
                                                "cost": e.spent.cost,
                                                "tokens": [e.spent.prompt_tokens, e.spent.completion_tokens],
                                                "cached": e.spent.cached_tokens,
                                                "http_attempts": max(1, e.spent.attempts),
                                                "duration_s": round(time.monotonic() - sent, 2),
                                                **({"input": call_id} if call_id else {})})
                self._call(name, stage, "failed", started, detail=str(e)[:300])
                self._thought(name, stage, call_n, None)
                if isinstance(e, RetryBudgetStop):  # не хватило лимита на повтор — пауза, как у любого запроса
                    raise BudgetExceeded(
                        f"бюджет ${self.budget:g}: {e}. Пауза, чтобы не превысить лимит; поднимите бюджет примерно до "
                        f"${self._spent + self._reserved + 0.5:.2f} и продолжите") from e
                raise
            self._account(member, comp)
            self._note_cost(stage, comp.cost, getattr(comp, "cost_unknown", 0) or 0,
                            lambda: cost_est or self._call_estimate(member, messages, max_tokens, web_search, stage))
            log.info("%s← %s · %s: %s, вход %d (кэш %d), выход %d (рассужд. %d), $%.5f, %.1f с, finish=%s, %d зн., модель %s, "
                     "поставщик %s (выбор: %s)%s", self._tag, name, stage, comp.gen_id or "без номера", comp.prompt_tokens,
                     comp.cached_tokens, comp.completion_tokens, comp.reasoning_tokens, comp.cost,
                     time.monotonic() - started, comp.finish_reason, len(comp.text), comp.model or member.model,
                     getattr(comp, "provider", "") or "—", getattr(comp, "provider_choice", "") or "—",
                     f"; {'; '.join(comp.provider_log)}" if getattr(comp, "provider_log", None) else "")
            self._call(name, stage, "checking", started, tokens=comp.completion_tokens)
            max_tokens = max(max_tokens, comp.max_tokens or 0)  # клиент мог уже увеличить лимит
            text = acc + comp.text if acc else comp.text
            entry = {
                "stage": stage,
                "member": member.name,
                "model": comp.model or member.model,
                "requested": member.model,  # какую модель спрашивали (comp.model — что ответил провайдер)
                "attempt": attempt + 1,
                "call": call_n,  # номер обращения участника на этапе — по нему продолжение находит ответ
                # для чего был ответ (пачка кандидатов отбора): по номеру обращения подставляется только той же пачке
                **({"objects": list(meta["objects"])} if isinstance(meta.get("objects"), list) else {}),
                **({"batch": list(meta["batch"])} if isinstance(meta.get("batch"), list) else {}),
                "raw": comp.text,
                "cost": comp.cost,
                "tokens": [comp.prompt_tokens, comp.completion_tokens],
                "cached": getattr(comp, "cached_tokens", 0) or 0,
                # повторы внутри клиента (пустой ответ, обрыв потока) тоже оплачены — в метрики повторов
                **({"http_attempts": comp.attempts, "retry_cost": comp.retry_cost}
                   if getattr(comp, "attempts", 1) > 1 else {}),
                **({"cost_unknown": comp.cost_unknown} if getattr(comp, "cost_unknown", 0) else {}),
                "duration_s": round(time.monotonic() - sent, 2),  # сколько шёл этот запрос
                **({"input": call_id} if call_id else {}),     # отпечаток запроса (ключ журнала)
            }
            if acc:
                entry["continuation"] = continuations
            try:
                if comp.finish_reason in ("length", "max_tokens", "MAX_TOKENS") and _unclosed(text):
                    # ответ оборван на лимите: найденный в нём целый объект — лишь черновик или часть, а не ответ
                    raise ValueError("JSON-объект оборван (похоже, ответ обрезан по лимиту токенов)")
                obj = self._parse(schema, text, comp.text if acc else None)
                if check:
                    obj = check(obj)
                refs = refs_in(obj.model_dump()) if stage in self.FILE_STAGES else []
                if refs and attempt < retries:
                    # модель «положила» результат в несуществующий файл — просим вставить содержимое в ответ
                    raise FileRefError(FIX_MESSAGE.format(refs="; ".join(refs)))
                if refs:  # попытки кончились — принимаем, но отмечаем: часть содержимого может отсутствовать
                    self.stats[name].failures.append(
                        f"{stage}: ответ ссылается на файл, которого нет (содержимое могло потеряться): {'; '.join(refs)}")
                    self._emit("warning", stage=stage, member=name,
                               text=f"ответ ссылается на несуществующий файл: {'; '.join(refs)}")
            except FileRefError as e:
                error = str(e)
                messages = list(base_messages) + [
                    {"role": "assistant", "content": text},
                    {"role": "user", "content": prompts.fix_json(error)},
                ]
                acc = ""
                self._call(name, stage, "retry", started,
                           detail="ответ ссылается на файл вместо содержимого — прошу вставить всё в ответ")
                entry["error"] = error
                entry["finish_reason"] = comp.finish_reason
                self._log(entry)
                attempt += 1
                continue
            except SupplementNeeded as e:  # ответ годен, не хватает части — короткая дозаявка, не переписывание
                entry["note"] = f"принят с дозаявкой: {e.what or str(e)[:200]}"
                log.info("%s%s · %s: ответ принят, дозаявка — %s", self._tag, name, stage, e.what or str(e)[:200])
                self._call(name, stage, "retry", started, detail=f"ответ принят, прошу дописать {e.what or 'недостающее'}")
                obj = e.obj
                try:
                    addon = await self._ask_model(
                        member, stage, e.schema, base_messages,
                        list(base_messages) + [{"role": "user", "content": e.supplement_prompt}], meta, None,
                        web_search, call_n, min(max_tokens, 16000), web_fetch, call_id=call_id)
                    obj = e.merge(addon)
                except (InvalidResponse, ProviderError, BudgetExceeded) as e2:
                    # дозаявка не удалась (в том числе кончились деньги или бюджет) — принимаем оплаченный ответ как
                    # есть; если дело в деньгах, заседание встанет на паузу на следующем запросе, ответ уже сохранён
                    log.warning("%s%s · %s: дозаявка не удалась (%s) — ответ принят без неё", self._tag, name, stage, e2)
                    self.stats[name].failures.append(f"{stage}: дозаявка не удалась: {str(e2)[:200]}")
                if check:
                    try:
                        obj = check(obj)  # повторная проверка уже без дозаявок (их — одна на ответ)
                    except ValueError:
                        pass
            except ValueError as e:  # pydantic.ValidationError тоже ValueError
                error = readable_error(e)
                log.warning("%s%s · %s: ответ не принят (%s)", self._tag, name, stage, error[:400])
                log.debug("%s%s · %s: начало ответа: %r … конец: %r", self._tag, name, stage, text[:600], text[-400:])
                truncated = comp.finish_reason in ("length", "max_tokens", "MAX_TOKENS")
                entry["error"] = error
                entry["finish_reason"] = comp.finish_reason
                self._log(entry)
                if truncated and continuations < self.MAX_CONTINUATIONS and comp.text.strip():
                    # Длинный ответ упёрся в лимит: просим продолжить с места остановки, а не писать заново —
                    # так работает и у моделей с жёстким потолком длины ответа (например, Perplexity).
                    continuations += 1
                    acc = text
                    messages = list(base_messages) + [
                        {"role": "assistant", "content": acc},
                        {"role": "user", "content": prompts.continue_answer()},
                    ]
                    self._call(name, stage, "retry", started,
                               detail=f"ответ длинный, {_limit_text(comp, max_tokens)} — прошу продолжить "
                                      f"с места остановки (часть {continuations + 1})")
                    continue
                acc = ""
                if truncated:
                    error = f"ответ обрезан на лимите {max_tokens} токенов даже после продолжений ({error})"
                    # потолок повторов — не ниже уже заданного лимита: иначе «удвоение» понижало его (аудит G-01)
                    max_tokens = min(max_tokens * 2, max(self.cfg.max_tokens_cap, max_tokens))
                    messages = list(base_messages) + [{"role": "user", "content": prompts.shorter_answer()}]
                    hint = "ответ слишком длинный даже после продолжений — прошу уложиться короче"
                else:
                    messages = list(base_messages) + [
                        {"role": "assistant", "content": text},
                        {"role": "user", "content": prompts.fix_json(error)},
                    ]
                    continuations = 0  # исправленный ответ пишется заново — ему снова можно продолжаться
                    hint = f"ответ не в нужном формате ({error[:120]}) — прошу модель исправить"
                if attempt < retries:
                    self._call(name, stage, "retry", started, detail=hint)
                attempt += 1
                continue
            if "search_citations" in type(obj).model_fields:  # ссылки, которые реально вернул поиск
                obj = obj.model_copy(update={"search_citations": list(getattr(comp, "citations", []) or [])})
            entry["parsed"] = obj.model_dump()
            entry["gen_id"] = comp.gen_id
            if getattr(comp, "provider", ""):  # кто ответил и как выбран — в стенограмму (диагностика)
                entry["provider"] = comp.provider
            if getattr(comp, "provider_choice", ""):
                entry["provider_choice"] = comp.provider_choice
            if getattr(comp, "first_s", None) is not None:
                entry["first_s"] = comp.first_s
            if getattr(comp, "provider_log", None):
                entry["provider_log"] = comp.provider_log
            self._log(entry)
            self._call(name, stage, "done", started, cost=round(self.stats[name].cost, 6),
                       provider=getattr(comp, "provider", "") or None, first_s=getattr(comp, "first_s", None))
            self._thought(name, stage, call_n, None)
            return obj
        self._call(name, stage, "failed", started, detail=f"некорректный ответ: {error}"[:300])
        self._thought(name, stage, call_n, None)
        if member.name not in self._format_failed and stage not in ("verdict", "describe"):
            self._format_failed.add(member.name)
            log.warning("%s%s не справился с форматом на этапе %s — на следующих этапах один запрос", self._tag,
                        member.name, stage)
        raise InvalidResponse(f"{member.name}: некорректный ответ после {retries + 1} попыт"
                              f"{'ки' if retries == 0 else 'ок'}: {error}")

    MAX_CONTINUATIONS = 4  # сколько раз можно попросить продолжить длинный ответ
    JUDGE_STAGES = {"framing", "critique", "vote", "verdict"}  # здесь — judge_temperature

    def _quorum(self, authors: int, mode: str) -> int:
        """Сколько вариантов нужно: при 4+ авторах в обсуждении и исследовании — не меньше quorum_large
        (при двух вариантах у судьи один чужой, выбор по сути делает председатель)."""
        if mode in ("debate", "research", "creative") and authors >= 4:
            return max(self.cfg.min_quorum, min(self.cfg.quorum_large, authors))  # больше, чем авторов, не бывает
        return self.cfg.min_quorum

    async def _complete(self, member: MemberConfig, messages: list, temperature: float, max_tokens: int, effort: str,
                        meta: dict[str, Any], progress: Any, extra: dict[str, Any]) -> Completion:
        return await self.client.complete(member.model, messages, temperature=temperature, max_tokens=max_tokens,
                                          reasoning_effort=None if effort == "none" else effort, meta=meta,
                                          on_progress=progress, **extra)

    SEARCH_RESERVE_USD = 0.02  # поиск в интернете на запрос — оценка сверху (у OpenRouter оплачивается отдельно)
    CHARS_PER_TOKEN = 3.0      # для оценки входа: русский текст ~2,5–3 знака на токен, английский ~4

    KEY_REFRESH_S = 300  # остаток лимита ключа уточняется не чаще раза в 5 минут (и когда он близок к концу)

    async def _check_key(self, cost_est: float) -> None:
        """Общий лимит ключа OpenRouter: остаток минус потраченное с последней сверки, минус запросы в работе у всех
        заседаний. Не хватает — пауза «лимит ключа» до того, как ключ откажет посреди этапа."""
        if not (self.cfg.key_reserve and self.key_limit):
            return
        now = time.monotonic()
        left = None if self._key_left is None else self._key_left - (self.total_cost - self._key_spent)
        if left is None or now - self._key_at > self.KEY_REFRESH_S or left < 5:
            try:
                info = await self.key_limit()
            except Exception:  # noqa: BLE001 — не узнали остаток — не мешаем работе
                info = None
            self._key_at = now
            if not info:
                self._key_left = None
                return
            self._key_left, self._key_spent = float(info["remaining"]), self.total_cost
            left = self._key_left
        others = self.shared.others() if self.shared else 0.0
        if left - others - self._reserved - cost_est < 0:
            raise KeyLimit(f"лимита ключа OpenRouter не хватает: осталось ≈${max(left, 0):.2f}, запросы в работе у всех "
                           f"заседаний ≈${others + self._reserved:.2f}, этот запрос ≈${cost_est:.2f}. Пауза — продолжите, "
                           "когда лимит обновится или его поднимут")

    def _call_estimate(self, member: MemberConfig, messages: list, max_tokens: int | None, web: bool,
                       stage: str = "") -> float:
        """Сколько может стоить этот запрос: вход по длине, выход — доля предела ответа, поиск. Цена модели — по
        каталогу; если её нет — средняя цена уже сделанных запросов (так было раньше)."""
        chars = 0
        for m in messages:
            c = m.get("content")
            chars += len(c) if isinstance(c, str) else sum(len(p.get("text", "")) for p in c or [] if isinstance(p, dict))
        fetch = 0.01 * (self.cfg.fact_check.fetch_pages if stage in ("arbitration", "recheck") else 0)
        price = self.pricing.get(member.model)
        if price is None:
            return self._unpriced_estimate(member, stage)
        limit = max_tokens or member.max_tokens or self.cfg.max_tokens or 4000
        hist = self.stage_out.get(stage)
        if hist:  # по прошлым заседаниям: обычная длина ответа на этапе с запасом (критика — на все варианты сразу)
            out = min(limit, hist * (6 if stage == "critique" else 1) * 1.5)
        else:
            out = limit * self.cfg.reserve_output_share
        # с поиском модель получает весь запрос заново на каждом шаге поиска (вход растёт в разы), а сам поиск
        # оплачивается по числу результатов (Exa ≈ $0,004 за результат)
        unlimited = self.cfg.search_unlimited and stage in ("proposal", "revision")  # авторы; не итог и не проверка
        uses = 10 if unlimited else self.cfg.search_uses  # без ограничения — резерв как на 10 поисков
        steps = 1 + uses / 2 if web else 1
        search = (max(self.SEARCH_RESERVE_USD, 0.004 * uses * self.cfg.search_results) if web else 0.0)
        return (chars / self.CHARS_PER_TOKEN * price.prompt * steps + out * price.completion + price.request
                + search + fetch)

    def _unpriced_estimate(self, member: MemberConfig, stage: str) -> float:
        """Цены модели нет (каталог не загрузился или модели в нём нет): не средняя цена прошлых запросов — итог
        председателя в разы дороже среднего, и лимит его не останавливал (аудит E-01), — а самый дорогой запрос
        этого этапа (в прошлых заседаниях или в этом); нет такого — вдвое дороже самого дорогого запроса заседания."""
        if self._pricing_expected and not self._price_warned:
            self._price_warned = True
            log.warning("%sцены модели %s нет в каталоге — резерв бюджета по прошлым запросам", self._tag, member.model)
            self._emit("warning", stage=stage, member=member.name,
                       text="цены неизвестны (каталог моделей OpenRouter недоступен или модели в нём нет) — резерв "
                            "считается по прошлым запросам, лимит может быть превышен")
        seen = [x for x in (self._stage_cost_hist.get(stage), self._stage_cost_max.get(stage)) if x]
        if seen:
            return max(seen)
        return 2 * self._max_request_cost

    def _docs_text(self) -> dict[str, str]:
        """Текст документов пользователя и описания картинок по файлам — для сверки цитат «из документов»."""
        out = {a.name: a.text for a in self.attachments if a.kind == "document" and a.text}
        out.update({str(n): str(x) for n, x in (self.image_notes or {}).items() if x})
        return out

    def _sits_out(self, m: MemberConfig, stage: str, members: list[MemberConfig]) -> bool:
        """Эксперимент пилота: председатель без своего варианта не критикует и/или не голосует (если без него
        останется хотя бы два судьи)."""
        if m.name != self.cfg.chair or not self.chair_judge or len(members) - 1 < 2:
            return False
        return (stage == "critique" and not self.cfg.chair_critiques) or (stage == "vote" and not self.cfg.chair_votes)

    def _input_gaps(self, gaps: list[str], chair: MemberConfig) -> None:
        """Председатель заметил, что вход обрезан или недоступен, — показать это пользователю."""
        for g in gaps[:5]:
            self._emit("warning", stage="framing", member=chair.name, text=f"во входе может не хватать: {g}")

    LEARN_HEADROOM = 1.25

    def learned_limit(self, member: MemberConfig, stage: str, base: int) -> int:
        """Модель в прошлых заседаниях писала на этом этапе больше предела (и дописывала продолжениями) — сразу даём
        место с запасом 25%, но не выше её потолка по каталогу. Потолок неизвестен — предел не поднимается."""
        hist = (self.model_out.get(member.model) or {}).get(stage) or 0
        ceiling = self.model_max_out.get(member.model) or 0
        want = int(hist * self.LEARN_HEADROOM)
        if not hist or not ceiling or want <= base:
            return base
        new = min(want, ceiling)
        if new > base:
            log.info("%sпредел ответа %s · %s: %d → %d (по истории модель пишет ≈%d токенов)",
                     self._tag, member.name, stage, base, new, hist)
        return max(base, new)

    def verdict_tokens(self, chair: MemberConfig) -> int | None:
        """Предел ответа председателя на итоге: длинный синтез одним ответом, без склеек из продолжений."""
        return max(chair.max_tokens or 0, self.cfg.verdict_max_tokens) or None

    def author_tokens(self, member: MemberConfig) -> int | None:
        """Предел ответа автора исследования: не меньше общего «Лимита длины ответа» из настроек (думающим моделям
        нужно место на скрытые рассуждения, а платится только написанное) и не меньше длины варианта × токенов на
        слово; личный предел участника важнее."""
        rc = self.cfg.research
        if member.max_tokens or not rc.author_tokens_per_word:
            return member.max_tokens or None
        return max(self.cfg.max_tokens or 0, rc.author_min_tokens, int(rc.max_words * rc.author_tokens_per_word))

    @staticmethod
    def _parse(schema: type[T], text: str, last_part: str | None) -> T:
        """Разбор ответа. Для продолжения пробуем склейку частей, затем — только последнюю часть
        (модель могла начать ответ заново целиком)."""
        try:
            return schema.model_validate(extract_json(text))
        except ValueError:
            if last_part is None:
                raise
            try:
                return schema.model_validate(extract_json(last_part))
            except ValueError:
                pass
            raise

    def _shuffled(self, props: dict[str, Proposal]) -> dict[str, Proposal]:
        """Варианты в случайном порядке (у каждого судьи свой): первые показанные обычно оценивают выше."""
        items = list(props.items())
        self.rng.shuffle(items)
        return dict(items)

    ATTACHMENT_STAGES = {"framing", "proposal", "critique", "revision", "verdict"}
    FILE_STAGES = {"proposal", "revision", "verdict"}  # здесь модели пишут содержательный ответ
    VOTE_DOC_CHARS = 20_000  # документы до такого объёма передаются и на голосование

    def can_see(self, member: MemberConfig) -> bool:
        return self.vision.get(member.model) is not False

    def _with_attachments(self, member: MemberConfig, stage: str, prompt: str) -> str | list[dict[str, Any]]:
        """Добавляет к запросу вложения: текст документов и картинки (или их описание для «незрячих»)."""
        sees = self.can_see(member)
        parts: list[dict[str, Any]] = []
        if stage == "vote":
            # голосующие видят и документы, если они небольшие (большие — дорого, их уже разобрали на критике)
            docs = [a for a in self.attachments if a.kind == "document"]
            if docs and sum(len(a.text) for a in docs) <= self.VOTE_DOC_CHARS:
                extra = [documents_block(self.attachments)]
            elif docs:  # указатель на первоисточник: условия из документа уже в списке требований (аудит №11)
                names = ", ".join(f"{a.name} ({len(a.text)} chars)" for a in docs)
                extra = [f"The user attached documents that are too long to repeat at this stage: {names}. The authors "
                         "and critics read them in full; the hard requirements and conditions listed below were taken "
                         "from the question AND these documents — judge the proposals against them."]
            else:
                extra = []
        elif (self.attachments or self.history) and stage in self.ATTACHMENT_STAGES:
            extra = [x for x in (prompts.history_block(self.history), documents_block(self.attachments),
                                 images_note(self.attachments, self.image_notes, sees)) if x]
            parts = image_parts(self.attachments) if sees else []
        else:
            extra = []
        # Общее для всех этапов начало (вложения + вопрос) идёт первым — его кэширует провайдер.
        head = self.head if self.head and prompt.startswith(self.head) else ""
        if CACHE_SPLIT in prompt:  # запрос сам отметил общее начало (например, одинаковое у всех объектов «Отбора»)
            head, _, tail = prompt.partition(CACHE_SPLIT)
            head += "\n\n"
            prompt = head + tail
        shared = "\n\n".join(extra + ([head] if head else []))
        rest = prompt[len(head):] if head else prompt
        if not shared:
            return prompt if not parts else [{"type": "text", "text": prompt}, *parts]
        if self._explicit_cache(member) and len(shared) >= self.CACHE_MIN_CHARS:
            # Claude и Gemini кэшируют только по явной метке: отмечаем конец общего начала
            return [{"type": "text", "text": shared, "cache_control": {"type": "ephemeral"}},
                    {"type": "text", "text": rest}, *parts]
        text = shared + ("" if head else "\n\n") + rest
        return text if not parts else [{"type": "text", "text": text}, *parts]

    CACHE_MIN_CHARS = 4000  # меньше ~1024 токенов провайдеры не кэшируют

    @staticmethod
    def _explicit_cache(member: MemberConfig) -> bool:
        return member.model.startswith(("anthropic/", "google/"))

    async def _describe_images(self, members: list[MemberConfig], question: str) -> None:
        """Если среди участников есть модели без зрения — одна из «зрячих» описывает картинки текстом."""
        images = [a for a in self.attachments if a.kind == "image"]
        if not images or all(self.can_see(m) for m in members):
            return
        seers = [m for m in members if self.can_see(m)]
        chair = next((m for m in seers if m.name == self.cfg.chair), None)
        describer = chair or (seers[0] if seers else None)
        if describer is None:
            self._emit("member_failed", stage="describe", member="—",
                       error="ни одна модель совета не умеет смотреть на изображения — картинки будут пропущены")
            return
        self._emit("stage", stage="describe", title="Описание изображений для моделей без зрения")
        names = [a.name for a in images]
        try:
            # картинки передаём напрямую: этап describe не входит в ATTACHMENT_STAGES
            notes = await self._ask(describer, "describe", "", ImageNotes,
                                    meta={"images": names}, content=[{"type": "text", "text": prompts.describe_images(question, names)},
                                                                     *image_parts(images)])
        except (ProviderError, InvalidResponse) as e:
            if isinstance(e, OutOfCredits):
                raise
            self._emit("member_failed", stage="describe", member=describer.name, error=str(e))
            return
        by_name = {n.name: n.description for n in notes.images}
        # по имени файла; по порядку — только если модель переименовала все картинки и описала каждую (аудит 10.12:
        # описание второй картинки доставалось первой, когда первую модель пропустила)
        known = {a.name for a in images}
        by_order = len(notes.images) == len(images) and not any(n.name in known for n in notes.images)
        for i, a in enumerate(images):
            self.image_notes[a.name] = by_name.get(a.name) or (notes.images[i].description if by_order else "")
        self.image_notes_by = describer.name
        self._emit("image_notes", by=describer.name, notes=self.image_notes)

    async def _parallel(self, stage: str, jobs: dict[str, Awaitable[T]]) -> dict[str, T]:
        """Запускает запросы параллельно; упавшие участники выбывают из этапа, бюджет — останавливает всё."""
        names = list(jobs)
        results = await asyncio.gather(*jobs.values(), return_exceptions=True)
        ok: dict[str, T] = {}
        for name, res in zip(names, results):
            if isinstance(res, (BudgetExceeded, OutOfCredits)):
                raise res  # бюджет или деньги кончились — заседание приостанавливается целиком
            if isinstance(res, (ProviderError, InvalidResponse)):
                self.stats[name].failures.append(f"{stage}: {res}")
                self._emit("member_failed", stage=stage, member=name, error=str(res))
            elif isinstance(res, BaseException):
                self.stats[name].failures.append(f"{stage}: {res!r}")
                self._emit("member_failed", stage=stage, member=name, error=repr(res))
            else:
                ok[name] = res
                self._emit("member_done", stage=stage, member=name, result=res)
        if names and not ok and stage != "proposal":  # у предложений своя проверка кворума
            # Не ответил никто — причина общая (сеть, ключ, провайдер), а не в отдельных моделях: идти дальше
            # вхолостую бессмысленно. Заседание встаёт на паузу; при продолжении этап спросят заново.
            first = next((str(r) for r in results if isinstance(r, BaseException)), "")
            raise CouncilError(f"на этапе «{self.STAGE_TITLE.get(stage, stage)}» не ответил ни один участник: {first[:300]}")
        return ok

    def _n_proposers(self) -> int:
        members = self.cfg.active_members
        return len([m for m in members if m.name != self.cfg.chair]) if self.chair_judge else len(members)

    def _labels(self, got: dict[str, Any]) -> dict[str, str]:
        """Случайные метки вариантов; при «доделке» из архива прежние варианты сохраняют свои метки."""
        labels = assign_labels(list(got), self.rng)
        if self.forced_labels:
            labels = {l: n for l, n in self.forced_labels.items() if n in got}
            free = [c for c in string.ascii_uppercase if c not in self.forced_labels]
            fresh = [n for n in got if n not in labels.values()]
            self.rng.shuffle(fresh)
            labels.update(zip(free, fresh))
            labels = dict(sorted(labels.items()))
        return labels

    STAGE_TITLE = {"critique": "Критика", "revision": "Доработка", "vote": "Голосование", "factcheck": "Проверка фактов"}

    # ------------------------------------------------------------------ main flow

    async def run(
        self,
        question: str,
        *,
        criteria: list[str] | None = None,
        options: list[str] | None = None,
        context: str | None = None,
        mode: Mode | None = None,
        rounds: int | None = None,
        attachments: list[Attachment] | None = None,
        history: list[dict[str, Any]] | None = None,
        followup_of: str = "",
        conditions: list[str] | None = None,
        search_area: str = "",
    ) -> SessionResult:
        """Заседание целиком (см. _run). Любая остановка — пауза, бюджет, сбой, ручная — записывается в журнал
        прогона с причиной и этапом; итог получает журнал прогона (версия, настройки без ключей, входы, этапы)."""
        try:
            res = await self._run(question, criteria=criteria, options=options, context=context, mode=mode,
                                  rounds=rounds, attachments=attachments, history=history, followup_of=followup_of,
                                  conditions=conditions, search_area=search_area)
        except BaseException as e:
            self._note_stop(e)
            raise
        res.run = self.run_log()
        return res

    def _note_stop(self, exc: BaseException) -> None:
        from . import runlog
        try:
            reason, message = runlog.stop_of(exc)
            self.last_stop = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "reason": reason,
                              "text": runlog.stop_text(reason), "message": str(message or "")[:500],
                              "stage": self.stage_now, "spent": round(self.total_cost, 6)}
            self.journal.stop(self.last_stop)
        except Exception:  # noqa: BLE001 — журнал прогона не должен заменять настоящую причину остановки
            log.exception("%sпричина остановки не записана", self._tag)

    def run_log(self, stopped: bool = False) -> dict[str, Any]:
        """Журнал прогона: для итога (stopped=False) или для записи прерванного заседания (последняя остановка)."""
        from . import runlog
        fin = None
        if stopped and self.last_stop:
            fin = {k: self.last_stop.get(k) for k in ("at", "reason", "text", "message", "stage")}
        return runlog.build(cfg=self.cfg, inputs_now=self.inputs, journal=self.journal, transcript=self.transcript,
                            replayed=self.replayed, input_changes=self.input_changes, finish=fin)

    def _setup_warnings(self, mode: str) -> None:
        """Состав совета, который портит итог или расход (аудит G-02, G-04, B-05). Заседание не останавливается —
        предупреждение видно в ленте и в отчёте."""
        members = self.cfg.active_members
        if mode == "selection":
            return
        if self.cfg.devil_advocate and self.cfg.devil_advocate == self.cfg.chair:
            self._emit("warning", stage="setup", member=self.cfg.chair,
                       text=f"председатель {self.cfg.chair} — он же адвокат дьявола: пишет нарочно спорный вариант и "
                            "сам подводит итог. Назначьте адвокатом другого участника (Настройки → Участники)")
        web = [m.name for m in members if m.web_search]
        if len(members) > 2 and len(web) == len(members):
            self._emit("warning", stage="setup", member="",
                       text=f"поиск в интернете включён у всех участников ({len(web)}) — каждый поиск оплачивается "
                            "отдельно, расход заметно выше; обычно хватает одного-двух участников с поиском")
        if len(members) == 2 and mode in ("debate", "quick", "creative", "research"):
            self._emit("warning", stage="setup", member="",
                       text="в совете 2 участника — каждый голосует только за чужой вариант, поэтому итог будет "
                            "«Предварительным». Для окончательного итога включите 3 участников или больше")

    def _check_inputs(self, fp: dict[str, Any]) -> None:
        """Совместимость с прошлым запуском: входные данные изменились — прежние ответы по номеру обращения не
        подставляются (годится только точно совпавший запрос). Запуск — в журнал прогона."""
        from . import runlog
        self.inputs = fp
        prev = self.journal.prior_inputs()
        self.input_changes = runlog.changes(prev, fp)
        if self.input_changes:
            self.journal.drop_loose()
            text = "; ".join(self.input_changes)
            log.warning("%sвходные данные изменились с прошлого запуска (%s) — прежние ответы подставляются только "
                        "при точном совпадении запроса", self._tag, text)
            self._emit("warning", stage="inputs", member="",
                       text=f"входные данные изменились с прошлого запуска: {text} — прежние ответы не подставляются, "
                            "кроме точно совпавших запросов")
        snap = runlog.settings(self.cfg)
        self.journal.start({"at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                            "program": runlog.program(), "settings_hash": runlog._h(snap), "settings": snap,
                            "inputs": fp, "input_changes": self.input_changes,
                            "replayable": self.journal.replayable + len(self.journal.loose)})

    async def _run(
        self,
        question: str,
        *,
        criteria: list[str] | None = None,
        options: list[str] | None = None,
        context: str | None = None,
        mode: Mode | None = None,
        rounds: int | None = None,
        attachments: list[Attachment] | None = None,
        history: list[dict[str, Any]] | None = None,
        followup_of: str = "",
        conditions: list[str] | None = None,
        search_area: str = "",
    ) -> SessionResult:
        """history — предыдущие вопросы и решения (для уточняющего вопроса), от старых к новым; conditions —
        обязательные условия из отдельного поля формы (этап Е): входят в требования первыми и дословно;
        search_area — где искать (страны, источники, площадки): идёт в контекст задания, «Отбору» — в каждый поиск."""
        from . import runlog
        self._check_inputs(runlog.inputs(question, criteria=criteria, options=options, context=context,
                                         conditions=conditions, search_area=search_area, history=history,
                                         attachments=attachments))
        self.user_conditions = clean_conditions(conditions)
        self.search_area = " ".join((search_area or "").split())[:MAX_AREA]
        if self.search_area:
            context = "\n\n".join(x for x in [(context or "").strip(), f"{AREA_LINE}: {self.search_area}"] if x)
        mode = "evaluate" if options else (mode or self.cfg.mode)
        if mode == "evaluate" and not options:
            raise CouncilError("для режима evaluate нужны варианты (--option или --options-file)")
        rounds = self.cfg.debate_rounds if rounds is None else rounds
        self._setup_warnings(mode)
        started = datetime.now(timezone.utc).isoformat(timespec="seconds")
        t0 = time.monotonic()
        members = self.cfg.active_members
        chair = self.cfg.member(self.cfg.chair)

        self.attachments = list(attachments or [])
        self.history = list(history or [])
        if self.history:
            self._emit("followup", of=followup_of, thread=self.history)
        if self.attachments:
            self._emit("attachments", items=[a.meta() for a in self.attachments],
                       blind=[m.name for m in members if not self.can_see(m)])
            await self._describe_images(members, question)

        if not options and not self.cfg.chair_proposes:
            if len([m for m in members if m.name != chair.name]) >= self.cfg.min_quorum:
                self.chair_judge = True

        # Каждый режим — свой файл в council/modes/: debate, quick, evaluate (общие этапы — common), research
        from .modes import creative, debate, evaluate, quick
        common = {"criteria": criteria, "context": context, "followup_of": followup_of, "started": started, "t0": t0}
        if mode == "research":
            res = await self._run_research(question, **common)
        elif mode == "selection":
            from .modes import selection
            res = await selection.run(self, question, **common)
        elif mode == "evaluate":
            res = await evaluate.run(self, question, options=options or [], **common)
        elif mode == "quick":
            res = await quick.run(self, question, **common)
        elif mode == "creative":
            res = await creative.run(self, question, **common)
        else:
            res = await debate.run(self, question, rounds=rounds, **common)
        # экран решения (этап Г2): статус итога, допуск, что может изменить выбор — из того же словаря, что в архиве
        from .decision import summarize
        dec = summarize(res.to_dict())
        if dec:
            self._emit("decision", **dec)
        return res

    # ------------------------------------------------------------------ режим «Исследование» — council/modes/research.py

    async def _run_research(self, question: str, *, criteria: list[str] | None, context: str | None,
                            followup_of: str, started: str, t0: float) -> SessionResult:
        from .modes import research as mode
        return await mode.run(self, question, criteria=criteria, context=context, followup_of=followup_of,
                              started=started, t0=t0)

    # Обёртки для пилота («переиграть проверку») и тестов — сам код в council/modes/research.py
    def _ledger(self, R: Any, selected: list[dict[str, Any]], results: list[Any], rc: Any,
                deferred: list[dict[str, Any]]) -> dict[str, Any]:
        from .modes import research as mode
        return mode.make_ledger(self, R, selected, results, rc, deferred)

    async def _links(self, R: Any, ledger: dict[str, Any], rc: Any) -> None:
        from .modes import research as mode
        await mode.check_links(self, R, ledger, rc)

    async def _search(self, R: Any, question: str, as_of: str, scope: str, selected: list[dict[str, Any]], rc: Any,
                      stage: str, *, recheck: bool = False, missions: int | None = None) -> list[Any]:
        from .modes import research as mode
        return await mode.search(self, R, question, as_of, scope, selected, rc, stage, recheck=recheck, missions=missions)

    async def _fact_check(self, question: str, proposals: dict[str, Proposal], rows: list[TallyRow]) -> dict[str, dict]:
        from .modes import common
        return await common.fact_check(self, question, proposals, rows)


FACT_CHECKER = "факт-чек"


def same_model(a: str, b: str) -> bool:
    """Та же модель: id совпадают, в том числе с точностью до вариантов (…:online, дата версии в конце)."""
    def base(x: str) -> str:
        return re.sub(r"-\d{4}-?\d{2}-?\d{2}$|-\d{8}$", "", x.split(":")[0].strip().lower())
    return base(a) == base(b)
STATUS_ALIASES = {
    "confirmed": "confirmed", "true": "confirmed", "verified": "confirmed", "supported": "confirmed",
    "подтверждено": "confirmed", "подтверждён": "confirmed", "верно": "confirmed",
    "refuted": "refuted", "false": "refuted", "incorrect": "refuted", "wrong": "refuted",
    "опровергнуто": "refuted", "неверно": "refuted", "ложно": "refuted",
    "user_doc": "user_doc", "user_provided": "user_doc", "from_user_doc": "user_doc", "user": "user_doc",
    "из документов пользователя": "user_doc",
}


POSITION_ALIASES = {"kept": "kept", "keep": "kept", "same": "kept", "сохранена": "kept", "сохранил": "kept",
                    "improved": "improved", "refined": "improved", "strengthened": "improved", "доработана": "improved",
                    "switched": "switched", "changed": "switched", "replaced": "switched", "сменена": "switched"}


MIN_LETTERS = 10           # меньше — это не ответ, а заглушка («**url:** **date:**»); настоящие — тысячи букв
MIN_LETTERS_COMPACT = 10
PLACEHOLDER_RE = re.compile(r"complete markdown answer|the full (revised )?answer|full answer here|your answer here|"
                            r"short descriptive title|^\W*(\.\.\.|…)\W*$", re.I | re.S)


def _short(data: dict[str, Any], limit: int = 600) -> str:
    """Краткий вид события для журнала: без длинных текстов вариантов."""
    import json as _json
    try:
        t = _json.dumps(data, ensure_ascii=False, default=lambda o: getattr(o, "model_dump", lambda: str(o))())
    except (TypeError, ValueError):
        t = str(data)
    return t if len(t) <= limit else t[:limit] + f"… (+{len(t) - limit} зн.)"


def _letters(text: str) -> int:
    return len(re.findall(r"[^\W\d_]", text or ""))


def _is_placeholder(text: str) -> bool:
    t = (text or "").strip()
    return bool(PLACEHOLDER_RE.search(t)) and _letters(t) < 400


def has_answer(text: str, need: int = 3) -> bool:
    """Ответ по существу: не заглушка и хотя бы need букв — или число. Короткий точный ответ («391», «2,5 млн»)
    тоже ответ, его нельзя отклонять как пустой (аудит 13.12, Q1)."""
    t = (text or "").strip()
    return bool(t) and not _is_placeholder(t) and (_letters(t) >= need or bool(re.search(r"\d", t)))


def _unclosed(text: str) -> bool:
    """В конце ответа остался незакрытый JSON-объект (скобки вне строк не сходятся)."""
    depth, in_str, esc = 0, False, False
    for ch in text:
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth = max(0, depth - 1)
    return depth > 0 or in_str


MAX_USER_CONDITIONS = 30
MAX_AREA = 300
AREA_LINE = "Где искать (задано пользователем; искать в первую очередь здесь)"


def clean_conditions(items: list[str] | None) -> list[str]:
    """Условия из поля формы: по одному в строке, без пустых, повторов и маркеров списка; до 30."""
    out: list[str] = []
    for raw in items or []:
        for line in str(raw or "").splitlines():
            t = re.sub(r"^\s*(?:[-*•–]|\d{1,2}[.)])\s*", "", line).strip()
            if t and t.casefold() not in {x.casefold() for x in out}:
                out.append(t[:500])
    return out[:MAX_USER_CONDITIONS]


def merge_user_conditions(reqs: list[str], kinds: list[str], user: list[str]) -> tuple[list[str], list[str]]:
    """Условия пользователя — первыми и дословно, вид «условие»; требования из постановки модели — за ними, без
    точных повторов. Постановка не может убрать, смягчить или переформулировать условие пользователя: даже если
    председатель не ответил или выделил другое, условие из поля формы проверяется (приёмка аудита 13.12, п. 1)."""
    if not user:
        return list(reqs), list(kinds)
    key = lambda s: " ".join(re.sub(r"[^\w]+", " ", str(s).casefold().replace("ё", "е")).split())  # noqa: E731
    have = {key(u) for u in user}
    kinds = list(kinds) + ["condition"] * (len(reqs) - len(kinds))
    rest = [(r, k) for r, k in zip(reqs, kinds) if key(r) not in have]
    return list(user) + [r for r, _ in rest], ["condition"] * len(user) + [k for _, k in rest]


def check_substance(p: Proposal, *, previous: Proposal | None = None, compact: bool = False,
                    need: int | None = None) -> Proposal:
    """Отсеивает «пустышки»: модель вернула заглушку из образца формата («...», «complete Markdown answer»)
    или посторонние поля вместо ответа. Такой ответ возвращается модели с объяснением, а не принимается.
    Доработка, потерявшая почти весь текст, тоже не принимается — иначе она затрёт хороший вариант."""
    need = need or (MIN_LETTERS_COMPACT if compact else MIN_LETTERS)
    if not has_answer(p.summary, need):
        raise ValueError('"summary" is empty or a placeholder copied from the format example ("...") — write your '
                         "complete answer in it")
    if not has_answer(p.title, 2):
        raise ValueError('"title" is a placeholder — give a short descriptive title of your proposal')
    if previous is not None:
        before, after = _letters(previous.summary), _letters(p.summary)
        if before > 1500 and after < before * 0.3:
            raise ValueError(f'the revised "summary" lost most of the content ({before} → {after} letters): keep '
                             "your full answer and revise it, do not shorten it to a fragment")
    return p


def _normalize_revision(r: Revision) -> Revision:
    pos = POSITION_ALIASES.get(str(r.position).strip().lower().split()[0] if str(r.position).strip() else "", "improved")
    return r.model_copy(update={"position": pos})


def _limit_text(comp: Any, max_tokens: int) -> str:
    """Во что упёрся длинный ответ: в лимит из настроек или раньше — в потолок самой модели."""
    got = int(getattr(comp, "completion_tokens", 0) or 0)
    if 0 < got < max_tokens * 0.9:
        return f"модель остановилась на {got} токенах — это её собственный предел"
    return f"упёрся в лимит {max_tokens} токенов"


def readable_error(e: Exception) -> str:
    """Понятное описание ошибки разбора: какие поля не так (вместо «2 validation errors for Proposal»)."""
    errors = getattr(e, "errors", None)
    if callable(errors):
        try:
            items = errors()
        except Exception:  # noqa: BLE001
            items = []
        parts = []
        for it in items[:5]:
            loc = ".".join(str(x) for x in it.get("loc", ())) or "answer"
            got = it.get("input")
            kind = type(got).__name__ if got is not None else "nothing"
            parts.append(f"field '{loc}': {it.get('msg', '')}" + (f" (got {kind})" if it.get("type") != "missing" else ""))
        if parts:
            return "; ".join(parts)[:500]
    text = str(e)
    return text.splitlines()[0][:500] if text else repr(e)


def normalize_status(raw: str) -> str:
    return STATUS_ALIASES.get(str(raw).strip().lower(), "unclear")


IDEAS_PER_LABEL = 3
IDEAS_MAX = 15


def _idea_key(text: str) -> str:
    return re.sub(r"\W+", " ", text.lower()).strip()


def _spread_ideas(per_label: dict[str, list[dict[str, Any]]], *, per_cap: int = IDEAS_PER_LABEL,
                  total: int = IDEAS_MAX) -> list[dict[str, Any]]:
    """Места в перечне для председателя (аудит 13.12, №07/08): сначала по одной идее от каждого варианта, затем вторые —
    раньше варианты шли по алфавиту по три, и последним (G, H) мест не оставалось. Внутри варианта — по поддержке
    (сколько критиков или голосующих назвали), затем по порядку. Всё, что сверх предела, тоже в списке — с отметкой
    "listed": False (председателю не показывается, в отчёте — «не рассмотрена: сверх предела перечня»)."""
    queues = {lb: sorted(items, key=lambda i: -len(i["by"])) for lb, items in sorted(per_label.items())}
    listed: list[dict[str, Any]] = []
    depth = 0
    while len(listed) < total and depth < per_cap:
        round_ = [q[depth] for q in queues.values() if depth < len(q)]
        if not round_:
            break
        round_.sort(key=lambda i: -len(i["by"]))  # неполный круг — сначала идеи с большей поддержкой
        listed += round_[:total - len(listed)]
        depth += 1
    seen = {id(i) for i in listed}
    over = [i for q in queues.values() for i in q if id(i) not in seen]
    out = [{**i, "listed": True} for i in listed] + [{**i, "listed": False} for i in over]
    return [{"id": f"I{n}", **{k: v for k, v in i.items() if k != "id"}} for n, i in enumerate(out, 1)]


def listed_ideas(ideas: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Идеи, по которым решает председатель (старые архивы — без отметки: все)."""
    return [i for i in ideas if i.get("listed", True)]


def ideas_from_ballots(ballots: dict[str, Ballot], exclude: set[str], valid: set[str]) -> list[dict[str, Any]]:
    """«Быстрый ответ»: критики нет — ценное из вариантов не на первом месте называют голосующие. Места — по кругу
    между вариантами, а не по порядку голосующих (№07/08)."""
    per_label: dict[str, dict[str, dict[str, Any]]] = {}
    for voter, b in sorted(ballots.items()):
        for k in b.keep_from_others:
            label = k.get("label") or ""
            if label in exclude or (label and label not in valid):
                continue
            key = _idea_key(k["idea"])
            if not key:
                continue
            d = per_label.setdefault(label or "?", {})
            if key in d:
                if voter not in d[key]["by"]:
                    d[key]["by"].append(voter)
            else:
                d[key] = {"label": label or "?", "idea": k["idea"], "by": [voter]}
    return _spread_ideas({lb: list(d.values()) for lb, d in per_label.items()}, per_cap=IDEAS_MAX)


def collect_ideas(critiques: dict[str, CritiqueSet], exclude: set[str] = frozenset()) -> list[dict[str, Any]]:
    """Идеи «стоит сохранить» из критики: по каждому варианту (кроме лидера), поровну от разных критиков (первая идея
    каждого критика, потом вторые…), без повторов; места в перечне — по кругу между вариантами (_spread_ideas).
    Возвращает [{"id": "I1", "label": "B", "idea": "…", "by": [критики], "listed": True}]."""
    per_label: dict[str, list[tuple[str, list[str]]]] = {}
    for critic, cs in sorted(critiques.items()):
        for r in cs.reviews:
            if r.label in exclude:
                continue
            items = [k.strip() for k in r.keep if k and k.strip()]
            if items:
                per_label.setdefault(r.label, []).append((critic, items))
    picked_by_label: dict[str, list[dict[str, Any]]] = {}
    for label, lists in per_label.items():
        picked: dict[str, dict[str, Any]] = {}
        for depth in range(max(len(x[1]) for x in lists)):  # по кругу: первая идея каждого критика, потом вторая…
            for critic, items in lists:
                if depth >= len(items):
                    continue
                key = _idea_key(items[depth])
                if not key:
                    continue
                if key in picked:
                    if critic not in picked[key]["by"]:
                        picked[key]["by"].append(critic)
                else:
                    picked[key] = {"label": label, "idea": items[depth], "by": [critic]}
        picked_by_label[label] = list(picked.values())
    return _spread_ideas(picked_by_label)


DECISION_WORDS = {"included": "included", "include": "included", "accepted": "included", "used": "included",
                  "yes": "included", "включена": "included", "включено": "included", "взята": "included",
                  "rejected": "rejected", "reject": "rejected", "not included": "rejected", "no": "rejected",
                  "отклонена": "rejected", "отклонено": "rejected",
                  "deferred": "deferred", "defer": "deferred", "postponed": "deferred", "later": "deferred",
                  "отложена": "deferred", "отложено": "deferred", "на потом": "deferred",
                  "not_addressed": "not_addressed", "not addressed": "not_addressed"}
_IDEA_INC = re.compile(r"^\W*(includ|accept|used|adopt|partial|integrat|включ|взят|учт[её]н|использ|частичн)", re.I)
_IDEA_REJ = re.compile(r"^\W*(reject|declin|discard|not\s+(?:includ|used|adopt)|отклон|отброш|не\s+(?:включ|взят|использ))",
                       re.I)
_IDEA_DEF = re.compile(r"^\W*(defer|postpon|later|pending|hold|отлож|на\s+потом|позже|потом)", re.I)


def idea_word(raw: str) -> str:
    """Решение председателя по идее — только известные: включена, отклонена, отложена (и явное «не рассмотрена»).
    Остальное («unsure», пусто, «maybe») — не решено: раньше оно становилось «включена», а «не рассмотрена» с
    причиной — «отклонена» (аудит 13.12, №07/08)."""
    t = str(raw or "").strip().lower()
    if t in DECISION_WORDS:
        return DECISION_WORDS[t]
    for word, rx in (("rejected", _IDEA_REJ), ("deferred", _IDEA_DEF), ("included", _IDEA_INC)):
        if rx.search(t):
            return word
    return ""


def normalize_ideas(decisions: list, ids: list[str], *, strict: bool) -> list:
    """Решение по каждой идее; strict — пропущенные идеи, неизвестное решение, «отклонена» без причины и «включена»
    без указания, где использована, — ошибка ответа (председатель ответит заново); иначе (последняя попытка) не
    решённое отмечается «не рассмотрена», чтобы не потерять всё решение."""
    from .schemas import IdeaDecision
    if not ids:
        return []
    got: dict[str, IdeaDecision] = {}
    unknown: list[str] = []
    for d in decisions:
        m = re.search(r"\d+", d.id or "")
        key = f"I{m.group(0)}" if m else ""
        if key not in ids or key in got:
            continue
        word = idea_word(d.decision)
        if not word or word == "not_addressed":
            unknown.append(key)
            word = "not_addressed"
        got[key] = d.model_copy(update={"id": key, "decision": word, "reason": d.reason.strip()})
    missing = [i for i in ids if i not in got]
    no_reason = [k for k, d in got.items() if d.decision == "rejected" and not d.reason]
    no_place = [k for k, d in got.items() if d.decision == "included" and not d.reason]
    if strict and (missing or no_reason or unknown or no_place):
        parts = []
        if missing:
            parts.append(f'"ideas" must contain a decision for every idea; missing: {", ".join(missing)}')
        if unknown:
            parts.append(f'"decision" must be "included", "rejected" or "deferred": {", ".join(unknown)}')
        if no_reason:
            parts.append(f'rejected ideas need a specific "reason": {", ".join(no_reason)}')
        if no_place:
            parts.append(f'included ideas need a "reason" saying where in the answer they are used: {", ".join(no_place)}')
        raise ValueError("; ".join(parts))
    return [got.get(i) or IdeaDecision(id=i, decision="not_addressed") for i in ids]


def _critique_notes(critiques: dict[str, CritiqueSet], per_label: int = 6) -> str:
    """Главное из критики для председателя, по каждому варианту.

    Сначала замечания ВСЕХ рецензентов — по кругу (первое замечание каждого раньше вторых), нарушения условий
    («VIOLATES Rn») впереди, без повторов; затем сильные стороны. Раньше брались по два пункта подряд, и список
    обрывался на третьем рецензенте: серьёзное замечание пятого до председателя не доходило (аудит 13.12, №05).
    """
    def norm(x: str) -> str:
        return " ".join(str(x).casefold().split())

    def round_robin(lists: list[list[str]], limit: int) -> list[str]:
        out: list[str] = []
        times: dict[str, int] = {}
        for i in range(max((len(x) for x in lists), default=0)):
            for items in lists:
                if i < len(items):
                    k = norm(items[i])
                    times[k] = times.get(k, 0) + 1
                    if times[k] == 1 and len(out) < limit:
                        out.append(items[i])
        return [x + (f" ({times[norm(x)]} reviewers)" if times[norm(x)] > 1 else "") for x in out]

    weak: dict[str, list[list[str]]] = {}
    strong: dict[str, list[list[str]]] = {}
    for cs in critiques.values():
        for r in cs.reviews:
            weak.setdefault(r.label, []).append([str(w).strip()[:400] for w in r.weaknesses if str(w).strip()][:3])
            strong.setdefault(r.label, []).append([str(x).strip()[:300] for x in r.strengths if str(x).strip()][:2])
    lines = []
    for label in sorted(weak):
        w = round_robin(weak[label], max(per_label * 2, 3 * len(weak[label])))
        w.sort(key=lambda x: not x.upper().startswith("VIOLATES"))  # нарушения условий — первыми
        items = [f"- {x}" for x in w] + [f"+ {x}" for x in round_robin(strong[label], 4)]
        lines.append(f"{label}:\n  " + "\n  ".join(items))
    return "\n".join(lines)
