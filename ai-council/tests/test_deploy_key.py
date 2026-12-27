"""Ключ сервера для GitHub: служба создаёт его сама, сайт показывает открытую часть, а когда репозиторий закрыт,
обновления скачиваются и проверяются по этому ключу (SSH через порт 443) — от пользователя нужна только кнопка."""
import base64
import hashlib
import json
import os
import shutil
import subprocess
import time as _time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
COMMIT = "a" * 40
VER = {"commit": COMMIT, "date": "2026-12-01T10:00:00+00:00", "subject": "Старое", "branch": "work",
       "source": "stable", "remote": "https://github.com/owner/repo.git"}
BLOB = b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + bytes(range(32))
PUB = "ssh-ed25519 " + base64.b64encode(BLOB).decode() + " ai-council-server"
FINGERPRINT = "SHA256:" + base64.b64encode(hashlib.sha256(BLOB).digest()).decode().rstrip("=")
REAL_CLIENT = httpx.AsyncClient


def make_app(tmp_path, monkeypatch, password=None):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("WEB_USER", raising=False)
    p = tmp_path / "config.yaml"
    shutil.copy(ROOT / "config.yaml", p)
    p.write_text(p.read_text(encoding="utf-8").replace("runs_dir: runs", f"runs_dir: {tmp_path / 'runs'}"),
                 encoding="utf-8")
    (tmp_path / "control").mkdir()
    (tmp_path / "control" / "version.json").write_text(json.dumps(VER), encoding="utf-8")
    from council.web.app import create_app
    return create_app(p, mock_delay=0, password=password)


def closed_github(monkeypatch):
    """GitHub без ключа не показывает закрытый репозиторий: 404 на любой запрос."""
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(404)
    monkeypatch.setattr("council.web.admin.httpx.AsyncClient",
                        lambda **kw: REAL_CLIENT(transport=httpx.MockTransport(handler), **kw))
    return seen


def test_public_key_is_served_without_password(tmp_path, monkeypatch):
    app = make_app(tmp_path, monkeypatch, password="secret")
    with TestClient(app) as c:
        # запуск новой версии: ключа ещё нет — сайт попросил службу его создать (тихой заявкой)
        assert (tmp_path / "control" / "request").read_text().strip() == "check"
        assert c.get("/deploy-key.pub").status_code == 404
        (tmp_path / "control" / "deploy-key.pub").write_text(PUB + "\n")
        r = c.get("/deploy-key.pub")  # без пароля: открытую часть ключа можно показывать
        assert r.status_code == 200 and r.text == PUB + "\n" and r.headers["content-type"].startswith("text/plain")
        assert c.get("/api/system").status_code == 401  # остальное — по-прежнему с паролем
        sys = c.get("/api/system", auth=("admin", "secret")).json()
        assert sys["deploy_key"]["fingerprint"] == FINGERPRINT and sys["deploy_key"]["public"] == PUB
        assert sys["pending"] is False  # тихая проверка — не «операция выполняется»
        # что-то другое вместо ключа (или закрытая часть) — не отдаётся
        for bad in ("-----BEGIN OPENSSH PRIVATE KEY-----\nAAAA\n", "ssh-rsa AAAAB3NzaC1yc2E= x", PUB + " \n<script>"):
            (tmp_path / "control" / "deploy-key.pub").write_text(bad)
            assert c.get("/deploy-key.pub").status_code == 404


def test_key_request_waits_while_service_is_busy_with_update(tmp_path, monkeypatch):
    """Новая версия сайта запускается посреди обновления: служба занята — попросить ключ, когда освободится."""
    monkeypatch.setattr("council.web.admin.KEY_WAIT_S", 0.2)  # 80 попыток — запас ~16 с даже под нагрузкой
    ctl = tmp_path / "control"
    app = make_app(tmp_path, monkeypatch)
    (ctl / "status.json").write_text(json.dumps({"state": "running", "action": "update"}))
    with TestClient(app) as c:
        c.get("/healthz")
        assert not (ctl / "request").exists()  # обновление ещё идёт — не мешаем
        (ctl / "status.json").write_text(json.dumps({"state": "done", "action": "update"}))
        for _ in range(200):
            if (ctl / "request").exists():
                break
            c.get("/healthz")
            _time.sleep(0.05)
        assert (ctl / "request").read_text().strip() == "check"


def test_closed_repo_is_checked_by_server_service(tmp_path, monkeypatch):
    app = make_app(tmp_path, monkeypatch)
    ctl = tmp_path / "control"

    class Clock:
        shift = 0.0

        def time(self):
            return _time.time() + self.shift

        def strftime(self, *a):
            return _time.strftime(*a)
    clock = Clock()
    monkeypatch.setattr("council.web.admin.time", clock)
    seen = closed_github(monkeypatch)
    with TestClient(app) as c:
        assert (ctl / "request").read_text().strip() == "check"
        # сайт к закрытому репозиторию не пускают — ждём службу, а не пугаем ошибкой
        d = c.get("/api/system/check").json()
        assert d["checking"] is True and d["behind"] is None and d["via"] == "server"
        # служба проверила (по своему ключу) и записала, что нашла
        (ctl / "request").unlink()
        (ctl / "remote.json").write_text(json.dumps({
            "ok": True, "head": COMMIT, "branch": "stable", "commit": "c" * 40, "behind": 2, "via": "ssh",
            "commits": [{"sha": "ccccccc", "date": "2026-12-03T10:00:00+00:00", "title": "Второе"},
                        {"sha": "bbbbbbb", "date": "2026-12-02T10:00:00+00:00", "title": "Первое"}],
            "error": "", "checked_at": clock.time()}))
        d = c.get("/api/system/check").json()
        assert d["behind"] == 2 and [x["title"] for x in d["commits"]] == ["Второе", "Первое"]
        assert d["checking"] is False and d["via"] == "server"
        # закрытость запомнена: GitHub зря не спрашиваем при каждом открытии настроек
        n = len(seen)
        assert c.get("/api/system/check").json()["behind"] == 2 and len(seen) == n
        # «Проверить обновления» через минуту — служба проверяет заново, старый ответ пока виден
        clock.shift = 120
        d = c.get("/api/system/check?force=1").json()
        assert d["behind"] == 2 and d["checking"] is True and (ctl / "request").read_text().strip() == "check"
        # кнопка «Обновить» заменяет тихую проверку, а не отказывает «операция выполняется»
        r = c.post("/api/system/update")
        assert r.status_code == 200 and (ctl / "request").read_text().strip() == "update"
        assert c.post("/api/system/restart").status_code == 409  # а настоящую заявку — нет
        (ctl / "request").unlink()
        # служба не смогла: ключ сервера не подключён к репозиторию — понятная причина
        clock.shift = 400
        (ctl / "remote.json").write_text(json.dumps({
            "ok": False, "head": COMMIT, "behind": 0, "commits": [], "via": "",
            "error": "GitHub не пускает сервер: ключ сервера ещё не подключён", "checked_at": clock.time()}))
        r = c.get("/api/system/check")
        assert r.status_code == 502 and "ключ сервера ещё не подключён" in r.json()["detail"]
        # сведения о прошлой версии (до обновления) не выдаются за текущие; служба не отвечает — что делать
        (ctl / "remote.json").write_text(json.dumps({"ok": True, "head": "f" * 40, "behind": 5, "commits": [],
                                                     "checked_at": clock.time()}))
        assert c.get("/api/system/check").json()["checking"] is True  # попросил службу
        (ctl / "request").unlink()
        clock.shift = 600
        (ctl / "request").write_text("restart\n")  # служба занята другим — новую заявку не оставить
        r = c.get("/api/system/check")
        assert r.status_code == 502 and "Обновить программу" in r.json()["detail"]


def _git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                        "GIT_COMMITTER_EMAIL": "t@t"})


@pytest.mark.skipif(shutil.which("git") is None, reason="нужен git")
def test_service_creates_key_and_updates_closed_repo_over_ssh(tmp_path):
    origin = tmp_path / "origin"
    (origin / "ai-council" / "deploy").mkdir(parents=True)
    shutil.copy(ROOT / "deploy" / "web-control.sh", origin / "ai-council" / "deploy" / "web-control.sh")
    (origin / "ai-council" / "config.yaml").write_text("chair: a\n", encoding="utf-8")
    (origin / "ai-council" / "app.txt").write_text("v1\n", encoding="utf-8")
    _git(origin, "init", "-q", "-b", "main")
    _git(origin, "add", ".")
    _git(origin, "commit", "-q", "-m", "v1")
    _git(origin, "branch", "stable")
    server = tmp_path / "server"
    _git(tmp_path, "clone", "-q", str(origin), str(server))
    _git(server, "remote", "set-url", "origin", "https://github.com/owner/repo.git")
    app = server / "ai-council"
    (origin / "ai-council" / "app.txt").write_text("v2\n", encoding="utf-8")
    _git(origin, "commit", "-q", "-am", "v2: по ключу сервера")
    _git(origin, "branch", "-f", "stable")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "docker").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (tmp_path / "key.pub").write_text(PUB + "\n")
    # ssh-keygen: создаёт «ключ» по -f; -l — отпечаток
    (bin_dir / "ssh-keygen").write_text(
        '#!/bin/sh\nf=""; l=""\nwhile [ $# -gt 0 ]; do case "$1" in -f) f="$2"; shift;; -l|-lf) l=1;; esac; shift; done\n'
        f'if [ -n "$l" ]; then echo "256 {FINGERPRINT} ai-council-server (ED25519)"; exit 0; fi\n'
        f'echo PRIVATE > "$f"; cp {tmp_path}/key.pub "$f.pub"\n', encoding="utf-8")
    real_git = shutil.which("git")
    # «GitHub»: без ключа сервера закрыт (как настоящий — git просит логин и не получает его);
    # с ключом (GIT_SSH_COMMAND) — отдаёт репозиторий; адрес GitHub подменяется на локальный origin
    (bin_dir / "git").write_text(
        f'#!/bin/sh\necho "ARGS $*" >> {tmp_path}/git.log\n'
        f'case "$*" in *ls-remote*|*fetch*)\n'
        f'  if [ -z "$GIT_SSH_COMMAND" ]; then echo "fatal: could not read Username" >&2; exit 128; fi\n'
        f'  echo "SSH $GIT_SSH_COMMAND" >> {tmp_path}/git.log\n'
        f'  exec {real_git} -c "url.{origin}.insteadOf=https://github.com/owner/repo.git" "$@";;\n'
        f'esac\nexec {real_git} "$@"\n', encoding="utf-8")
    for f in bin_dir.iterdir():
        f.chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"}
    ctl = app / "control"
    ctl.mkdir()
    script = app / "deploy" / "web-control.sh"

    # 1) тихая проверка: ключ создан, открытая часть — сайту, новая версия найдена по SSH; кнопки не тронуты
    (ctl / "request").write_text("check\n")
    r = subprocess.run(["bash", str(script), "run"], env=env, capture_output=True, text=True, check=False)
    assert r.returncode == 0, r.stdout + r.stderr
    assert not (ctl / "request").exists() and not (ctl / "status.json").exists()
    deploy = app / ".deploy"
    assert (deploy.stat().st_mode & 0o777) == 0o700 and ((deploy / "id_ed25519").stat().st_mode & 0o777) == 0o600
    assert (ctl / "deploy-key.pub").read_text().strip() == PUB
    assert ((ctl / "deploy-key.pub").stat().st_mode & 0o777) == 0o644
    kh = (deploy / "known_hosts").read_text()
    for host in ("github.com", "[ssh.github.com]:443"):
        assert f"{host} ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl" in kh
    rj = json.loads((ctl / "remote.json").read_text())
    head = subprocess.run([real_git, "rev-parse", "HEAD"], cwd=server, capture_output=True, text=True).stdout.strip()
    assert rj["ok"] is True and rj["via"] == "ssh" and rj["head"] == head and rj["branch"] == "stable"
    assert rj["behind"] == 1 and rj["commits"][0]["title"] == "v2: по ключу сервера"
    assert (app / "app.txt").read_text() == "v1\n"  # проверка ничего не ставит
    log = (tmp_path / "git.log").read_text()
    assert "url.ssh://git@ssh.github.com:443/.insteadOf=https://github.com/" in log
    ssh = [x for x in log.splitlines() if x.startswith("SSH ")][-1]
    for opt in ("IdentitiesOnly=yes", "BatchMode=yes", "StrictHostKeyChecking=yes", f"UserKnownHostsFile='{deploy}/known_hosts'",
                f"-i '{deploy}/id_ed25519'"):
        assert opt in ssh

    # 2) кнопка «Обновить программу»: закрытый репозиторий — обновление по ключу сервера
    (ctl / "request").write_text("update\n")
    r = subprocess.run(["bash", str(script), "run"], env=env, capture_output=True, text=True, check=False)
    assert r.returncode == 0, r.stdout + r.stderr
    assert (app / "app.txt").read_text() == "v2\n"
    st = json.loads((ctl / "status.json").read_text())
    assert st["state"] == "done" and st["action"] == "update"
    assert json.loads((ctl / "version.json").read_text())["source"] == "stable"
    rj = json.loads((ctl / "remote.json").read_text())  # после обновления — свежие сведения: новее нет
    assert rj["behind"] == 0 and rj["head"] != head
    assert "PRIVATE" not in (ctl / "update.log").read_text() + (ctl / "check.log").read_text()

    # 3) ключ сервера не подключён к репозиторию — понятная причина, а не тишина
    (bin_dir / "git").write_text(
        f'#!/bin/sh\ncase "$*" in *ls-remote*|*fetch*) echo "Permission denied (publickey)" >&2; exit 128;; esac\n'
        f'exec {real_git} "$@"\n', encoding="utf-8")
    r = subprocess.run(["bash", str(script), "check"], env=env, capture_output=True, text=True, check=False)
    rj = json.loads((ctl / "remote.json").read_text())
    assert rj["ok"] is False and "Deploy keys" in rj["error"]


def test_key_is_private_and_kept_in_backups():
    sh = (ROOT / "deploy" / "web-control.sh").read_text(encoding="utf-8")
    assert '"$DEPLOY_DIR" "$tmp/.deploy"' in sh and 'chmod 600 "$DEPLOY_KEY"' in sh
    assert ".deploy/" in (ROOT / ".gitignore").read_text() and ".deploy/" in (ROOT / ".dockerignore").read_text()
    from council.web.auth import OPEN_PATHS
    assert "/deploy-key.pub" in OPEN_PATHS
    js = (ROOT / "council" / "web" / "static" / "settings.js").read_text(encoding="utf-8")
    assert "deploy_key" in js and "Служба на сервере проверяет обновления" in js
