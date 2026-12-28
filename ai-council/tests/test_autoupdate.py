"""Автообновление моделей: подбор новой версии той же линейки, запись в config.yaml, возврат, закрепление, гонки."""
import asyncio
import json
import time

import pytest
import yaml
from fastapi.testclient import TestClient

from council import autoupdate as A
from council.catalog import aliases, line, major, successor
from council.estimate import ModelCatalog
from council.web import models_api
from council.web.app import create_app


def model(mid, created, prompt=1.0, completion=5.0, name="", inputs=("text",), **more):
    return {"id": mid, "name": name or mid, "created": created, "context_length": 200000, "supported_parameters": [],
            "pricing": {"prompt": str(prompt / 1e6), "completion": str(completion / 1e6)},
            "architecture": {"input_modalities": list(inputs), "output_modalities": ["text"]}, **more}


def alias(mid, target):
    return {**model(mid, 1), "alias_target": {"slug": target, "name": target}}


# столько моделей, чтобы список не выглядел оборванным
FILLER = [model(f"other/thing{chr(97 + i // 26)}{chr(97 + i % 26)}-1", i) for i in range(models_api.MIN_LIST)]
CATALOG = [
    model("anthropic/claude-sonnet-5", 100, 2, 10, "Anthropic: Claude Sonnet 5"),
    model("anthropic/claude-sonnet-6", 200, 2, 10, "Anthropic: Claude Sonnet 6"),
    model("anthropic/claude-haiku-6", 300, 1, 5, "Anthropic: Claude Haiku 6"),
    model("openai/gpt-7", 100, 1, 5, "OpenAI: GPT-7"),
    model("openai/gpt-8", 200, 5, 25, "OpenAI: GPT-8"),
    model("google/gemini-5-argon", 100, name="Google: Gemini 5 Argon"),
    model("google/gemini-5-xenon", 90, name="Google: Gemini 5 Xenon"),
    model("google/voice-3", 100, inputs=("text", "audio"), name="Google: Voice 3"),
    model("google/voice-4", 200, inputs=("text",), name="Google: Voice 4"),
    alias("~google/gemini-pro-latest", "google/gemini-5-argon"),
    *FILLER,
]


# ------------------------------------------------------------ подбор

def test_line_keeps_size_and_variant_and_drops_version():
    assert line("anthropic/claude-sonnet-5.6") == line("anthropic/claude-sonnet-4.5") == "anthropic/claude-sonnet"
    assert line("deepseek/deepseek-v4-pro-0813") == line("deepseek/deepseek-v4-pro")
    assert line("qwen/qwen3.6-27b") != line("qwen/qwen4-9b")
    assert line("moonshotai/kimi-k3:free") != line("moonshotai/kimi-k3")
    assert line("openai/gpt-5-mini") != line("openai/gpt-5")
    assert line("google/gemini-3-pro-preview") == line("google/gemini-2.5-pro")
    assert [major(x) for x in ("anthropic/claude-sonnet-5.6", "moonshotai/kimi-k3.1-pro", "openai/gpt-4o",
                               "mistralai/mistral-large-2512", "x/name")] == [5, 3, 4, None, None]


def test_successor_stays_in_line():
    ms = [model("a/x-sonnet-1", 1), model("a/x-sonnet-2", 2), model("a/x-haiku-3", 3), model("a/x-sonnet-2:free", 4, 0, 0),
          model("a/x-sonnet-3-preview", 5), model("a/x-sonnet-9", 6, expiration_date="2027-01-01")]
    assert successor("a/x-sonnet-1", ms)["id"] == "a/x-sonnet-2"  # не Haiku, не бесплатная, не пробная, не уходящая
    assert successor("a/x-sonnet-2", ms) is None
    assert successor("a/x-sonnet-1:online", ms)["id"] == "a/x-sonnet-2:online"  # поиск у модели сохраняется
    assert successor("~a/x-sonnet-latest", ms) is None


def test_older_generation_released_later_is_not_newer():
    ms = [model("a/chat-v4", 10), model("a/chat-v3.9", 20)]
    assert successor("a/chat-v4", ms) is None
    assert successor("a/chat-v3.5", ms)["id"] == "a/chat-v3.9"


def test_missing_model_is_replaced_by_newest_of_line():
    assert successor("anthropic/claude-sonnet-3", CATALOG)["id"] == "anthropic/claude-sonnet-6"
    assert successor("nobody/unknown-1", CATALOG) is None


def test_pointer_moves_to_model_with_another_name():
    """У Gemini новое поколение называется иначе: преемника показывает указатель «latest», на который мы смотрели."""
    data = {"members": [{"name": "g", "model": "google/gemini-5-argon", "enabled": True}]}
    state = {"followed": {}}
    A.follow(state, data, CATALOG)
    assert state["followed"] == {"google/gemini-5-argon": ["~google/gemini-pro-latest"]}
    later = [m for m in CATALOG if not m["id"].startswith("~")]
    later += [model("google/gemini-6-krypton", 500), alias("~google/gemini-pro-latest", "google/gemini-6-krypton")]
    assert successor("google/gemini-5-argon", later) is None  # по имени не догадаться
    assert successor("google/gemini-5-argon", later, state["followed"]["google/gemini-5-argon"])["id"] == "google/gemini-6-krypton"
    assert aliases(later)["~google/gemini-pro-latest"] == "google/gemini-6-krypton"


def test_required_input_is_respected():
    assert successor("google/voice-3", CATALOG, need=("audio",)) is None  # новая не слышит звук
    assert successor("google/voice-3", CATALOG)["id"] == "google/voice-4"
    seeing = [model("a/v-1", 1, inputs=("text", "image")), model("a/v-2", 2)]
    assert successor("a/v-1", seeing) is None  # картинки во вложениях важнее новизны


# ------------------------------------------------------------ план, журнал, возврат

def settings(**rules):
    return {"members": [{"name": "claude", "model": "anthropic/claude-sonnet-5", "enabled": True},
                        {"name": "gpt", "model": "openai/gpt-7", "enabled": False}],
            "transcribe_model": "google/voice-3", "pilot_solo_model": "",
            "selection": {"experts": ["anthropic/claude-sonnet-5", "anthropic/claude-sonnet-6"]},
            "models_update": {"enabled": True, "max_price_ratio": 2.0, "keep": [], **rules}}


def test_plan_price_limit_pins_and_switch():
    state = {"followed": {}}
    p = A.plan(settings(), CATALOG, state)
    assert {(i["title"], i["to"]) for i in p["change"]} == {("claude", "anthropic/claude-sonnet-6"), ("эксперты", "anthropic/claude-sonnet-6")}
    assert [(i["title"], i["why"], i["ratio"]) for i in p["held"]] == [("gpt", "price", 5.0)]
    assert len(A.plan(settings(max_price_ratio=0), CATALOG, state)["change"]) == 3
    assert {i["why"] for i in A.plan(settings(keep=["anthropic/claude-sonnet-5"]), CATALOG, state)["held"]} == {"pinned", "price"}
    off = A.plan(settings(enabled=False), CATALOG, state)
    assert not off["change"] and {i["why"] for i in off["held"]} == {"off"}


def test_apply_and_replaced_chain():
    d = settings()
    part = A.apply(d, A.plan(d, CATALOG, {"followed": {}})["change"])
    assert part["members"][0]["model"] == "anthropic/claude-sonnet-6" and part["members"][1]["model"] == "openai/gpt-7"
    assert part["selection"]["experts"] == ["anthropic/claude-sonnet-6"]  # без повтора
    assert set(part) == {"members", "selection"} and d["members"][0]["model"].endswith("-5")
    h = lambda a, b, **k: {"rev": 1, "items": [{"from": a, "to": b, **k}]}  # noqa: E731
    assert A.replaced({"history": [h("a/1", "a/2"), h("a/2", "a/3")]}) == {"a/1": "a/3", "a/2": "a/3"}
    assert A.replaced({"history": [h("a/1", "a/2"), h("a/2", "a/3", reverted=True)]}) == {"a/1": "a/2"}


def test_paused_selection_keeps_its_models():
    state = {"history": [{"rev": 1, "items": [{"from": "anthropic/claude-sonnet-5", "to": "anthropic/claude-sonnet-6"},
                                              {"from": "gone/m-1", "to": "gone/m-2"}]}]}
    was = {"search_model": "anthropic/claude-sonnet-5", "dossier_model": "gone/m-1", "experts": ["anthropic/claude-sonnet-5", "x/y-1"],
           "list_reader": "openai/gpt-7", "top_n": 5}
    now = {"search_model": "anthropic/claude-sonnet-6", "dossier_model": "gone/m-2", "experts": ["anthropic/claude-sonnet-6", "x/y-1"],
           "list_reader": "openai/gpt-8", "top_n": 9}
    assert A.for_paused(now, was, state, CATALOG) == {
        "search_model": "anthropic/claude-sonnet-5",  # сменило автообновление — заседание доделает на прежней
        "dossier_model": "gone/m-2",  # прежней больше нет
        "experts": ["anthropic/claude-sonnet-5", "x/y-1"], "list_reader": "openai/gpt-8", "top_n": 9}  # это сменил человек


# ------------------------------------------------------------ сайт

@pytest.fixture
def site(tmp_path, monkeypatch):
    """Сайт со своим списком моделей вместо OpenRouter: box["models"] — что он пришлёт (или исключение)."""
    box = {"models": CATALOG, "calls": 0}

    class Fake:
        def __init__(self, *a, **k): ...
        async def aclose(self): ...
        async def list_models(self):
            box["calls"] += 1
            if isinstance(box["models"], Exception):
                raise box["models"]
            return box["models"]
    monkeypatch.setattr("council.client.OpenRouterClient", Fake)
    path = tmp_path / "config.yaml"
    path.write_text("# мои пометки\nchair: claude\nmin_quorum: 1\ntranscribe_model: google/voice-3\nruns_dir: "
                    f"{tmp_path / 'runs'}\nfact_check:\n  model: other/checker-1\nmembers:\n"
                    "  - name: claude\n    model: anthropic/claude-sonnet-5  # главный\n"
                    "  - name: gpt\n    model: openai/gpt-7\n", encoding="utf-8")
    box["path"] = path
    box["read"] = lambda: {m["name"]: m["model"] for m in yaml.safe_load(path.read_text(encoding="utf-8"))["members"]}
    app = create_app(path, mock_delay=0)
    with TestClient(app) as c:
        yield c, box


def test_sync_replaces_models_and_keeps_file(site):
    c, box = site
    r = c.post("/api/models/sync", json={}).json()
    assert r["available"] and r["count"] == len(CATALOG) and not r["error"]
    assert box["read"]() == {"claude": "anthropic/claude-sonnet-6", "gpt": "openai/gpt-7"}  # GPT-8 в 5 раз дороже
    text = box["path"].read_text(encoding="utf-8")
    assert "# мои пометки" in text and "# главный" in text
    assert [i["title"] for i in r["held"]] == ["gpt"] and r["history"][0]["items"][0]["to_name"] == "Claude Sonnet 6"
    assert list((box["path"].parent / "runs" / "config-backups").glob("config-*.yaml"))
    cfg = c.get("/api/config").json()
    assert cfg["models_rev"] == 1 and cfg["models_replaced"] == {"anthropic/claude-sonnet-5": "anthropic/claude-sonnet-6"}
    assert cfg["models_news"]["auto"] and cfg["members"][0]["model"] == "anthropic/claude-sonnet-6"
    before = box["calls"]
    assert c.post("/api/models/sync", json={}).json()["rev"] == 1  # второй раз менять нечего
    assert box["calls"] == before  # и список моложе 10 минут не перезапрашивается
    assert "models" not in c.get("/api/sessions").text  # служебные файлы не попали в архив


def test_list_is_loaded_on_every_start(site, monkeypatch):
    _, box = site
    monkeypatch.setattr(models_api, "AUTOSTART", True)
    before = box["calls"]
    with TestClient(create_app(box["path"], mock_delay=0)) as c:
        for _ in range(100):
            if box["read"]()["claude"] == "anthropic/claude-sonnet-6":
                break
            time.sleep(0.05)
        assert box["read"]()["claude"] == "anthropic/claude-sonnet-6" and box["calls"] == before + 1
        assert c.get("/api/models/updates").json()["count"] == len(CATALOG)


def test_accept_expensive_and_revert_pins(site):
    c, box = site
    c.post("/api/models/sync", json={})
    r = c.post("/api/models/accept", json={"where": ["members", "gpt"], "model": "openai/gpt-8"}).json()
    assert box["read"]()["gpt"] == "openai/gpt-8" and not r["held"] and r["rev"] == 2
    assert r["settings"]["members"][1]["model"] == "openai/gpt-8"
    r = c.post("/api/models/revert", json={"where": ["members", "claude"], "model": "anthropic/claude-sonnet-5", "rev": 1}).json()
    assert box["read"]()["claude"] == "anthropic/claude-sonnet-5"
    assert r["settings"]["models_update"]["keep"] == ["anthropic/claude-sonnet-5"]
    r = c.post("/api/models/sync", json={"force": True}).json()  # закреплённую не меняет, а только предлагает
    assert box["read"]()["claude"] == "anthropic/claude-sonnet-5" and [i["why"] for i in r["held"]] == ["pinned"]
    assert c.post("/api/models/revert", json={"where": ["members", "claude"], "model": "anthropic/claude-sonnet-5",
                                              "rev": 1}).status_code == 409
    assert "anthropic/claude-sonnet-5" not in c.get("/api/config").json()["models_replaced"]
    r = c.post("/api/models/accept", json={"where": ["members", "claude"], "model": "anthropic/claude-sonnet-6"}).json()
    assert box["read"]()["claude"] == "anthropic/claude-sonnet-6" and not r["settings"]["models_update"]["keep"]
    assert c.post("/api/models/accept", json={"where": ["members", "claude"], "model": "x/y"}).status_code == 409


def test_open_form_does_not_bring_old_models_back(site):
    """Настройки открыты, в это время модели обновились: сохранение чужой правки не возвращает старую модель."""
    c, box = site
    form = c.get("/api/settings").json()
    c.post("/api/models/sync", json={})
    form["settings"]["max_cost_usd"] = 3.5
    r = c.put("/api/settings", json={**form["settings"], "models_rev": form["models_rev"]}).json()
    assert r["settings"]["max_cost_usd"] == 3.5 and r["models_rev"] == 1
    assert box["read"]()["claude"] == "anthropic/claude-sonnet-6"


def test_older_model_chosen_by_hand_is_pinned(site):
    c, box = site
    c.post("/api/models/sync", json={})
    s = c.get("/api/settings").json()
    s["settings"]["members"][0]["model"] = "anthropic/claude-sonnet-5"
    r = c.put("/api/settings", json={**s["settings"], "models_rev": s["models_rev"]}).json()
    assert r["settings"]["models_update"]["keep"] == ["anthropic/claude-sonnet-5"]
    assert any("закреплена" in w for w in r["warnings"])
    c.post("/api/models/sync", json={"force": True})
    assert box["read"]()["claude"] == "anthropic/claude-sonnet-5"
    s = r["settings"]
    s["members"][0]["model"] = "anthropic/claude-haiku-6"  # модель сменили — старое закрепление снимается
    assert c.put("/api/settings", json=s).json()["settings"]["models_update"]["keep"] == []


def test_switched_off_only_offers(site):
    c, box = site
    assert c.put("/api/settings", json={"models_update": {"enabled": False}}).status_code == 200
    r = c.post("/api/models/sync", json={"force": True}).json()
    assert box["read"]()["claude"] == "anthropic/claude-sonnet-5" and {i["why"] for i in r["held"]} == {"off"}


@pytest.mark.parametrize("answer, says", [(RuntimeError("нет связи"), "не ответил"), ([], "не ответил"),
                                          (CATALOG[:5], "неполный")])
def test_bad_answer_changes_nothing(site, answer, says):
    c, box = site
    box["models"] = answer
    r = c.post("/api/models/sync", json={}).json()
    assert says in r["error"] and box["read"]()["claude"] == "anthropic/claude-sonnet-5"
    box["models"] = CATALOG
    c.post("/api/models/sync", json={"force": True})
    assert box["read"]()["claude"] == "anthropic/claude-sonnet-6"


def test_list_without_key_has_no_empty_authorization():
    """Без ключа (демо) список моделей тоже нужен: он открыт, а пустой «Bearer» запрос ломал."""
    import httpx

    from council.client import OpenRouterClient
    seen = []

    def answer(req):
        seen.append(req.headers)
        return httpx.Response(200, json={"data": [{"id": "a/b"}]})

    async def go(key):
        client = OpenRouterClient(key, transport=httpx.MockTransport(answer))
        await client.list_models()
        await client.aclose()
    asyncio.run(go(""))
    asyncio.run(go("test-key"))
    assert "authorization" not in seen[0] and seen[1]["authorization"] == "Bearer test-key"


def test_unwritable_config_is_reported(site, monkeypatch):
    from council.settings import SettingsError
    c, box = site

    def refuse(*a, **k):
        raise SettingsError("нет прав на запись config.yaml")
    monkeypatch.setattr(models_api, "save", refuse)
    r = c.post("/api/models/sync", json={}).json()
    assert "нет прав" in r["error"] and r["rev"] == 0
    assert c.post("/api/models/accept", json={"where": ["members", "gpt"], "model": "openai/gpt-8"}).status_code == 400


def test_waits_for_running_series(tmp_path, monkeypatch):
    """Части серии идут одна за другой на текущих настройках: посреди серии модели не меняются."""
    from fastapi import FastAPI

    from council.config import load_config
    path = tmp_path / "config.yaml"
    path.write_text("chair: claude\nmin_quorum: 1\nmembers:\n  - name: claude\n    model: anthropic/claude-sonnet-5\n", encoding="utf-8")
    catalog = ModelCatalog()
    catalog._models, catalog.fetched_at, catalog._ts = CATALOG, time.time(), time.time()
    app, busy = FastAPI(), [True]
    models_api.register(app, path, lambda: load_config(path), lambda cfg: tmp_path / "runs", catalog, asyncio.Lock(), lambda: busy[0])
    with TestClient(app) as c:
        assert c.post("/api/models/sync", json={}).json()["waiting"] and "claude-sonnet-5\n" in path.read_text(encoding="utf-8")
        busy[0] = False
        r = c.post("/api/models/sync", json={}).json()
        assert not r["waiting"] and "claude-sonnet-6" in path.read_text(encoding="utf-8")


def test_catalog_survives_restart_without_network(tmp_path, monkeypatch):
    answers = [CATALOG, RuntimeError("нет связи")]

    class Fake:
        def __init__(self, *a, **k): ...
        async def aclose(self): ...
        async def list_models(self):
            a = answers.pop(0)
            if isinstance(a, Exception):
                raise a
            return a
    monkeypatch.setattr("council.client.OpenRouterClient", Fake)
    f = tmp_path / "notes" / "models.json"
    first = ModelCatalog(cache=lambda: f)
    assert asyncio.run(first.refresh()) and json.loads(f.read_text(encoding="utf-8"))["models"]
    second = ModelCatalog(cache=lambda: f)
    assert len(asyncio.run(second.get())) == len(CATALOG)  # OpenRouter не ответил — взят список с диска
    assert second.fetched_at == first.fetched_at and "нет связи" in second.error


def test_voice_model_and_repeat(site):
    """Модели голоса на OpenRouter больше нет — ставится та, что понимает звук."""
    c, box = site
    box["models"] = [m for m in CATALOG if m["id"] != "google/voice-3"] + [model("google/voice-3.5", 150, inputs=("text", "audio"))]
    c.post("/api/models/sync", json={})
    assert yaml.safe_load(box["path"].read_text(encoding="utf-8"))["transcribe_model"] == "google/voice-3.5"
