"""Аудит, этап У1 «Сохранность данных»: F-01 config.yaml, F-02 журнал, F-03 повреждённое заседание, F-04 бот."""
import json

import pytest
import yaml
from fastapi.testclient import TestClient

from council import config as config_mod
from council import safefile
from council.archive import Archive, SessionDamaged
from council.checkpoint import Journal
from council.config import config_problem, load_config
from council.settings import SettingsError, save
from council.web.app import create_app

CFG = {"chair": "a", "devil_advocate": "b",
       "members": [{"name": n, "model": f"m/{n}"} for n in "abc"]}


@pytest.fixture(autouse=True)
def _fresh_cache():
    config_mod._LAST_GOOD.clear()
    config_mod._PROBLEMS.clear()
    yield
    config_mod._LAST_GOOD.clear()
    config_mod._PROBLEMS.clear()


def write_cfg(tmp_path, **extra):
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({**CFG, "runs_dir": str(tmp_path / "runs"), **extra}, allow_unicode=True),
                    encoding="utf-8")
    return path


# ------------------------------------------------------------ F-02 журнал

def test_journal_cut_in_the_middle_of_a_cyrillic_letter(tmp_path):
    p = tmp_path / "journal.jsonl"
    good = json.dumps({"t": "cost", "member": "a", "calls": 1, "prompt": 1, "completion": 1, "cached": 0,
                       "cost": 0.5}, ensure_ascii=False) + "\n"
    broken = json.dumps({"t": "entry", "entry": {"text": "Длинный ответ на русском"}}, ensure_ascii=False)
    raw = broken.encode("utf-8")
    cut = raw[:raw.index("ответ".encode("utf-8")) + 1]  # обрыв посреди двухбайтовой буквы «о»
    p.write_bytes(good.encode("utf-8") + cut)
    j = Journal(p)  # раньше: UnicodeDecodeError — продолжение заседания не открывалось
    assert [c["cost"] for c in j.costs] == [0.5]
    j.cost("b", 1, 1, 1, 0, 0.25)
    assert [c["cost"] for c in Journal(p).costs] == [0.5, 0.25]  # следующая запись не приклеилась к обрывку


def test_journal_skips_non_object_lines(tmp_path):
    p = tmp_path / "journal.jsonl"
    p.write_text('[1, 2]\n"строка"\n' + json.dumps({"t": "cost", "member": "a", "calls": 1, "prompt": 1,
                                                    "completion": 1, "cached": 0, "cost": 1.0}) + "\n",
                 encoding="utf-8")
    assert len(Journal(p).costs) == 1


# ------------------------------------------------------------ F-01 config.yaml

def test_broken_config_falls_back_to_last_good(tmp_path):
    path = write_cfg(tmp_path)
    assert load_config(path, fallback=True).chair == "a" and config_problem(path) is None
    path.write_text(path.read_text(encoding="utf-8")[:25], encoding="utf-8")  # обрезан при записи
    with pytest.raises(ValueError):
        load_config(path)  # командная строка — строго: сразу показать ошибку
    cfg = load_config(path, fallback=True)
    assert [m.name for m in cfg.members] == ["a", "b", "c"]
    assert "повреждён" in config_problem(path) and "Резервные копии" in config_problem(path)
    path.write_text("", encoding="utf-8")  # пустой файл — тоже не «настройки по умолчанию»
    assert load_config(path, fallback=True).chair == "a"
    write_cfg(tmp_path)
    load_config(path, fallback=True)
    assert config_problem(path) is None  # файл исправлен — предупреждение снято


def test_broken_config_after_restart_uses_newest_readable_backup(tmp_path):
    path = write_cfg(tmp_path)
    backups = tmp_path / "runs" / "config-backups"
    backups.mkdir(parents=True)
    (backups / "config-20260101-000000.yaml").write_text(yaml.safe_dump({**CFG, "chair": "b"}), encoding="utf-8")
    (backups / "config-20260102-000000.yaml").write_text("chair: [", encoding="utf-8")  # сама копия битая
    path.write_text("chair: a\nmembers:\n  - name: a\n    mod", encoding="utf-8")
    cfg = load_config(path, fallback=True)  # памяти нет (перезапуск) — берётся свежая читаемая копия
    assert cfg.chair == "b" and "config-20260101-000000.yaml" in config_problem(path)


def test_broken_config_without_any_good_copy_still_fails(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("chair: [", encoding="utf-8")
    with pytest.raises(ValueError):
        load_config(path, fallback=True)


def test_save_restores_old_text_when_write_fails(tmp_path, monkeypatch):
    path = write_cfg(tmp_path)
    before = path.read_text(encoding="utf-8")

    def no_space(f):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(safefile, "_fsync", no_space)
    calls = []
    real_open = open

    def open_once_fails(*a, **k):  # первая запись (новый текст) обрывается, возврат прежнего проходит
        calls.append(a)
        if len(calls) == 2:
            monkeypatch.setattr(safefile, "_fsync", lambda f: f.flush())
        return real_open(*a, **k)

    monkeypatch.setattr("builtins.open", open_once_fails)
    with pytest.raises(SettingsError, match="оставлены прежние"):
        save(path, {"max_cost_usd": 3.0}, backups=tmp_path / "runs" / "config-backups")
    monkeypatch.undo()
    assert path.read_text(encoding="utf-8") == before


def test_save_refuses_when_disk_is_full(tmp_path, monkeypatch):
    path = write_cfg(tmp_path)
    before = path.read_text(encoding="utf-8")
    monkeypatch.setattr(safefile, "free_space", lambda p: 10)
    with pytest.raises(SettingsError, match="мало места"):
        save(path, {"max_cost_usd": 3.0})
    assert path.read_text(encoding="utf-8") == before


def test_save_into_broken_config_asks_to_restore_backup(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("chair: a\nmembers: [", encoding="utf-8")
    with pytest.raises(SettingsError, match="резервную копию"):
        save(path, {"max_cost_usd": 3.0})


def test_site_keeps_working_and_restores_backup_with_broken_config(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    path = write_cfg(tmp_path)
    with TestClient(create_app(path, mock_delay=0)) as c:
        assert c.put("/api/settings", json={"max_cost_usd": 4.0}).status_code == 200  # появилась копия
        assert c.get("/api/config").json()["config_problem"] is None
        path.write_text(path.read_text(encoding="utf-8")[:30], encoding="utf-8")
        r = c.get("/api/config")
        assert r.status_code == 200 and "повреждён" in r.json()["config_problem"]
        assert [m["name"] for m in r.json()["members"]] == ["a", "b", "c"]
        assert "повреждён" in c.get("/api/settings").json()["config_problem"]
        r = c.put("/api/settings", json={"max_cost_usd": 5.0})
        assert r.status_code == 400 and "резервную копию" in r.json()["detail"]
        items = c.get("/api/settings/backups").json()["items"]
        assert items
        assert c.post(f"/api/settings/restore/{items[0]}").status_code == 200
        assert c.get("/api/config").json()["config_problem"] is None
        assert load_config(path).chair == "a"


def test_restore_works_after_restart_with_broken_config(tmp_path, monkeypatch):
    """Перезапуск сервера при битом config.yaml: копии и их возврат доступны (раньше всё отвечало 500)."""
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    path = write_cfg(tmp_path)
    backups = tmp_path / "runs" / "config-backups"
    backups.mkdir(parents=True)
    (backups / "config-20260101-000000.yaml").write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    path.write_bytes(b"\xff\xfe chair")  # не UTF-8
    with TestClient(create_app(path, mock_delay=0)) as c:
        assert c.get("/api/config").status_code == 200
        assert c.get("/api/settings/backups").json()["items"] == ["config-20260101-000000.yaml"]
        assert c.post("/api/settings/restore/config-20260101-000000.yaml").status_code == 200
    assert load_config(path).chair == "a"


def test_write_in_place_verifies_and_keeps_old_on_mismatch(tmp_path, monkeypatch):
    p = tmp_path / "f.yaml"
    p.write_text("old", encoding="utf-8")
    real = type(p).read_text
    monkeypatch.setattr(type(p), "read_text", lambda self, *a, **k: "мусор" if self == p else real(self, *a, **k))
    with pytest.raises(safefile.WriteError):
        safefile.write_in_place(p, "new", "old")
    monkeypatch.undo()
    assert p.read_text(encoding="utf-8") == "old"


# ------------------------------------------------------------ F-04 настройки чатов бота

def test_write_atomic_keeps_old_file_when_replace_fails(tmp_path, monkeypatch):
    p = tmp_path / "telegram_settings.json"
    p.write_text('{"1": {}}', encoding="utf-8")

    def boom(a, b):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(safefile.os, "replace", boom)
    with pytest.raises(OSError):
        safefile.write_atomic(p, '{"2": {}}')
    assert p.read_text(encoding="utf-8") == '{"1": {}}'
    assert [x.name for x in tmp_path.iterdir()] == ["telegram_settings.json"]  # временный файл убран


def test_bot_saves_chat_settings_atomically(tmp_path, monkeypatch):
    from council.telegram import bot as bot_mod
    used = []
    monkeypatch.setattr(bot_mod, "write_atomic", lambda p, t: used.append(p) or p.write_text(t, encoding="utf-8"))
    path = write_cfg(tmp_path)

    class Api:
        pass

    b = bot_mod.CouncilBot(Api(), path, allowed_users={1})
    b.chat_settings(1)
    b._save_settings()
    assert used == [b.settings_path] and json.loads(b.settings_path.read_text(encoding="utf-8"))


# ------------------------------------------------------------ F-03 повреждённое заседание

@pytest.mark.parametrize("content", ['{"question": "Вопрос", "verd', "", "[1, 2, 3]",
                                     '{"question": null, "verdict": "x", "stats": 5}',
                                     '{"question": "Вопрос", "verdict": {}, "stats": 5}'])
def test_damaged_session_gives_clear_message(tmp_path, monkeypatch, content):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    path = write_cfg(tmp_path)
    runs = tmp_path / "runs"
    runs.mkdir()
    sid = "20260101-000000-вопрос"
    (runs / f"{sid}.json").write_text(content, encoding="utf-8")
    with pytest.raises(SessionDamaged):
        Archive(runs).load(sid)
    with TestClient(create_app(path, mock_delay=0), raise_server_exceptions=False) as c:
        for url in (f"/api/sessions/{sid}/costs", f"/api/sessions/{sid}/request",
                    f"/api/sessions/{sid}/report?format=md", f"/api/sessions/{sid}/report?format=docx"):
            r = c.get(url)
            assert r.status_code == 422 and "Файл заседания повреждён" in r.json()["detail"], url
        r = c.get(f"/api/sessions/{sid}/report?format=html")
        assert r.status_code == 422 and "Файл заседания повреждён" in r.text and "В приложение" in r.text
        assert c.get("/api/sessions").status_code == 200  # список архива по-прежнему открывается
