"""Список моделей OpenRouter и автообновление моделей совета (правила — council/autoupdate.py).

Список загружается при запуске сервера, при открытии приложения (/api/models/sync) и раз в несколько часов: сервер
работает неделями без перезапуска. После загрузки модели в config.yaml меняются на новые версии своих линеек;
прежний config.yaml, как при любом сохранении настроек, остаётся в резервных копиях.
"""
from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any, Callable

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from .. import autoupdate as A
from ..catalog import find
from ..config import CouncilConfig, config_problem
from ..estimate import ModelCatalog
from ..settings import SettingsError, editable, save

log = logging.getLogger("council.web.models")

AUTOSTART = True        # в тестах выключено: иначе каждый запуск сайта ходил бы в сеть
EVERY_S = 6 * 3600      # как часто проверять, пока сервер работает
RETRY_S = 60            # не удалось загрузить — повтор через минуту, потом реже
WAIT_S = 600            # замена отложена до конца серии — проверить снова через 10 минут
OPEN_AGE_S = 600        # при открытии приложения список моложе 10 минут не перезапрашивается
FORCE_AGE_S = 10        # «Проверить сейчас»: от двойных нажатий
MIN_LIST = 100          # на OpenRouter сотни моделей; короче — ответ неполный, по нему ничего не менять


class _SyncReq(BaseModel):
    force: bool = False


class _PickReq(BaseModel):
    where: list[str]
    model: str          # что поставить (accept) или вернуть (revert)
    rev: int = 0        # запись журнала (revert)


def register(app: FastAPI, config_path: Path, base_config: Callable[[], CouncilConfig],
             runs_dir: Callable[[CouncilConfig], Path], catalog: ModelCatalog, lock: asyncio.Lock,
             busy: Callable[[], bool]) -> None:

    def store(cfg: CouncilConfig, part: dict[str, Any]) -> None:
        save(config_path, part, backups=runs_dir(cfg) / "config-backups")

    async def renew(why: str) -> bool:
        """Сверить модели настроек со списком и заменить устаревшие. Ошибки — в состояние, а не наружу.
        True — замена отложена: идёт серия."""
        models = catalog.items
        async with lock:
            cfg = base_config()
            rd = runs_dir(cfg)
            state = await asyncio.to_thread(A.load_state, rd)
            before = json.dumps(state)
            state["error"] = ""
            if len(models or []) < MIN_LIST:
                log.warning("список моделей неполный (%d) — модели не меняю", len(models or []))
                state["error"] = "OpenRouter прислал неполный список — модели не менялись"
            elif config_problem(config_path):
                state["error"] = "config.yaml повреждён — модели не менялись"
            else:
                data = editable(cfg)
                A.follow(state, data, models)
                items = A.plan(data, models, state)["change"]
                state["waiting"] = bool(items) and busy()
                if items and not state["waiting"]:
                    part = A.apply(data, items)
                    try:
                        await asyncio.to_thread(store, cfg, part)
                    except SettingsError as e:
                        log.warning("модели не обновлены: %s", e)
                        state["error"] = str(e)
                    else:
                        A.record(state, items, auto=True)
                        A.follow(state, {**data, **part}, models)
                        log.info("модели обновлены (%s): %s", why,
                                 "; ".join(f"{i['title']}: {i['from']} → {i['to']}" for i in items))
            if json.dumps(state) != before:
                try:
                    await asyncio.to_thread(A.save_state, rd, state)
                except OSError as e:
                    log.warning("состояние автообновления не сохранено: %s", e)
            return bool(state.get("waiting"))

    async def sync(why: str, max_age: float) -> float:
        """Загрузить список и обновить модели. Возвращает, через сколько секунд проверить снова (0 — не удалось)."""
        before = catalog.fetched_at
        short = len(catalog.items or []) < MIN_LIST  # прошлый ответ оборван — загрузить заново, не дожидаясь срока
        if not await catalog.refresh(0 if short else max_age):
            return 0
        if catalog.fetched_at != before:
            log.info("список моделей OpenRouter загружен (%s): %d", why, len(catalog.items or []))
        waiting = await renew(why)
        return 0 if len(catalog.items or []) < MIN_LIST else WAIT_S if waiting else EVERY_S

    async def loop() -> None:
        retry, why = RETRY_S, "запуск"
        while AUTOSTART:
            try:
                pause = await sync(why, 0)
            except Exception as e:  # noqa: BLE001 — фоновая задача не должна умереть до следующего раза
                log.warning("автообновление моделей: %r", e)
                pause = 0
            await asyncio.sleep(pause or retry)
            retry = RETRY_S if pause else min(retry * 2, 3600)
            why = "по расписанию"

    app.state.startup = [*getattr(app.state, "startup", []), loop]

    def view(cfg: CouncilConfig, state: dict[str, Any]) -> dict[str, Any]:
        """Состояние для страницы: когда загружен список, что заменено, что ждёт решения."""
        models = catalog.items
        data = editable(cfg)
        todo = A.plan(data, models, state) if models else {"held": [], "missing": []}
        now = {(tuple(u["where"]), u["model"]) for u in A.used(data)}  # вернуть можно, пока стоит та, на которую заменили
        history = [{**h, "items": [{**i, "back": bool(models and (tuple(i["where"]), i["to"]) in now and find(i["from"], models))}
                                     for i in h["items"]]}
                   for h in reversed(state["history"][-12:])]
        return {"available": bool(models), "fetched_at": catalog.fetched_at, "count": len(models or []),
                "error": state["error"] or (f"OpenRouter не ответил: {catalog.error}" if catalog.error else ""),
                "enabled": cfg.models_update.enabled, "waiting": bool(state.get("waiting")), "rev": state["rev"],
                "history": history, "held": todo["held"], "missing": todo["missing"]}

    async def status() -> dict[str, Any]:
        cfg = base_config()
        return view(cfg, await asyncio.to_thread(A.load_state, runs_dir(cfg)))

    @app.get("/api/models/updates")
    async def model_updates() -> dict[str, Any]:
        if catalog.items is None:
            await catalog.get()
        return await status()

    @app.post("/api/models/sync")
    async def model_sync(req: _SyncReq) -> dict[str, Any]:
        """Загрузить свежий список и обновить модели: при открытии приложения и по кнопке «Проверить сейчас»."""
        await sync("кнопка" if req.force else "открыто приложение", FORCE_AGE_S if req.force else OPEN_AGE_S)
        return await status()

    async def switch(change: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]]) -> dict[str, Any]:
        """Одна замена по кнопке: change(настройки, состояние) возвращает, что записать в config.yaml."""
        async with lock:
            cfg = base_config()
            rd = runs_dir(cfg)
            state = await asyncio.to_thread(A.load_state, rd)
            part = change(editable(cfg), state)
            try:
                await asyncio.to_thread(store, cfg, part)
            except SettingsError as e:
                raise HTTPException(400, str(e)) from e
            await asyncio.to_thread(A.save_state, rd, state)
            cfg = base_config()
        return {**view(cfg, state), "settings": editable(cfg)}

    @app.post("/api/models/accept")
    async def model_accept(req: _PickReq) -> dict[str, Any]:
        """Поставить предложенную новую версию: ту, что дороже предела, закреплённую или при выключенном автообновлении."""
        def change(data: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
            todo = A.plan(data, catalog.items or [], state)
            item = next((i for i in todo["held"] + todo["change"] if i["where"] == req.where and i["to"] == req.model), None)
            if item is None:
                raise HTTPException(409, "список изменился — обновите страницу")
            item = {k: v for k, v in item.items() if k != "why"}
            keep = [k for k in data["models_update"]["keep"] if k != item["from"]]
            A.record(state, [item], auto=False)
            log.info("модель заменена по кнопке: %s: %s → %s", item["title"], item["from"], item["to"])
            return {**A.apply(data, [item]), "models_update": {**data["models_update"], "keep": keep}}
        return await switch(change)

    @app.post("/api/models/revert")
    async def model_revert(req: _PickReq) -> dict[str, Any]:
        """Вернуть прежнюю модель и закрепить её: иначе следующая проверка снова поставила бы новую."""
        def change(data: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
            item = next((i for h in state["history"] if h["rev"] == req.rev for i in h["items"]
                         if i["where"] == req.where and i["from"] == req.model and not i.get("reverted")), None)
            part = A.apply(data, [item], back=True) if item else {}
            if not part:
                raise HTTPException(409, "эта модель с тех пор уже изменена — выберите нужную в строке участника")
            if catalog.items and not find(item["from"], catalog.items):
                raise HTTPException(400, f"{item['from_name']} больше нет на OpenRouter — вернуть нельзя")
            item["reverted"] = True
            state["rev"] += 1  # открытые формы и страницы увидят, что модели снова поменялись
            log.info("модель возвращена и закреплена: %s: %s", item["title"], item["from"])
            keep = [*[k for k in data["models_update"]["keep"] if k != item["from"]], item["from"]]
            return {**part, "models_update": {**data["models_update"], "keep": keep}}
        return await switch(change)
