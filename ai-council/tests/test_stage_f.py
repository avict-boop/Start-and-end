"""Этап Ф (14.12): убран «Путь к решению» и Telegram-бот; напоминание о приостановленных заседаниях закрывается;
серии в архиве идут по дате вместе с заседаниями и удаляются целиком; после обновления — главный экран."""
from __future__ import annotations

import time
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from council.web.app import create_app

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "council" / "web" / "static"


def _client(tmp_path, monkeypatch, delay=0.0):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    cfg = {"chair": "a", "runs_dir": str(tmp_path / "runs"),
           "members": [{"name": n, "model": f"m/{n}"} for n in "abc"]}
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    return TestClient(create_app(path, mock_delay=delay)), Path(cfg["runs_dir"])


def _series(c, n_parts=2):
    task = "Проверь компании: " + ", ".join(f"Company{i} Foods" for i in range(1, n_parts + 1))
    parts = [{"title": f"Пакет {i}", "question": f"{task}\n\nЧасть {i}: Company{i} Foods", "objects": [f"Company{i} Foods"]}
             for i in range(1, n_parts + 1)]
    r = c.post("/api/series", json={"title": "Проверка компаний", "task": task, "parts": parts,
                                    "request": {"mode": "research", "mock": True, "members": ["a", "b", "c"], "chair": "a"},
                                    "max_parallel": 1, "auto_summary": True})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _wait(c, sid, cond, tries=1800):  # до 90 с: на загруженной машине серия идёт дольше
    v = None
    for _ in range(tries):
        v = c.get(f"/api/series/{sid}").json()
        if cond(v):
            return v
        time.sleep(0.05)
    raise AssertionError(v)


# ------------------------------------------------------------ Ф1 «Путь к решению» убран

def test_decision_path_is_gone():
    assert not (STATIC / "decision-path.js").exists()
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    assert "pathSec" not in html and "decision-path" not in html
    for f in ("app.js", "settings.js", "style.css"):
        text = (STATIC / f).read_text(encoding="utf-8")
        assert "DecisionPath" not in text and "pathSec" not in text and ".dp-" not in text


# ------------------------------------------------------------ Ф2 Telegram-бот убран

def test_telegram_bot_is_gone_from_program():
    import subprocess
    import sys
    assert not (ROOT / "council" / "telegram" / "bot.py").exists()
    r = subprocess.run([sys.executable, "-m", "council", "--help"], cwd=ROOT, capture_output=True, text=True,
                       check=False)
    assert r.returncode == 0 and "telegram" not in r.stdout
    assert "council.telegram" not in (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert '"council", "web"' in (ROOT / "Dockerfile").read_text(encoding="utf-8")  # образ по умолчанию — сайт
    env = (ROOT / ".env.example").read_text(encoding="utf-8")
    assert "TELEGRAM" not in env and "WEB_MODE=tunnel" in env


def test_compose_runs_web_by_default_without_bot():
    d = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    assert "bot" not in d["services"]
    assert "profiles" not in d["services"]["web"]            # сайт поднимается и без профиля (туннель)
    assert d["services"]["caddy"]["profiles"] == ["https"]


def test_server_scripts_use_web_and_drop_old_bot():
    ctl = (ROOT / "deploy" / "web-control.sh").read_text(encoding="utf-8")
    assert "bot:/app/runs" not in ctl and "compose cp web:/app/runs" in ctl and 'compose cp "$tmp/runs/." web:/app/runs' in ctl
    assert ctl.count("--remove-orphans") >= 3 and "drop_old_bot" in ctl
    inst = (ROOT / "install.sh").read_text(encoding="utf-8")
    assert "setup_telegram" not in inst and "TELEGRAM_BOT_TOKEN" not in inst and "api.telegram.org" not in inst
    assert "run --rm bot" not in inst and "--remove-orphans" in inst and "/healthz" in inst


@pytest.mark.skipif(__import__("shutil").which("bash") is None, reason="нужен bash")
def test_drop_old_bot_removes_leftover_container(tmp_path):
    """Контейнер бота от прошлой версии убирается: docker подменён и «находит» один такой контейнер."""
    import os
    import shutil
    import subprocess
    app = tmp_path / "srv" / "ai-council"
    (app / "deploy").mkdir(parents=True)
    shutil.copy(ROOT / "deploy" / "web-control.sh", app / "deploy" / "web-control.sh")
    (app / "config.yaml").write_text("chair: a\n", encoding="utf-8")
    log = tmp_path / "docker.log"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "docker").write_text(f'#!/bin/sh\necho "$@" >> {log}\n'
                                    'case "$1" in ps) echo abc123 ;; esac\n', encoding="utf-8")
    (bin_dir / "docker").chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"}
    (app / "control").mkdir()
    (app / "control" / "request").write_text("restart\n", encoding="utf-8")
    r = subprocess.run(["bash", str(app / "deploy" / "web-control.sh"), "run"], env=env, capture_output=True, text=True,
                       check=False)
    assert r.returncode == 0, r.stdout + r.stderr
    calls = log.read_text()
    assert "label=com.docker.compose.service=bot" in calls and "rm -f abc123" in calls
    assert "compose up -d --force-recreate --remove-orphans" in calls
    assert "Остановлен Telegram-бот" in (app / "control" / "update.log").read_text(encoding="utf-8")


# ------------------------------------------------------------ Ф3 напоминание закрывается

def test_paused_reminder_has_close_button_remembered_per_session_set():
    js = (STATIC / "app.js").read_text(encoding="utf-8")
    a = js.index("async function loadPaused()")
    body = js[a:js.index("function goHome()", a)]
    assert 'id="pausedX"' in body and "Скрыть напоминание" in body
    assert "items.every((it) => hidden.has(it.id))" in body                   # новое заседание — снова видно
    assert "localStorage.setItem(PAUSED_HIDDEN, JSON.stringify(items.map((it) => it.id)))" in body


# ------------------------------------------------------------ Ф4 серии в архиве

def test_series_delete_removes_parts_summary_and_files(tmp_path, monkeypatch):
    c, runs = _client(tmp_path, monkeypatch)
    with c:
        sid = _series(c)
        v = _wait(c, sid, lambda v: v["status"] == "done")
        ids = [p["session_id"] for p in v["parts"]] + [v["summary"]["session_id"]]
        listed = {x["id"] for x in c.get("/api/sessions").json()["items"]}
        assert set(ids) <= listed
        r = c.delete(f"/api/series/{sid}")
        assert r.status_code == 200 and r.json()["sessions"] == 3
        assert c.get(f"/api/series/{sid}").status_code == 404
        assert not any(x["id"] == sid for x in c.get("/api/series").json()["items"])
        assert not set(ids) & {x["id"] for x in c.get("/api/sessions").json()["items"]}
        assert not any((runs / f"{i}.json").exists() for i in ids)
        assert not (runs / "series" / f"{sid}.json").exists()
        assert c.delete(f"/api/series/{sid}").status_code == 404
        assert c.delete("/api/series/не-серия").status_code == 404


def test_series_delete_stops_running_series(tmp_path, monkeypatch):
    c, runs = _client(tmp_path, monkeypatch, delay=0.05)
    with c:
        sid = _series(c, n_parts=3)
        v = _wait(c, sid, lambda v: any(p["status"] == "running" for p in v["parts"]))
        assert v["status"] == "running"
        r = c.delete(f"/api/series/{sid}")
        assert r.status_code == 200, r.text
        time.sleep(0.5)  # очередь серии остановлена — новые части не появляются
        assert c.get(f"/api/series/{sid}").status_code == 404
        assert c.get("/api/sessions").json()["items"] == []
        assert c.get("/api/paused").json()["items"] == []
        assert not list(runs.glob("*.json"))


def test_archive_lists_series_by_date_with_delete():
    js = (STATIC / "app.js").read_text(encoding="utf-8")
    assert "loadSeriesList" not in js and "seriesList" not in js                  # нет «закрепа» серий над архивом
    a = js.index("async function loadArchive()")
    body = js[a:js.index("function sessionItem(", a)]
    assert '.sort((x, y) => (x.k < y.k ? 1 : x.k > y.k ? -1 : 0))' in body      # серии и заседания — по дате
    assert "inSeries.has(it.series.id)" in body                                    # части — внутри серии
    assert 'data-ser-del="' in js and 'method: "DELETE"' in js[js.index("async function deleteSeries"):]
    assert 'id="serDel"' in js


# ------------------------------------------------------------ Ф5 после обновления — главный экран

def test_after_update_page_opens_main_screen():
    js = (STATIC / "settings.js").read_text(encoding="utf-8")
    a = js.index("function startPolling()")
    body = js[a:js.index("\n}\n", a)]
    i, j = body.index("history.replaceState(null, \"\", location.pathname + location.search)"), body.index("location.reload()")
    assert i < j                                                                    # адрес без #/settings — потом перезагрузка
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    assert 'sessionStorage.getItem("afterRestart")' in app and "Программа обновлена" in app
