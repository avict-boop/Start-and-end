"""Страница настроек веб-интерфейса: участники и модели, параметры заседания, оформление, версия программы.

Настройки пишутся в config.yaml (с сохранением комментариев). Обновление и перезапуск программы
веб-интерфейс сам не выполняет — он оставляет заявку в папке control/, её выполняет служба на сервере
(deploy/web-control.sh). Так контейнеру не нужен доступ к Docker и серверу.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import io
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Callable

import httpx
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel

log = logging.getLogger("council.web.admin")

from .. import autoupdate
from ..catalog import created, date, family, is_text_model, modalities, provider, sort_newest, successor, upgrades
from ..config import CouncilConfig, config_problem
from ..estimate import ModelCatalog, unknown_models
from ..settings import SettingsError, editable, save, validate

GITHUB_API = os.environ.get("GITHUB_API", "https://api.github.com")
CHECK_TTL = 300
KEY_WAIT_S = 15  # как часто после запуска спрашивать, свободна ли служба на сервере (ключ сервера)
LOGO_MAX = 2 * 1024 * 1024


def _model_row(m: dict[str, Any]) -> dict[str, Any]:
    pr = m.get("pricing") or {}
    mod = modalities(m)
    params = set(m.get("supported_parameters") or [])
    return {"id": m["id"], "name": m.get("name") or "", "date": date(m), "context": m.get("context_length"),
            "prompt": round(float(pr.get("prompt") or 0) * 1e6, 3),
            "completion": round(float(pr.get("completion") or 0) * 1e6, 3),
            "image": "image" in mod, "audio": "audio" in mod,
            "reasoning": bool(params & {"reasoning", "include_reasoning"}),
            "max_out": (m.get("top_provider") or {}).get("max_completion_tokens"),
            "desc": _short(m.get("description") or "")}


class _SummaryReq(BaseModel):
    model: str


class _TranslateReq(BaseModel):
    ids: list[str]
    full: bool = False


class _AdviseReq(BaseModel):
    question: str
    mode: str = "debate"
    members: list[str] | None = None
    chair: str | None = None
    devil_advocate: str | None = None
    budget: float | None = None
    attachments: list[dict[str, Any]] = []   # {name, kind, chars} — только размеры, не содержимое
    followup: bool = False
    mock: bool = False
    refresh: bool = False  # обновить досье моделей, даже если они свежие


class _ExpertAdviseReq(BaseModel):
    question: str
    current: list[str] = []
    mock: bool = False


def _short(text: str, limit: int = 220) -> str:
    """Первое предложение-два описания разработчика (для списков)."""
    t = " ".join(str(text).split())
    if len(t) <= limit:
        return t
    cut = t[:limit]
    dot = cut.rfind(". ")
    return (cut[:dot + 1] if dot > 80 else cut.rstrip() + "…")


def _with_tags(row: dict[str, Any]) -> dict[str, Any]:
    from ..model_notes import tags
    return {**row, "tags": tags(row)}


def created_of(models: list[dict[str, Any]], mid: str) -> int:
    return next((created(m) for m in models if m.get("id") == mid), 0)


def recommended(cfg: CouncilConfig, models: list[dict[str, Any]] | None = None) -> dict[str, Any] | None:
    """Рекомендуемые значения настроек (по умолчанию программы) — с вашими участниками и ролями: на странице
    настроек отмечено, что отличается от рекомендуемого, и это можно вернуть (этап Е). Модели по умолчанию — в их
    нынешней версии (models — список OpenRouter), а не в той, что была при выпуске программы."""
    own = {"members": [m.model_dump() for m in cfg.members], "chair": cfg.chair, "devil_advocate": cfg.devil_advocate}
    try:
        base = CouncilConfig.model_validate(own)
    except ValueError:  # кворум по умолчанию больше включённых участников — кворум ваш
        try:
            base = CouncilConfig.model_validate({**own, "min_quorum": cfg.min_quorum})
        except ValueError:
            return None
    d = editable(base)
    for k in ("members", "chair", "devil_advocate", "branding"):  # своё у каждого — не «отличие от рекомендуемого»
        d.pop(k, None)
    d["models_update"].pop("keep")  # закреплённые модели — тоже свои
    for path in autoupdate.ONE:
        node = d if len(path) == 1 else d[path[0]]
        if node[path[-1]] and (new := successor(node[path[-1]], models or [], need=autoupdate.NEED.get(path, ()))):
            node[path[-1]] = new["id"]
    return d


# ключ GitHub: fine-grained (github_pat_…) или классический (ghp_…); другие символы — не ключ
GITHUB_TOKEN_RE = re.compile(r"github_pat_[A-Za-z0-9_]{20,250}|gh[pousr]_[A-Za-z0-9]{30,250}")
DEPLOY_KEY_RE = re.compile(r"ssh-ed25519 [A-Za-z0-9+/]{60,100}={0,2}(?: [A-Za-z0-9._@-]{1,64})?")  # открытая часть ключа сервера
TOKEN_HELP = ("«Настройки → Программа → Доступ к закрытому репозиторию»")


class TokenIn(BaseModel):
    token: str = ""


def _repo_of(remote: str) -> str | None:
    m = re.search(r"github\.com[:/]([^/]+/[^/.]+?)(?:\.git)?/?$", remote or "")
    return m.group(1) if m else None


class _WriteFailed(Exception):
    pass


def register(app: FastAPI, config_path: Path, base_config: Callable[[], CouncilConfig],
             runs_dir: Callable[[CouncilConfig], Path], catalog: ModelCatalog, settings_lock: asyncio.Lock) -> None:
    control = config_path.parent / "control"
    branding_dir = config_path.parent / "branding"
    check_cache: dict[str, Any] = {}
    token_file = control / "github-token"  # читает и служба на сервере (deploy/web-control.sh): с ним она скачивает обновления

    def writable(p: Path) -> bool:
        return p.exists() and os.access(p, os.W_OK)

    def github_token() -> tuple[str, str]:
        """Ключ доступа к закрытому репозиторию и откуда он: «site» — сохранён на сайте, «env» — GITHUB_TOKEN в .env."""
        try:
            t = token_file.read_text(encoding="utf-8").strip()
        except OSError:
            t = ""
        if GITHUB_TOKEN_RE.fullmatch(t):
            return t, "site"
        t = os.environ.get("GITHUB_TOKEN", "").strip().strip("'\"")
        return (t, "env") if GITHUB_TOKEN_RE.fullmatch(t) else ("", "")

    def github_status() -> dict[str, Any]:
        t, src = github_token()
        return {"set": bool(t), "source": src, "tail": t[-4:] if t else ""}

    def gh_headers(token: str = "") -> dict[str, str]:
        h = {"Accept": "application/vnd.github+json"}
        token = token or github_token()[0]
        if token:
            h["Authorization"] = f"Bearer {token}"
        return h

    # ------------------------------------------------------------ настройки

    @app.get("/api/settings")
    async def get_settings() -> dict[str, Any]:
        cfg = base_config()
        state = await asyncio.to_thread(autoupdate.load_state, runs_dir(cfg))
        return {"settings": editable(cfg), "writable": writable(config_path), "defaults": recommended(cfg, catalog.items),
                "models_rev": state["rev"],
                "logo": (cfg.branding.logo or ""), "logo_writable": writable(branding_dir),
                "config_problem": config_problem(config_path)}

    @app.put("/api/settings")
    async def put_settings(request: Request) -> dict[str, Any]:
        try:
            data = await request.json()
        except ValueError as e:
            raise HTTPException(400, "ожидался JSON с настройками") from e
        if not isinstance(data, dict):
            raise HTTPException(400, "ожидался объект с настройками")
        rev = data.pop("models_rev", None)  # какие замены моделей видела форма (council/autoupdate.py)
        pinned: list[dict[str, Any]] = []
        async with settings_lock:
            backups = runs_dir(base_config()) / "config-backups"
            before = editable(base_config())
            state = await asyncio.to_thread(autoupdate.load_state, runs_dir(base_config()))
            try:
                autoupdate.catch_up(data, state, rev)
                after = editable(validate(data, base_config()))
                keep, pinned = autoupdate.tidy_keep(before, after, catalog.items, state)
                if keep != after["models_update"]["keep"]:
                    data["models_update"] = {**after["models_update"], "keep": keep}
                cfg = await asyncio.to_thread(save, config_path, data, backups=backups)
            except SettingsError as e:
                log.warning("настройки не сохранены: %s", e)
                raise HTTPException(400, str(e)) from e
        changed = _diff(before, editable(cfg))
        log.info("настройки сохранены: %s", "; ".join(changed) if changed else "без изменений")
        from ..diagnostics import setup_logging
        setup_logging(runs_dir(cfg), "web", level=cfg.log_level, file_mb=cfg.log_file_mb, files=cfg.log_files)
        warnings = [f"«{i['title']}»: {i['from_name']} — не самая новая в линейке (есть {i['to_name']}). Модель закреплена, "
                    "сама обновляться не будет" for i in pinned]
        models = await catalog.get()
        if models:
            for model, near in unknown_models(cfg, {m["id"] for m in models}).items():
                warnings.append(f"модели «{model}» нет на OpenRouter" + (f" — похожие: {', '.join(near)}" if near else ""))
            if cfg.fact_check.enabled and cfg.fact_check.model not in {m["id"] for m in models}:
                warnings.append(f"модели проверки фактов «{cfg.fact_check.model}» нет на OpenRouter")
        return {"ok": True, "settings": editable(cfg), "warnings": warnings, "models_rev": state["rev"]}

    def config_backups_dir() -> Path:
        """Папка копий настроек — и когда config.yaml повреждён (аудит F-01): копии нужны именно тогда."""
        try:
            return runs_dir(base_config()) / "config-backups"
        except HTTPException:
            return config_path.parent / "runs" / "config-backups"

    @app.get("/api/settings/backups")
    async def list_backups() -> dict[str, Any]:
        d = config_backups_dir()
        items = sorted(d.glob("config-*.yaml"), reverse=True) if d.is_dir() else []
        return {"items": [p.name for p in items]}

    @app.post("/api/settings/restore/{name}")
    async def restore_backup(name: str) -> dict[str, Any]:
        if not re.fullmatch(r"config-\d{8}-\d{6}\.yaml", name):
            raise HTTPException(400, "неверное имя копии")
        src = config_backups_dir() / name
        if not src.is_file():
            raise HTTPException(404, "копия не найдена")
        import yaml
        from ..settings import write_config_text

        def restore() -> None:
            text = src.read_text(encoding="utf-8")
            data = yaml.safe_load(text) or {}
            validate(data, CouncilConfig.model_validate(data))
            try:  # текущий файл может быть повреждён или не читаться — копию с него делаем, если получится
                current = config_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                current = None
            if current and current.strip():
                (src.parent / f"config-{time.strftime('%Y%m%d-%H%M%S')}.yaml").write_text(current, encoding="utf-8")
            try:
                write_config_text(config_path, text, current)
            except SettingsError as e:
                raise _WriteFailed(str(e)) from e

        try:
            async with settings_lock:
                await asyncio.to_thread(restore)
        except _WriteFailed as e:
            raise HTTPException(500, str(e)) from e
        except (SettingsError, ValueError) as e:
            raise HTTPException(400, f"копия не подходит: {e}") from e
        except OSError as e:
            raise HTTPException(500, f"не удалось записать config.yaml: {e}") from e
        try:
            base_config()  # сразу перечитать: предупреждение о повреждённом файле снимется
        except HTTPException:
            pass
        return {"ok": True}

    # ------------------------------------------------------------ модели

    @app.get("/api/models")
    async def list_models(q: str = "", limit: int = 400) -> dict[str, Any]:
        models = await catalog.get()
        if models is None:
            return {"available": False, "items": []}
        q = q.lower().strip()
        items = [_with_tags(_model_row(m)) for m in sort_newest(models) if is_text_model(m)
                 and (not q or q in m["id"].lower() or q in (m.get("name") or "").lower())]
        return {"available": True, "items": items[:max(1, min(limit, 2000))]}

    @app.get("/api/models/family")
    async def model_family(model: str) -> dict[str, Any]:
        """Все доступные сейчас модели того же разработчика, что и model (deepseek/…, anthropic/…), по линейкам,
        новые сверху: чтобы выбрать любую — Pro вместо Flash, старшую или младшую версию."""
        models = await catalog.get()
        if models is None:
            return {"available": False, "groups": []}
        prov = provider(model)
        from ..model_notes import load_cache
        cache = load_cache(runs_dir(base_config()))
        lang = base_config().language
        groups: dict[str, list[dict[str, Any]]] = {}
        for m in sort_newest(models):
            if is_text_model(m) and provider(m["id"]) == prov:
                groups.setdefault(family(m["id"]), []).append(_tr(_with_tags(_model_row(m)), cache, lang))
        cur_fam = family(model)
        order = sorted(groups, key=lambda f: (f != cur_fam, -max(created_of(models, r["id"]) for r in groups[f]), f))
        return {"available": True, "provider": prov, "current": model,
                "groups": [{"family": f.split("/", 1)[-1], "items": groups[f]} for f in order]}

    history_cache: dict[str, Any] = {}

    def model_history() -> dict[str, dict[str, Any]]:
        """Ваша статистика по моделям; пересчитывается, только когда в архиве что-то изменилось."""
        from ..archive import Archive
        from ..model_notes import history
        arc = Archive(runs_dir(base_config()))
        stems = arc.stems()
        key = f"{len(stems)}:{max((arc.path(s, 'json').stat().st_mtime for s in stems), default=0)}"
        if history_cache.get("key") != key:
            sessions = []
            for s in stems:
                try:
                    sessions.append(arc.load(s))
                except (KeyError, OSError, ValueError):
                    continue
            history_cache.update(key=key, data=history(sessions))
        return history_cache["data"]

    @app.get("/api/models/card")
    async def model_card(model: str) -> dict[str, Any]:
        """Всё о модели для выбора: метки, роли в совете, ваша история, описание разработчика и пересказ."""
        from ..model_notes import history_for, load_cache, roles, tags, translate_key
        models = await catalog.get()
        info = next((m for m in models or [] if m.get("id") == model), None)
        row = _model_row(info) if info else {"id": model}
        hist = history_for(await asyncio.to_thread(model_history), model)
        return {"available": models is not None, "found": info is not None, "row": row,
                "tags": tags(row) if info else [], "roles": roles(row) if info else [],
                "history": hist, "description": (info or {}).get("description") or "",
                "description_tr": load_cache(runs_dir(base_config())).get(
                    translate_key(base_config().language, model, True), ""),
                "summary": load_cache(runs_dir(base_config())).get(model, "")}

    @app.post("/api/models/card/summary")
    async def model_summary(body: _SummaryReq) -> dict[str, Any]:
        """Кратко по-русски по описанию разработчика (дешёвая модель, доли цента; запоминается)."""
        from ..client import OpenRouterClient, ProviderError
        from ..model_notes import load_cache, save_summary, summary_prompt
        cfg = base_config()
        cached = load_cache(runs_dir(cfg)).get(body.model)
        if cached:
            return {"summary": cached, "cached": True}
        key = os.environ.get("OPENROUTER_API_KEY")
        if not key:
            raise HTTPException(400, "нет OPENROUTER_API_KEY — пересказ недоступен в демо-режиме")
        models = await catalog.get()
        info = next((m for m in models or [] if m.get("id") == body.model), None)
        if not info or not info.get("description"):
            raise HTTPException(404, "у этой модели нет описания в каталоге OpenRouter")
        client = OpenRouterClient(key, timeout=60, max_retries=1)
        try:
            comp = await client.complete(cfg.transcribe_model, [{"role": "user", "content": summary_prompt(
                _model_row(info), info["description"])}], temperature=0.2, max_tokens=700)
        except ProviderError as e:
            raise HTTPException(502, f"не удалось получить пересказ: {e}") from e
        finally:
            await client.aclose()
        text = comp.text.strip()
        await asyncio.to_thread(save_summary, runs_dir(cfg), body.model, text)
        return {"summary": text, "cached": False, "cost": comp.cost}

    def _tr(row: dict[str, Any], cache: dict[str, str], language: str) -> dict[str, Any]:
        """Подставляет переведённое описание из кэша (если уже переводили)."""
        from ..model_notes import translate_key
        t = cache.get(translate_key(language, row["id"], False))
        return {**row, "desc_tr": t} if t else row

    @app.post("/api/models/translate")
    async def translate_models(body: _TranslateReq) -> dict[str, Any]:
        """Перевод описаний моделей на язык приложения (дешёвая модель, пакетом; переводы запоминаются)."""
        from ..client import OpenRouterClient, ProviderError
        from ..model_notes import load_cache, save_many, translate_key, translate_prompt
        from ..voting import extract_json
        cfg = base_config()
        lang = cfg.language
        cache = load_cache(runs_dir(cfg))
        out = {i: cache[translate_key(lang, i, body.full)] for i in body.ids if translate_key(lang, i, body.full) in cache}
        need = [i for i in body.ids[:40] if i not in out]
        if not need:
            return {"translations": out}
        key = os.environ.get("OPENROUTER_API_KEY")
        if not key:
            return {"translations": out, "unavailable": "нет OPENROUTER_API_KEY — описания остаются на языке разработчика"}
        models = {m["id"]: m for m in (await catalog.get() or [])}
        texts = {}
        for i in need:
            d = (models.get(i) or {}).get("description") or ""
            if d:
                texts[i] = d[:4000] if body.full else _short(d)
        if not texts:
            return {"translations": out}
        client = OpenRouterClient(key, timeout=90, max_retries=1)
        try:
            comp = await client.complete(cfg.transcribe_model, [{"role": "user", "content": translate_prompt(texts, lang)}],
                                         temperature=0.1, max_tokens=6000 if body.full else 4000)
            got = extract_json(comp.text)
        except (ProviderError, ValueError) as e:
            return {"translations": out, "unavailable": f"перевод не удался: {str(e)[:200]}"}
        finally:
            await client.aclose()
        new = {i: str(t).strip() for i, t in (got or {}).items() if i in texts and str(t).strip()}
        await asyncio.to_thread(save_many, runs_dir(cfg), {translate_key(lang, i, body.full): t for i, t in new.items()})
        return {"translations": {**out, **new}, "cost": comp.cost}

    @app.post("/api/advise")
    async def advise(body: _AdviseReq) -> dict[str, Any]:
        """«Подобрать состав»: какие модели, роли, режим и поиск лучше для этого вопроса (см. council/advisor.py)."""
        from .. import advisor as A
        from ..client import OpenRouterClient, ProviderError
        from ..config import RESEARCH_TUNABLE
        from ..voting import extract_json
        if len(body.question.strip()) < 3:
            raise HTTPException(400, "сначала напишите вопрос")
        cfg = base_config()
        models = await catalog.get()
        if models is None:
            raise HTTPException(503, "каталог OpenRouter недоступен — подбор невозможен")
        cands = A.candidates(cfg, models)
        hist_all = await asyncio.to_thread(model_history)
        from ..model_notes import history_for
        lim = cfg.advisor
        # история — довод советника, только если заседаний с моделью достаточно (иначе это шум)
        hist = {c["id"]: h for c in cands if (h := history_for(hist_all, c["id"])) and h.get("sessions", 0) >= lim.history_min_sessions}
        rdir = runs_dir(cfg)
        key = os.environ.get("OPENROUTER_API_KEY")
        cost, info = 0.0, {"dossiers_built": 0, "dossiers_cached": 0, "source": "rules"}

        def priced(adv: A.Advice) -> A.Advice:
            """Цена каждой предложенной настройки исследования — расчётом по каталогу OpenRouter (как в оценке
            стоимости), а не со слов модели: разница с текущими настройками на этом вопросе."""
            rs = adv.research_settings or {}
            if not rs or (adv.mode or body.mode) != "research":
                return adv
            from ..config import with_overrides
            from ..estimate import estimate, parse_pricing
            pricing = parse_pricing(models)

            def mid(c: CouncilConfig) -> float:
                e = estimate(c, pricing, mode="research", rounds=1, question_chars=len(body.question))
                return (e.low + e.high) / 2
            try:
                base = mid(cfg)
            except Exception:  # noqa: BLE001 — оценка не должна ломать подбор
                return adv
            cost: dict[str, float] = {}
            for k, val in rs.items():
                try:
                    cost[k] = round(mid(with_overrides(cfg, research={k: val})) - base, 2)
                except Exception:  # noqa: BLE001 — настройку нельзя посчитать — без цены
                    continue
            info["research_cost_by"] = "estimate"
            return adv.model_copy(update={"research_cost": cost})

        def finish(adv: A.Advice) -> dict[str, Any]:
            adv = priced(A.finalize(adv, cands, cfg, body.mode))
            plan = A.assign(adv, cfg)
            by_id = {c["id"]: c for c in cands}
            return {"advice": adv.model_dump(), "plan": plan, "cost": round(cost, 4), **info,
                    "facts": {p.model: by_id.get(p.model) for p in adv.picks},
                    "dossiers": {i: d for i, d in A.load_dossiers(rdir).items() if i in {p.model for p in adv.picks}}}

        if body.mock or not key:
            adv = A.rule_advice(body.question, body.mode, cfg, cands, hist, body.attachments)
            if not key and not body.mock:
                adv.caveats.append("Нет ключа OpenRouter — без анализа вопроса моделью и без обзоров моделей.")
            return finish(adv)

        client = OpenRouterClient(key, timeout=150, max_retries=1)
        try:
            dossiers = await asyncio.to_thread(A.load_dossiers, rdir)
            ids = [c["id"] for c in cands]
            need = ids if body.refresh else A.stale(dossiers, ids, cfg.advisor.dossier_days)
            info["dossiers_cached"] = len(ids) - len(need)
            notes: list[str] = []
            if cfg.advisor.dossier and need:  # досье: обзоры и известные проблемы моделей — поиском, пачками
                today = time.strftime("%Y-%m-%d")

                async def one(batch: list[str]) -> tuple[dict[str, Any], float, str]:
                    try:
                        comp = await client.complete(cfg.fact_check.model, [{"role": "user", "content": A.dossier_prompt(batch, today)}],
                                                     temperature=0.1, max_tokens=5000, web_search=True)
                        ds = A.DossierSet.model_validate(extract_json(comp.text))
                        return A.clean_dossiers(ds, batch, comp.citations, time.time()), comp.cost, ""
                    except (ProviderError, ValueError) as e:
                        return {}, float(getattr(getattr(e, "spent", None), "cost", 0) or 0), str(e)[:160]

                batches = [need[i:i + A.DOSSIER_BATCH] for i in range(0, len(need), A.DOSSIER_BATCH)]
                for got, c, err in await asyncio.gather(*(one(b) for b in batches)):
                    cost += c
                    dossiers.update(got)
                    info["dossiers_built"] += len(got)
                    if err:
                        notes.append(f"Часть обзоров моделей не собрана: {err}")
                await asyncio.to_thread(A.save_dossiers, rdir, {i: dossiers[i] for i in need if i in dossiers})
            current = {"members": body.members, "chair": body.chair, "devil_advocate": body.devil_advocate,
                       "models": {m.name: m.model for m in cfg.members if not body.members or m.name in body.members}}
            prompt = A.advise_prompt(question=body.question, mode=body.mode, attachments=body.attachments,
                                     followup=body.followup, budget=body.budget or cfg.max_cost_usd, current=current,
                                     cands=cands, history=hist, dossiers=dossiers, language=cfg.language,
                                     research_words=cfg.research.max_words, search_model=cfg.fact_check.model,
                                     research_now={k: v for k, v in cfg.research.model_dump().items()
                                                   if k in RESEARCH_TUNABLE},
                                     question_chars=lim.question_chars, max_claims_cap=lim.max_arbitration_claims,
                                     max_words_cap=lim.max_words_cap, history_min=lim.history_min_sessions)
            model = cfg.advisor.model or next((m.model for m in cfg.members if m.name == cfg.chair), cfg.members[0].model)
            messages = [{"role": "user", "content": prompt}]
            adv = None
            for attempt in range(2):
                try:
                    comp = await client.complete(model, messages, temperature=0.2, max_tokens=8000, reasoning_effort="medium")
                except ProviderError as e:
                    notes.append(f"Советник ({model}) не ответил: {str(e)[:200]}")
                    break
                cost += comp.cost
                try:
                    adv = A.Advice.model_validate(extract_json(comp.text))
                    break
                except ValueError as e:
                    messages = [*messages, {"role": "assistant", "content": comp.text},
                                {"role": "user", "content": f"Your reply is not valid JSON of the requested format ({str(e)[:200]}). "
                                                            "Reply with the JSON object only."}]
            if adv is None:
                adv = A.rule_advice(body.question, body.mode, cfg, cands, hist, body.attachments)
            else:
                info["source"] = "advisor"
                info["advisor_model"] = model
            adv.caveats.extend(notes)
            return finish(adv)
        finally:
            await client.aclose()

    @app.post("/api/advise/experts")
    async def advise_experts(body: _ExpertAdviseReq) -> dict[str, Any]:
        """«Отбор»: советник по экспертам — разбирает задание (рынок, страны, языки, отрасль) и предлагает, сколько и
        каких моделей взять экспертами (см. council/advisor.py). Ничего не запускает; выбирает человек."""
        from .. import advisor as A
        from ..client import OpenRouterClient, ProviderError
        from ..voting import extract_json
        if len(body.question.strip()) < 3:
            raise HTTPException(400, "сначала напишите задание")
        cfg = base_config()
        models = await catalog.get()
        if models is None:
            raise HTTPException(503, "каталог OpenRouter недоступен — подбор экспертов невозможен")
        cands = A.expert_candidates(models, cfg)
        chair_model = cfg.member(cfg.chair).model
        key = os.environ.get("OPENROUTER_API_KEY")
        cost, source, notes, used = 0.0, "rules", [], ""
        adv = None
        if key and not body.mock:
            model = cfg.advisor.model or chair_model
            client = OpenRouterClient(key, timeout=120, max_retries=1)
            messages = [{"role": "user", "content": A.expert_advice_prompt(body.question, cands, body.current, chair_model,
                                                                         cfg.advisor.question_chars)}]
            try:
                for _ in range(2):
                    try:
                        comp = await client.complete(model, messages, temperature=0.2, max_tokens=4000,
                                                     reasoning_effort="medium")
                    except ProviderError as e:
                        notes.append(f"Советник ({model}) не ответил: {str(e)[:200]}")
                        break
                    cost += comp.cost
                    try:
                        adv = A.ExpertAdvice.model_validate(extract_json(comp.text))
                        source, used = "advisor", model
                        break
                    except ValueError as e:
                        messages = [*messages, {"role": "assistant", "content": comp.text},
                                    {"role": "user", "content": f"Not valid JSON of the requested format ({str(e)[:200]}). "
                                                                "Reply with the JSON object only."}]
            finally:
                await client.aclose()
        elif not key and not body.mock:
            notes.append("Нет ключа OpenRouter — подбор по правилам, без анализа задания моделью.")
        if adv is None or not adv.experts:
            adv = A.rule_experts(body.question, cands, chair_model)
            source = "rules"
        adv = A.finalize_experts(adv, cands)
        adv.caveats.extend(notes)
        by_id = {c["id"]: c for c in cands}
        return {"advice": adv.model_dump(), "source": source, "advisor_model": used, "cost": round(cost, 4),
                "price_700": {p.model: A.expert_cost_700(by_id[p.model]) for p in adv.experts},
                "total_700": round(sum(A.expert_cost_700(by_id[p.model]) for p in adv.experts), 2)}

    @app.get("/api/models/upgrades")
    async def model_upgrades() -> dict[str, Any]:
        models = await catalog.get()
        if models is None:
            return {"available": False, "items": []}
        out = []
        for u in upgrades(base_config(), models):
            out.append({"name": u["name"], "enabled": u["enabled"], "model": u["model"], "found": u["found"],
                        "current": _model_row(u["current"]) if u["current"] else None,
                        "same_family": [_model_row(m) for m in u["same_family"]],
                        "newest": [_model_row(m) for m in u["newest"]]})
        return {"available": True, "items": out}

    # ------------------------------------------------------------ логотип

    @app.post("/api/branding/logo")
    async def upload_logo(request: Request) -> dict[str, Any]:
        data = await request.body()
        if not data or len(data) > LOGO_MAX:
            raise HTTPException(400, "логотип: PNG или JPG до 2 МБ")
        try:
            from PIL import Image
            img = Image.open(io.BytesIO(data))
            img.load()
            if img.mode not in ("RGB", "RGBA"):
                img = img.convert("RGBA")
            img.thumbnail((800, 800))
            out = io.BytesIO()
            img.save(out, "PNG")
        except Exception as e:  # noqa: BLE001
            raise HTTPException(400, "не удалось прочитать картинку (нужен PNG или JPG)") from e
        try:
            branding_dir.mkdir(exist_ok=True)
            (branding_dir / "logo.png").write_bytes(out.getvalue())
        except OSError as e:
            raise HTTPException(500, "нет прав на запись в папку branding. На сервере один раз выполните: "
                                     "sudo bash /opt/ai-council/ai-council/deploy/web-control.sh install") from e
        cfg = base_config()
        try:
            async with settings_lock:
                await asyncio.to_thread(save, config_path,
                                        {"branding": {**cfg.branding.model_dump(), "logo": "branding/logo.png"}},
                                        backups=runs_dir(cfg) / "config-backups")
        except SettingsError as e:
            raise HTTPException(400, str(e)) from e
        return {"ok": True, "logo": "branding/logo.png"}

    @app.get("/api/branding/logo")
    async def get_logo():
        from fastapi.responses import FileResponse
        cfg = base_config()
        p = (config_path.parent / cfg.branding.logo) if cfg.branding.logo else None
        if not p or not p.is_file() or branding_dir.resolve() not in p.resolve().parents:
            raise HTTPException(404, "логотипа нет")
        return FileResponse(p)

    # ------------------------------------------------------------ версия и обновление

    def read_json(name: str) -> dict[str, Any] | None:
        try:
            return json.loads((control / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def pending_action() -> str:
        """Заявка, которая ждёт службу на сервере («update», «check»…), или пустая строка."""
        try:
            return (control / "request").read_text(encoding="utf-8").strip()
        except OSError:
            return ""

    def ask_check() -> bool:
        """Попросить службу на сервере проверить обновления самой — по своему ключу (репозиторий закрыт).
        Тихая заявка: статус кнопок не меняет, любая заявка пользователя её заменяет."""
        if not writable(control) or (control / "request").exists():
            return False
        if (read_json("status.json") or {}).get("state") == "running" or time.time() - check_cache.get("asked_at", 0) < 30:
            return False
        try:
            (control / "request").write_text("check\n", encoding="utf-8")
        except OSError:
            return False
        check_cache["asked_at"] = time.time()
        return True

    def deploy_key() -> dict[str, Any] | None:
        """Ключ сервера для GitHub (только чтение): служба создаёт его сама и кладёт сюда открытую часть."""
        try:
            pub = (control / "deploy-key.pub").read_text(encoding="utf-8").strip()
        except OSError:
            return None
        if not DEPLOY_KEY_RE.fullmatch(pub):
            return None
        try:
            fp = "SHA256:" + base64.b64encode(hashlib.sha256(base64.b64decode(pub.split()[1])).digest()).decode().rstrip("=")
        except ValueError:
            return None
        rj = read_json("remote.json") or {}
        return {"public": pub, "fingerprint": fp, "via": rj.get("via") or "", "ok": rj.get("ok"),
                "checked_at": rj.get("checked_at")}

    async def ask_key_on_start() -> None:
        """Первый запуск новой версии: пусть служба создаст ключ сервера. Сайт запускается посреди обновления,
        пока служба занята им, — дождаться, когда она освободится (до ~20 минут)."""
        for _ in range(80):
            if not read_json("version.json") or (control / "deploy-key.pub").exists() or ask_check():
                return
            await asyncio.sleep(KEY_WAIT_S)

    app.state.startup = [*getattr(app.state, "startup", []), ask_key_on_start]

    @app.get("/deploy-key.pub", include_in_schema=False)
    async def deploy_key_pub() -> PlainTextResponse:
        """Открытая часть ключа сервера — без пароля (её можно показывать всем): по ней ключ подключают
        к закрытому репозиторию на GitHub (Deploy keys, только чтение)."""
        k = deploy_key()
        if not k:
            raise HTTPException(404, "ключа сервера ещё нет")
        return PlainTextResponse(k["public"] + "\n")

    def log_tail(n: int = 40) -> str:
        try:
            return "\n".join((control / "update.log").read_text(encoding="utf-8", errors="replace").splitlines()[-n:])
        except OSError:
            return ""

    @app.get("/api/system")
    async def system() -> dict[str, Any]:
        return {"version": read_json("version.json"), "status": read_json("status.json"), "log": log_tail(),
                "control": writable(control), "pending": pending_action() not in ("", "check"),
                "github": github_status(), "deploy_key": deploy_key(), "server_time": time.time()}

    @app.get("/api/system/check")
    async def check_updates(force: bool = False) -> dict[str, Any]:
        ver = read_json("version.json") or {}
        # откуда обновляется сервер: проверенная ветка stable (если служба её нашла) или своя ветка
        repo, branch, commit = _repo_of(ver.get("remote", "")), ver.get("source") or ver.get("branch"), ver.get("commit")
        if not (repo and branch and commit and commit != "unknown"):
            raise HTTPException(409, "версия программы неизвестна — на сервере один раз выполните: "
                                     "sudo bash /opt/ai-council/ai-council/deploy/web-control.sh install")
        token = github_token()[0]
        key = f"{repo}@{branch}@{commit}@{token[-4:]}"
        if not force and check_cache.get("key") == key and time.time() - check_cache.get("at", 0) < CHECK_TTL:
            return check_cache["data"]
        if not token and check_cache.get("closed") == key and time.time() - check_cache.get("closed_at", 0) < CHECK_TTL:
            return server_check(force, commit)  # репозиторий закрыт — не спрашиваем GitHub зря каждый раз
        url = f"{GITHUB_API}/repos/{repo}/compare/{commit}...{branch}"
        try:
            async with httpx.AsyncClient(timeout=15, headers=gh_headers(token)) as c:
                r = await c.get(url)
        except httpx.HTTPError as e:
            raise HTTPException(502, f"нет связи с GitHub: {e.__class__.__name__}") from e
        if r.status_code == 401:
            raise HTTPException(502, f"GitHub не принял ключ доступа: он истёк или его отозвали. Введите новый: {TOKEN_HELP}")
        if r.status_code == 404 and token:
            raise HTTPException(502, f"Ключ доступа не открывает репозиторий {repo} (или ветку переименовали). "
                                     f"Проверьте, что при создании ключа выбран этот репозиторий: {TOKEN_HELP}")
        if r.status_code == 404:  # репозиторий закрыт: проверяет служба на сервере — по своему ключу
            check_cache.update(closed=key, closed_at=time.time())
            return server_check(force, commit)
        if r.status_code in (403, 429):
            raise HTTPException(502, "GitHub временно ограничил запросы — попробуйте через несколько минут")
        if r.status_code != 200:
            raise HTTPException(502, f"GitHub ответил {r.status_code}")
        d = r.json()
        commits = [{"sha": c.get("sha", "")[:7], "date": ((c.get("commit") or {}).get("committer") or {}).get("date", ""),
                    "title": ((c.get("commit") or {}).get("message") or "").splitlines()[0][:200]}
                   for c in d.get("commits") or []]
        data = {"behind": int(d.get("ahead_by") or 0), "commits": list(reversed(commits))[:30],
                "status": d.get("status", ""), "checked_at": time.time()}
        check_cache.update(key=key, at=time.time(), data=data)
        return data

    def server_check(force: bool, commit: str) -> dict[str, Any]:
        """Новые версии — по сведениям службы на сервере (control/remote.json): сайт в закрытый репозиторий
        не пускают, а служба ходит туда со своим ключом. Устарели сведения — просим службу проверить заново."""
        rj = read_json("remote.json") or {}
        at = float(rj.get("checked_at") or 0)
        mine = rj.get("head") == commit  # проверено для установленной версии, а не для прошлой
        asked = ask_check() if not mine or time.time() - at > (60 if force else CHECK_TTL) else False
        asked_at = check_cache.get("asked_at", 0)
        checking = asked or pending_action() == "check" or (asked_at > at and time.time() - asked_at < 90)
        if mine and rj.get("ok") is not False:
            return {"behind": int(rj.get("behind") or 0), "commits": (rj.get("commits") or [])[:30], "status": "",
                    "checked_at": at, "via": "server", "checking": bool(checking)}
        if checking:
            return {"behind": None, "commits": [], "status": "", "checked_at": None, "via": "server", "checking": True}
        if mine:
            raise HTTPException(502, "Служба на сервере не смогла проверить обновления: "
                                     f"{rj.get('error') or 'нет связи с GitHub'}.")
        raise HTTPException(502, "GitHub не пускает сайт к репозиторию программы (он закрыт), а служба на сервере ещё "
                                 "не проверяла обновления. Нажмите «Обновить программу» — служба обновит программу "
                                 f"по своему ключу. Или сохраните ключ доступа: {TOKEN_HELP}")

    @app.post("/api/system/github-token")
    async def save_github_token(body: TokenIn) -> dict[str, Any]:
        """Ключ доступа к закрытому репозиторию: проверяется на GitHub и сохраняется для службы обновления."""
        token = body.token.strip()
        if not GITHUB_TOKEN_RE.fullmatch(token):
            raise HTTPException(400, "Это не похоже на ключ GitHub: он начинается с github_pat_ (или ghp_) "
                                     "и состоит из латинских букв, цифр и «_». Скопируйте его целиком.")
        if not writable(control):
            raise HTTPException(409, "сохранять ключ ещё нельзя — на сервере один раз выполните: "
                                     "sudo bash /opt/ai-council/ai-council/deploy/web-control.sh install")
        repo = _repo_of((read_json("version.json") or {}).get("remote", ""))
        if not repo:
            raise HTTPException(409, "версия программы неизвестна — на сервере один раз выполните: "
                                     "sudo bash /opt/ai-council/ai-council/deploy/web-control.sh install")
        try:
            async with httpx.AsyncClient(timeout=15, headers=gh_headers(token)) as c:
                r = await c.get(f"{GITHUB_API}/repos/{repo}")
        except httpx.HTTPError as e:
            raise HTTPException(502, f"нет связи с GitHub: {e.__class__.__name__} — ключ не сохранён") from e
        if r.status_code == 401:
            raise HTTPException(400, "GitHub не принял ключ: проверьте, что он скопирован целиком и не истёк. Ключ не сохранён.")
        if r.status_code in (403, 404):
            raise HTTPException(400, f"Ключ не открывает репозиторий {repo}. При создании ключа выберите этот репозиторий "
                                     "(Only select repositories) и право Contents: Read-only. Ключ не сохранён.")
        if r.status_code != 200:
            raise HTTPException(502, f"GitHub ответил {r.status_code} — ключ не сохранён, попробуйте позже")
        warning = ""
        scopes = {x.strip() for x in r.headers.get("x-oauth-scopes", "").split(",") if x.strip()}
        if scopes & {"repo", "admin:org", "delete_repo", "workflow", "write:packages"}:  # классический ключ с правом записи
            warning = ("У этого ключа есть право изменять репозитории. Для обновлений хватает чтения: надёжнее создать "
                       "fine-grained ключ с одним правом Contents: Read-only и заменить им этот.")
        tmp = token_file.with_name(token_file.name + ".tmp")
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(token + "\n")
            os.replace(tmp, token_file)
        except OSError as e:
            raise HTTPException(500, f"не удалось сохранить ключ: {e.strerror}") from e
        check_cache.clear()
        log.info("ключ доступа к GitHub сохранён (…%s), репозиторий %s", token[-4:], repo)
        return {"ok": True, "github": github_status(), "repo": repo,
                "private": bool((r.json() or {}).get("private")), "warning": warning}

    @app.delete("/api/system/github-token")
    async def delete_github_token() -> dict[str, Any]:
        try:
            token_file.unlink(missing_ok=True)
        except OSError as e:
            raise HTTPException(500, f"не удалось удалить ключ: {e.strerror}") from e
        check_cache.clear()
        log.info("ключ доступа к GitHub удалён с сайта")
        return {"ok": True, "github": github_status()}

    def request_action(action: str) -> dict[str, Any]:
        if not writable(control):
            raise HTTPException(409, "обновление из веб-интерфейса ещё не включено — на сервере один раз выполните: "
                                     "sudo bash /opt/ai-council/ai-council/deploy/web-control.sh install")
        st = read_json("status.json") or {}
        if pending_action() not in ("", "check") or st.get("state") == "running":  # тихую проверку заявка заменяет
            raise HTTPException(409, "предыдущая операция ещё выполняется")
        (control / "request").write_text(action + "\n", encoding="utf-8")
        check_cache.clear()
        return {"ok": True, "requested": action}

    @app.post("/api/system/update")
    async def update() -> dict[str, Any]:
        log.info("запрошено обновление программы с сайта")
        return request_action("update")

    @app.post("/api/system/rollback")
    async def rollback() -> dict[str, Any]:
        """Вернуть версию, стоявшую до последнего обновления (служба на сервере, как и обновление)."""
        ver = read_json("version.json") or {}
        if not ver.get("previous"):
            raise HTTPException(409, "прошлая версия не записана — возвращать не к чему")
        log.info("запрошен возврат прошлой версии с сайта")
        return request_action("rollback")

    @app.post("/api/system/restart")
    async def restart() -> dict[str, Any]:
        log.info("запрошен перезапуск программы с сайта")
        return request_action("restart")

    # ------------------------------------------------------------ резервные копии (делает служба на сервере)
    backups_dir = config_path.parent / "backups"
    BACKUP_NAME = re.compile(r"ai-council-\d{4}-\d{2}-\d{2}_\d{4}\.tgz")

    @app.get("/api/system/backups")
    async def backups_list() -> dict[str, Any]:
        def scan() -> list[dict[str, Any]]:
            if not backups_dir.is_dir():
                return []
            out = []
            for f in sorted(backups_dir.glob("ai-council-*.tgz"), reverse=True):
                if BACKUP_NAME.fullmatch(f.name):
                    st = f.stat()
                    out.append({"name": f.name, "size": st.st_size, "at": st.st_mtime,
                                "readable": os.access(f, os.R_OK)})
            return out
        items = await asyncio.to_thread(scan)
        blog = ""
        try:
            blog = "\n".join((control / "backup.log").read_text(encoding="utf-8", errors="replace").splitlines()[-6:])
        except OSError:
            pass
        return {"items": items, "visible": backups_dir.is_dir(), "log": blog}

    @app.get("/api/system/backups/{name}")
    async def backup_download(name: str) -> FileResponse:
        if not BACKUP_NAME.fullmatch(name):
            raise HTTPException(400, "неверное имя копии")
        f = backups_dir / name
        if not f.is_file():
            raise HTTPException(404, "копии нет")
        return FileResponse(f, media_type="application/gzip", filename=name)

    @app.post("/api/system/backup")
    async def backup_now() -> dict[str, Any]:
        log.info("запрошена резервная копия с сайта")
        return request_action("backup")


def _diff(a: Any, b: Any, path: str = "") -> list[str]:
    """Что поменялось в настройках: «ключ: было → стало» (для журнала программы)."""
    if isinstance(a, dict) and isinstance(b, dict):
        out: list[str] = []
        for k in sorted(set(a) | set(b), key=str):
            out += _diff(a.get(k), b.get(k), f"{path}.{k}" if path else str(k))
        return out
    if a != b:
        sa, sb = str(a), str(b)
        return [f"{path}: {sa[:80]} → {sb[:80]}"]
    return []
