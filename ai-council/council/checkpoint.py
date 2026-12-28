"""Приостановка и продолжение заседаний.

Пока заседание идёт, на диске лежит его «паспорт» (`runs/paused/<id>/session.json`: настройки, вопрос, вложения,
зерно случайности) и журнал (`journal.jsonl`): каждый готовый ответ модели и каждый потраченный цент записываются
сразу. Если заседание прервалось — кончился бюджет или деньги на OpenRouter, сбой, перезапуск сервера при
обновлении, — его можно продолжить: оно проходит те же шаги заново, но уже полученные ответы берутся из журнала
бесплатно и мгновенно, а платные запросы идут только туда, где ответа ещё нет. Потраченные деньги не теряются.

После успешного завершения папка удаляется: заседание уже в архиве.
"""
from __future__ import annotations

import hashlib
import json
import logging
import random
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .attachments import Attachment, load_from_dir, save_files
from .config import CouncilConfig

log = logging.getLogger("council.checkpoint")

PAUSED_DIR = "paused"
SPEC = "session.json"
JOURNAL = "journal.jsonl"
LOCK = ".lock"

# почему заседание стоит
REASON_TEXT = {
    "budget": "достигнут лимит бюджета заседания",
    "credits": "на балансе OpenRouter кончились деньги",
    "key_limit": "API-ключ OpenRouter не пускает дальше (лимит расходов ключа или неверный ключ)",
    "stopped": "остановлено вручную",
    "error": "сбой",
    "interrupted": "прервано перезапуском программы (например, при обновлении)",
    "retry": "остановлено после этапа, чтобы повторить модели, которые не ответили",
    "review": "ждёт вашей проверки (режим «Отбор»)",
}


def call_key(*parts: Any) -> str:
    """Отпечаток запроса к модели: тот же запрос при продолжении — тот же ответ из журнала."""
    raw = json.dumps(parts, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class Journal:
    """Журнал заседания: потраченные деньги, записи стенограммы, готовые ответы и окончательные сбои участников."""

    def __init__(self, path: Path | None) -> None:
        self.path = path
        self.results: dict[str, dict[str, Any]] = {}
        self.failures: dict[str, str] = {}
        self.costs: list[dict[str, Any]] = []
        self.transcript: list[dict[str, Any]] = []
        # Ответы из стенограммы архивного заседания (для «доделать»): (этап, участник, номер обращения) -> ответ
        self.loose: dict[tuple[str, str, int], dict[str, Any]] = {}
        self.loose_model: dict[tuple[str, str, int], str] = {}  # какая модель дала этот ответ
        self.loose_objects: dict[tuple[str, str, int], list] = {}  # для какой пачки кандидатов был ответ
        # «Вернуться к этапу»: этапы, ответы которых по номеру обращения не подставляются (вход мог измениться —
        # годится только точное совпадение запроса); забытые этапы спрашиваются заново
        # (Ответы, полученные ПОСЛЕ возврата, снова подставляются и по номеру — иначе после «поиск заново» и
        # обновления программы поиск оплачивался бы ещё раз; 17.11 «отсев заново» перезапустил поиск.)
        self.strict: set[str] = set()
        self._cutoff: dict[str, int] = {}  # этап -> сколько записей стенограммы было на момент возврата
        # находки поиска и чтения списков из прежних запусков (в т. ч. забытых возвратом): компания, однажды
        # найденная, не теряется при повторном поиске (17.11 Penglai, Porshealth, 晨光 были найдены, а после
        # повторного поиска пропали)
        self.prior_finds: list[dict[str, Any]] = []
        self._key_stage: dict[str, str] = {}
        # журнал прогона (этап З): запуски (версия программы, настройки без ключей, отпечаток входов) и остановки
        self.runs: list[dict[str, Any]] = []
        self.stops: list[dict[str, Any]] = []
        # записи стенограммы, полученные на других входных данных (до сброса): для подстановки не годятся
        self._stale: set[int] = set()
        self._was_reset = False
        # внешние данные заседания (реестр рынка, прежние заседания, выбор моделей по каталогу): получены один раз —
        # при продолжении и возврате к этапу те же, иначе запросы расходятся с сохранёнными и оплачиваются заново
        self.memos: dict[str, dict[str, Any]] = {}
        if path is not None and path.is_file():
            self._load()
            self._close_tail()
        loose = (path.parent / "archive_transcript.json") if path is not None else None
        if loose is not None and loose.is_file() and not self._was_reset:  # сброс: архив — на других входных данных
            try:  # стенограмма архива — раньше любого возврата: этапы, к которым возвращались, из неё не берём
                self.load_transcript([e for e in json.loads(loose.read_text(encoding="utf-8", errors="replace"))
                                      if not (isinstance(e, dict) and e.get("stage") in self._cutoff)])
            except ValueError:
                pass
        # Ответы из собственной стенограммы журнала — запасной путь, если точный отпечаток запроса не совпал:
        # после обновления программы тексты запросов меняются, и без этого продолжение начиналось бы заново.
        # Ответы этапа, полученные ДО возврата к нему, — не подставляем (вход мог измениться), после — да.
        if self.transcript:
            self.load_transcript([e for i, e in enumerate(self.transcript) if id(e) not in self._stale
                                  and i >= self._cutoff.get(e.get("stage", "") if isinstance(e, dict) else "", 0)])

    def _close_tail(self) -> None:
        """После аварийной остановки последняя строка журнала может быть недописана (без перевода строки). Тогда
        следующая запись приклеилась бы к обрывку и тоже пропала бы при чтении (аудит F10) — закрываем строку."""
        assert self.path is not None
        try:
            with self.path.open("rb") as f:
                f.seek(0, 2)
                if f.tell() == 0:
                    return
                f.seek(-1, 2)
                last = f.read(1)
            if last != b"\n":
                with self.path.open("a", encoding="utf-8") as f:
                    f.write("\n")
                log.warning("журнал заседания: последняя строка была недописана — закрыта, следующие записи не пропадут")
        except OSError as e:
            log.warning("журнал заседания не проверен: %s", e)

    def load_transcript(self, transcript: list[dict[str, Any]]) -> None:
        """Готовые ответы из стенограммы: по каждому участнику и этапу — по порядку обращений."""
        count: dict[tuple[str, str], int] = {}
        for e in transcript:
            # принятый ответ — запись с «parsed» (в том числе склеенный из продолжений длинного ответа)
            if not isinstance(e, dict) or e.get("parsed") is None:
                continue
            k = (e.get("stage", ""), e.get("member", ""))
            n = e["call"] if isinstance(e.get("call"), int) else count.get(k, 0)  # номер обращения, если записан
            self.loose[(*k, n)] = e["parsed"]
            # для какой пачки кандидатов был ответ: названия (устойчивы к пересклейке), иначе номера
            if isinstance(e.get("batch"), list):
                self.loose_objects[(*k, n)] = e["batch"]
            elif isinstance(e.get("objects"), list):
                self.loose_objects[(*k, n)] = e["objects"]
            if e.get("requested"):  # старые записи без неё не сверяем: провайдер пишет id модели по-своему
                self.loose_model[(*k, n)] = str(e["requested"])
            count[k] = n + 1

    def _load(self) -> None:
        assert self.path is not None
        fail_stage: dict[str, str] = {}
        last_stage = ""
        # обрыв записи посреди русской буквы (процесс убит на длинном ответе) не должен делать журнал нечитаемым:
        # битые байты заменяются, испорченная строка не разберётся как JSON и пропустится, остальное — цело (аудит F-02)
        for line in self.path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                r = json.loads(line)
            except ValueError:
                continue  # недописанная строка при аварийной остановке
            if not isinstance(r, dict):
                continue
            kind = r.get("t")
            if kind == "rewind":
                self._apply_rewind(r)
                continue
            if kind == "run":
                self.runs.append(r)
                continue
            if kind == "stop":
                self.stops.append(r)
                continue
            if kind == "reset":
                self._reset()
                continue
            if kind == "memo":
                self.memos[str(r.get("name"))] = {"stage": r.get("stage", ""), "value": r.get("value")}
                continue
            if r.get("key") and r.get("stage"):
                self._key_stage[r["key"]] = r["stage"]
            if kind == "ok":
                self.results[r["key"]] = r["parsed"]
                self.failures.pop(r["key"], None)
                last_stage = r.get("stage", last_stage)
            elif kind == "fail":
                self.failures[r["key"]] = r.get("error", "")
                fail_stage[r["key"]] = last_stage = r.get("stage", "")
            elif kind == "cost":
                self.costs.append(r)
            elif kind == "entry":
                self.transcript.append(r["entry"])
        # Отказы последнего этапа — вероятная причина остановки (например, нет кворума): при продолжении их
        # спрашиваем заново. Отказы более ранних этапов повторяем как были, чтобы ход заседания (метки
        # вариантов, кто что оценивал) не изменился и оплаченные ответы пригодились.
        for key, stage in fail_stage.items():
            if stage == last_stage:
                self.failures.pop(key, None)

    @property
    def replayable(self) -> int:
        return len(self.results)

    def _write(self, rec: dict[str, Any]) -> None:
        if self.path is None:
            return
        try:
            with self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
        except OSError as e:  # журнал не должен ронять заседание
            log.warning("журнал заседания не записан: %s", e)

    def _apply_rewind(self, r: dict[str, Any]) -> None:
        forget = set(r.get("forget") or [])
        for k in [k for k, st in self._key_stage.items() if st in forget]:
            self.results.pop(k, None)
            self.failures.pop(k, None)
        if forget:
            self.prior_finds += [e for e in self.transcript if e.get("stage") in forget
                                 and e.get("stage") in ("discover", "list_read") and e.get("parsed")]
            self.transcript = [e for e in self.transcript if e.get("stage") not in forget]
        for k in [k for k, m in self.memos.items() if m.get("stage") in forget]:  # «поиск заново» — и данные заново
            del self.memos[k]
        stages = forget | set(r.get("strict") or [])
        # ответы этих этапов, полученные до возврата, по номеру обращения больше не подставляются
        for st in stages:
            self._cutoff[st] = len(self.transcript)
        self.loose = {k: v for k, v in self.loose.items() if k[0] not in stages}
        self.strict |= stages

    def rewind(self, forget: list[str], strict: list[str]) -> None:
        """Вернуться к этапу: ответы этапов forget забываются (спросим заново, за деньги), у этапов strict годится
        только точное совпадение запроса (изменили решение на остановке — ответ получат заново, не изменили —
        из сохранённого, бесплатно). Уже потраченное остаётся в счёте."""
        rec = {"t": "rewind", "forget": list(forget), "strict": list(strict)}
        self._apply_rewind(rec)
        self._write(rec)

    @property
    def stages_seen(self) -> list[str]:
        """Этапы, по которым уже спрашивали модели, — по порядку первого обращения."""
        return list(dict.fromkeys(self._key_stage.values()))

    def ok(self, key: str, parsed: dict[str, Any], stage: str = "") -> None:
        if stage:
            self._key_stage[key] = stage
        self.results[key] = parsed
        self._write({"t": "ok", "key": key, "stage": stage, "parsed": parsed})

    def fail(self, key: str, error: str, stage: str = "") -> None:
        self.failures[key] = error
        self._write({"t": "fail", "key": key, "stage": stage, "error": error})

    def cost(self, member: str, calls: int, prompt: int, completion: int, cached: int, cost: float) -> None:
        rec = {"t": "cost", "member": member, "calls": calls, "prompt": prompt, "completion": completion,
               "cached": cached, "cost": cost}
        self.costs.append(rec)
        self._write(rec)

    def entry(self, entry: dict[str, Any]) -> None:
        self._write({"t": "entry", "entry": entry})

    # ---------------------------------------------------------------- журнал прогона и совместимость (этап З)
    def start(self, rec: dict[str, Any]) -> None:
        """Запуск (или продолжение): версия программы, настройки без ключей, отпечаток входных данных."""
        rec = {"t": "run", **rec}
        self.runs.append(rec)
        self._write(rec)

    def stop(self, rec: dict[str, Any]) -> None:
        """Остановка: причина, этап, сколько потрачено к этому моменту."""
        rec = {"t": "stop", **rec}
        self.stops.append(rec)
        self._write(rec)

    def prior_inputs(self) -> dict[str, Any] | None:
        """Отпечаток входных данных прошлого запуска (или архивной записи для «Доделать»)."""
        for r in reversed(self.runs):
            if isinstance(r.get("inputs"), dict) and r["inputs"]:
                return r["inputs"]
        return None

    def drop_loose(self) -> None:
        """Входные данные изменились: ответы прежних запусков по номеру обращения не подставляются, находки прежних
        поисков не подмешиваются, внешние данные получаются заново. Точно совпавший запрос (тот же текст, те же
        данные) по-прежнему из сохранённого. Сброс записывается: при следующем продолжении он тоже действует."""
        self._reset()
        self._write({"t": "reset"})

    def _reset(self) -> None:
        self.loose.clear()
        self.loose_model.clear()
        self.loose_objects.clear()
        self.prior_finds = []
        self.memos.clear()
        self._stale |= {id(e) for e in self.transcript}
        self._was_reset = True

    def reusable(self) -> list[dict[str, Any]]:
        """Записи стенограммы журнала, полученные на тех же входных данных, что сейчас."""
        return [e for e in self.transcript if id(e) not in self._stale]

    def memo_get(self, name: str) -> Any:
        m = self.memos.get(name)
        return None if m is None else m.get("value")

    def memo_put(self, name: str, value: Any, stage: str = "") -> None:
        """Запомнить внешние данные заседания (stage — этап, с «заново» которого они получаются снова)."""
        self.memos[name] = {"stage": stage, "value": value}
        self._write({"t": "memo", "name": name, "stage": stage, "value": value})

    @property
    def spent(self) -> float:
        return sum(float(c.get("cost") or 0) for c in self.costs)


@dataclass
class Checkpoint:
    """Сохранённое заседание, которое можно продолжить."""

    dir: Path
    spec: dict[str, Any] = field(default_factory=dict)

    @property
    def id(self) -> str:
        return self.dir.name

    @property
    def journal_path(self) -> Path:
        return self.dir / JOURNAL

    # ---------------------------------------------------------------- создание и чтение
    @classmethod
    def create(cls, runs_dir: Path, sid: str, *, cfg: CouncilConfig, question: str, mode: str, rounds: int,
               criteria: list[str] | None, options: list[str] | None, context: str | None,
               attachments: list[Attachment], history: list[dict[str, Any]], followup_of: str,
               vision: dict[str, Any], request: dict[str, Any], origin: str, mock: bool = False,
               chat_id: int | None = None, extra: dict[str, Any] | None = None,
               conditions: list[str] | None = None, search_area: str = "") -> Checkpoint:
        d = Path(runs_dir) / PAUSED_DIR / sid
        d.mkdir(parents=True, exist_ok=True)
        save_files(attachments, d / "files")
        spec = {
            "id": sid, "created": time.time(), "updated": time.time(), "status": "running", "reason": "",
            "message": "", "origin": origin, "chat_id": chat_id, "mock": mock,
            "seed": random.randrange(1 << 30), "config": cfg.model_dump(mode="json"),
            "question": question, "mode": mode, "rounds": rounds, "criteria": criteria, "options": options,
            "context": context, "conditions": list(conditions or []), "search_area": search_area or "",
            "attachments": [a.meta() for a in attachments], "history": history,
            "followup_of": followup_of, "vision": vision, "request": request, "spent": 0.0, "resumes": 0,
            **(extra or {}),
        }
        cp = cls(d, spec)
        cp._save()
        return cp

    @classmethod
    def from_archive(cls, runs_dir: Path, sid: str, data: dict[str, Any], base: CouncilConfig, *, budget: float,
                     vision: dict[str, Any], origin: str = "web", chat_id: int | None = None) -> Checkpoint:
        """«Доделать» заседание из архива: оплаченные ответы берутся из его стенограммы, заново спрашиваются
        только шаги, где модели не ответили (например, кончился лимит ключа). Итог заменит архивную запись."""
        from .config import with_overrides
        req = data.get("request") or {}
        base_names = {m.name for m in base.members}
        extra = [x for x in req.get("extra_members") or [] if x.get("name") and x.get("name") not in base_names]
        known = base_names | {x["name"] for x in extra}  # участники на это заседание тоже
        members = [m for m in req.get("members") or [] if m in known] or None
        chair = req.get("chair") if req.get("chair") in known else None
        cfg = with_overrides(base, members=members, chair=chair,
                             devil_advocate=req.get("devil_advocate") if req.get("devil_advocate") in known else "",
                             budget=budget, chair_proposes=req.get("chair_proposes"),
                             fact_check=req.get("fact_check"), compact=req.get("compact_proposals"),
                             research_words=req.get("research_words"), research_shorten=req.get("research_shorten"),
                             research=req.get("research_overrides") or None,
                             extra_members=extra or None,
                             models={k: v for k, v in (req.get("models") or {}).items() if k in known} or None,
                             web_search=[n for n in req.get("web_search") or [] if n in known] or None)
        folder = Path(runs_dir) / f"{sid}.files"
        authors = {k: v for k, v in (data.get("authors") or {}).items() if v}
        cp = cls.create(runs_dir, sid, cfg=cfg, question=data.get("question", ""), mode=req.get("mode") or data.get("mode"),
                        rounds=1 if req.get("rounds") is None else req["rounds"], criteria=req.get("criteria") or None,
                        options=req.get("options") or None, context=req.get("context") or None, attachments=[],
                        conditions=req.get("conditions") or None, search_area=req.get("search_area") or "",
                        history=data.get("thread") or [], followup_of=data.get("followup_of") or "", vision=vision,
                        request={**req, "budget": budget}, origin=origin, chat_id=chat_id,
                        extra={"redo_of": sid, "labels": authors, "resumes": 1})
        if folder.is_dir():  # вложения копируются как есть: разбираются один раз, при запуске заседания
            shutil.copytree(folder, cp.dir / "files", dirs_exist_ok=True)
            cp.spec["attachments"] = data.get("attachments") or []
        transcript = data.get("transcript") or []
        (cp.dir / "archive_transcript.json").write_text(json.dumps(transcript, ensure_ascii=False), encoding="utf-8")
        j = Journal(cp.journal_path)
        from . import runlog
        run = data.get("run") if isinstance(data.get("run"), dict) else {}
        j.start({"at": data.get("started_at") or "", "from": "archive", "program": run.get("program") or {},
                 "settings_hash": run.get("settings_hash") or "", "settings": run.get("settings") or None,
                 # старая запись (до этапа З): сверяем хотя бы файлы — по именам и размерам
                 "inputs": run.get("inputs") or runlog.inputs_from_meta(data.get("attachments"))})
        for s in run.get("stops") or []:  # остановки до архивной записи — в журнал прогона
            if isinstance(s, dict):
                j.stop(s)
        for name, st in (data.get("stats") or {}).items():  # уже потраченное остаётся в счёте заседания
            j.cost(name, int(st.get("calls") or 0), int(st.get("prompt_tokens") or 0), int(st.get("completion_tokens") or 0),
                   int(st.get("cached_tokens") or 0), float(st.get("cost") or 0))
        for e in transcript:
            j.entry(e)
        cp.update(spent=round(j.spent, 6))
        return cp

    @classmethod
    def load(cls, runs_dir: Path, sid: str) -> Checkpoint | None:
        d = Path(runs_dir) / PAUSED_DIR / sid
        try:
            cp = cls(d, json.loads((d / SPEC).read_text(encoding="utf-8")))
        except (OSError, ValueError):
            return None
        if cp.stale(runs_dir):
            cp.remove()
            return None
        return cp

    def stale(self, runs_dir: Path) -> bool:
        """Итог этого заседания уже в архиве и он новее паузы (процесс прервался, не успев её снять)."""
        try:
            done = (Path(runs_dir) / f"{self.id}.json").stat().st_mtime
        except OSError:
            return False
        return done >= float(self.spec.get("updated") or 0) and not self.is_live()

    @classmethod
    def all(cls, runs_dir: Path) -> list[Checkpoint]:
        root = Path(runs_dir) / PAUSED_DIR
        if not root.is_dir():
            return []
        out = []
        for d in root.iterdir():
            cp = cls.load(runs_dir, d.name) if d.is_dir() else None
            if cp is None:
                continue
            if cp.stale(runs_dir):
                cp.remove()
                continue
            out.append(cp)
        return sorted(out, key=lambda c: c.spec.get("created", 0), reverse=True)

    def _save(self) -> None:
        self.spec["updated"] = time.time()
        tmp = self.dir / (SPEC + ".tmp")
        tmp.write_text(json.dumps(self.spec, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
        tmp.replace(self.dir / SPEC)

    def update(self, **kw: Any) -> None:
        self.spec.update(kw)
        try:
            self._save()
        except OSError as e:
            log.warning("состояние заседания %s не записано: %s", self.id, e)

    def remove(self) -> None:
        shutil.rmtree(self.dir, ignore_errors=True)

    # ---------------------------------------------------------------- для запуска
    def config(self, budget: float | None = None) -> CouncilConfig:
        cfg = CouncilConfig.model_validate(self.spec["config"])
        if budget:
            cfg = cfg.model_copy(update={"max_cost_usd": float(budget)})
        return cfg

    def attachments(self) -> list[Attachment]:
        return load_from_dir(self.dir / "files", self.spec.get("attachments") or [])

    def run_args(self) -> dict[str, Any]:
        s = self.spec
        return {"criteria": s.get("criteria"), "options": s.get("options"), "context": s.get("context"),
                "conditions": s.get("conditions") or None, "search_area": s.get("search_area") or "",
                "mode": s.get("mode"), "rounds": s.get("rounds"), "history": s.get("history") or [],
                "followup_of": s.get("followup_of") or ""}

    @property
    def budget(self) -> float:
        return float(self.spec.get("config", {}).get("max_cost_usd") or 0)

    def set_budget(self, budget: float) -> None:
        self.spec.setdefault("config", {})["max_cost_usd"] = float(budget)
        self.update()

    def budget_short(self, spent: float) -> bool:
        """Продолжать с этим бюджетом бессмысленно: он потрачен, или пауза была из-за резерва бюджета (следующий
        запрос не помещался) и бюджет с тех пор не подняли."""
        at_pause = float(self.spec.get("budget_at_pause") or 0) if self.spec.get("reason") == "budget" else 0.0
        return self.budget <= spent or (at_pause > 0 and self.budget <= at_pause)

    def lock(self) -> Any:
        """Блокировка «заседание сейчас идёт» между процессами (сайт и бот), снимается при выходе процесса."""
        from .archive import _ProcessLock
        return _ProcessLock(self.dir / LOCK)

    def is_live(self) -> bool:
        """Идёт ли это заседание прямо сейчас в каком-либо процессе."""
        with self.lock() as got:
            return not got

    @property
    def state(self) -> str:
        """running (идёт) | paused (стоит, причина в reason) — «running» без живого процесса значит «прервано»."""
        st = self.spec.get("status", "paused")
        if st == "running" and not self.is_live():
            return "interrupted"
        return st

    def spent_from_journal(self) -> float:
        """Сколько потрачено — по журналу (для заседания, прерванного перезапуском, пока оно не записало итог)."""
        return Journal(self.journal_path).spent if self.journal_path.is_file() else 0.0

    def summary(self) -> dict[str, Any]:
        s = self.spec
        state = self.state
        reason = "interrupted" if state == "interrupted" else s.get("reason", "")
        return {"id": self.id, "question": s.get("question", ""), "mode": s.get("mode", ""), "status": state,
                "reason": reason, "reason_text": REASON_TEXT.get(reason, reason), "message": s.get("message", ""),
                "spent": round(float(s.get("spent") or 0) or self.spent_from_journal(), 4), "budget": self.budget,
                "stage": s.get("stage", ""), "review": s.get("review") if reason == "review" else None,
                "origin": s.get("origin", ""), "chat_id": s.get("chat_id"), "mock": bool(s.get("mock")),
                "created": s.get("created"), "updated": s.get("updated"), "resumes": s.get("resumes", 0),
                "members": [m.get("name") for m in s.get("config", {}).get("members", [])
                            if m.get("enabled", True)]}


def classify(exc: BaseException) -> tuple[str, str]:
    """Причина остановки и текст для человека."""
    from .client import KeyLimit, OutOfCredits
    from .session import BudgetExceeded
    import asyncio
    from .session import StagePause
    if isinstance(exc, StagePause):
        return "retry", str(exc)
    from .selection import ReviewNeeded
    if isinstance(exc, ReviewNeeded):
        return "review", str(exc)
    if isinstance(exc, BudgetExceeded):
        return "budget", str(exc)
    if isinstance(exc, KeyLimit):
        return "key_limit", str(exc)
    if isinstance(exc, OutOfCredits):
        return "credits", str(exc)
    if isinstance(exc, asyncio.CancelledError):
        return "stopped", "остановлено вручную"
    return "error", str(exc) or type(exc).__name__
