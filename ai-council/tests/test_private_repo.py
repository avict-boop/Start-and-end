"""Закрытый репозиторий: ключ доступа сохраняется на сайте, проверяется на GitHub и используется для обновлений."""
import json
import os
import shutil
import subprocess
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "github_pat_11AAAAAAA0" + "b" * 72
VER = {"commit": "a" * 40, "date": "2026-12-01T10:00:00+00:00", "subject": "Старое", "branch": "work",
       "source": "stable", "remote": "https://github.com/owner/repo.git"}


@pytest.fixture
def web(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    p = tmp_path / "config.yaml"
    shutil.copy(ROOT / "config.yaml", p)
    p.write_text(p.read_text(encoding="utf-8").replace("runs_dir: runs", f"runs_dir: {tmp_path / 'runs'}"),
                 encoding="utf-8")
    (tmp_path / "control").mkdir()
    (tmp_path / "control" / "version.json").write_text(json.dumps(VER), encoding="utf-8")
    from council.web.app import create_app
    with TestClient(create_app(p, mock_delay=0)) as c:
        yield c, tmp_path


REAL_CLIENT = httpx.AsyncClient


def fake_github(monkeypatch, handler):
    real = REAL_CLIENT
    seen = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)
    monkeypatch.setattr("council.web.admin.httpx.AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(wrapped), **kw))
    return seen


def compare_ok(request):
    return httpx.Response(200, json={"ahead_by": 1, "status": "ahead", "commits": [
        {"sha": "b" * 40, "commit": {"message": "Новое", "committer": {"date": "2026-12-02T10:00:00Z"}}}]})


def test_token_is_checked_saved_and_used_for_version_check(web, monkeypatch):
    c, tmp = web
    st = c.get("/api/system").json()["github"]
    assert st == {"set": False, "source": "", "tail": ""}

    def gh(request):
        if request.url.path == "/repos/owner/repo":
            ok = request.headers.get("authorization") == f"Bearer {TOKEN}"
            return httpx.Response(200, json={"private": True}) if ok else httpx.Response(401)
        return compare_ok(request) if request.headers.get("authorization") == f"Bearer {TOKEN}" else httpx.Response(404)
    seen = fake_github(monkeypatch, gh)

    # закрытый репозиторий без ключа: проверяет служба на сервере по своему ключу (заявку оставил запуск сайта)
    r = c.get("/api/system/check?force=1")
    assert r.status_code == 200 and r.json()["checking"] is True and r.json()["behind"] is None
    assert (tmp / "control" / "request").read_text().strip() == "check"
    # служба взяла заявку и ещё проверяет — сайт так и говорит
    (tmp / "control" / "request").unlink()
    r = c.get("/api/system/check?force=1")
    assert r.status_code == 200 and r.json()["checking"] is True
    # не ключ — не сохраняется и на GitHub не уходит
    n = len(seen)
    assert c.post("/api/system/github-token", json={"token": "hello world"}).status_code == 400
    assert len(seen) == n
    # ключ, который GitHub не принял, — не сохраняется
    r = c.post("/api/system/github-token", json={"token": "github_pat_" + "z" * 82})
    assert r.status_code == 400 and "не принял" in r.json()["detail"]
    assert not (tmp / "control" / "github-token").exists()
    # верный ключ: сохранён только для владельца файла, наружу — последние 4 знака
    r = c.post("/api/system/github-token", json={"token": f"  {TOKEN}\n"})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["private"] is True and d["repo"] == "owner/repo" and d["warning"] == ""
    f = tmp / "control" / "github-token"
    assert f.read_text().strip() == TOKEN and (f.stat().st_mode & 0o777) == 0o600
    assert c.get("/api/system").json()["github"] == {"set": True, "source": "site", "tail": TOKEN[-4:]}
    assert TOKEN not in c.get("/api/system").text
    # проверка версий идёт с ключом
    chk = c.get("/api/system/check?force=1").json()
    assert chk["behind"] == 1 and seen[-1].headers["authorization"] == f"Bearer {TOKEN}"
    # удаление
    assert c.delete("/api/system/github-token").json()["github"]["set"] is False
    assert not f.exists()


def test_token_without_access_and_expired_token_explained(web, monkeypatch):
    c, tmp = web
    fake_github(monkeypatch, lambda request: httpx.Response(404))
    r = c.post("/api/system/github-token", json={"token": TOKEN})
    assert r.status_code == 400 and "Contents: Read-only" in r.json()["detail"]
    # ключ сохранили раньше, а потом он истёк
    (tmp / "control" / "github-token").write_text(TOKEN)
    fake_github(monkeypatch, lambda request: httpx.Response(401))
    r = c.get("/api/system/check?force=1")
    assert r.status_code == 502 and "истёк" in r.json()["detail"]
    fake_github(monkeypatch, lambda request: httpx.Response(404))
    r = c.get("/api/system/check?force=1")
    assert r.status_code == 502 and "не открывает репозиторий owner/repo" in r.json()["detail"]


def test_classic_token_with_write_rights_gets_warning(web, monkeypatch):
    c, _ = web
    classic = "ghp_" + "c" * 36
    fake_github(monkeypatch, lambda request: httpx.Response(200, json={"private": True},
                                                            headers={"X-OAuth-Scopes": "repo, read:org"}))
    d = c.post("/api/system/github-token", json={"token": classic}).json()
    assert d["ok"] and "Read-only" in d["warning"]


def test_token_from_env_is_used(web, monkeypatch):
    c, _ = web
    monkeypatch.setenv("GITHUB_TOKEN", TOKEN)
    assert c.get("/api/system").json()["github"] == {"set": True, "source": "env", "tail": TOKEN[-4:]}
    seen = fake_github(monkeypatch, compare_ok)
    assert c.get("/api/system/check?force=1").json()["behind"] == 1
    assert seen[-1].headers["authorization"] == f"Bearer {TOKEN}"


def test_github_tokens_are_masked_in_logs():
    from council.diagnostics import redact
    text = f"fetch with {TOKEN} and ghp_{'d' * 36}; AUTHORIZATION: basic eC1hY2Nlc3MtdG9rZW46Z2hwX2FhYWE="
    out = redact(text)
    assert TOKEN not in out and "d" * 36 not in out and "eC1hY2Nlc3M" not in out
    assert "github_pat_…скрыто…" in out


def _git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                        "GIT_COMMITTER_EMAIL": "t@t"})


@pytest.mark.skipif(shutil.which("git") is None, reason="нужен git")
def test_server_update_sends_token_only_in_header(tmp_path):
    """Служба на сервере скачивает обновление с ключом: в заголовке через окружение git, не в адресе и не в .git/config."""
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
    app = server / "ai-council"
    (origin / "ai-council" / "app.txt").write_text("v2\n", encoding="utf-8")
    _git(origin, "commit", "-q", "-am", "v2")
    _git(origin, "branch", "-f", "stable")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "docker").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    real_git = shutil.which("git")
    # git записывает, с каким окружением и аргументами его вызвали, и делает своё
    (bin_dir / "git").write_text(
        f'#!/bin/sh\necho "ARGS $*" >> {tmp_path}/git.log\n'
        f'env | grep "^GIT_CONFIG" >> {tmp_path}/git.log\nexec {real_git} "$@"\n', encoding="utf-8")
    for f in bin_dir.iterdir():
        f.chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"}
    (app / "control").mkdir()
    (app / "control" / "github-token").write_text(TOKEN + "\n")
    (app / "control" / "request").write_text("update\n", encoding="utf-8")
    r = subprocess.run(["bash", str(app / "deploy" / "web-control.sh"), "run"], env=env, capture_output=True,
                       text=True, check=False)
    assert r.returncode == 0, r.stdout + r.stderr
    assert (app / "app.txt").read_text() == "v2\n"
    log = (tmp_path / "git.log").read_text()
    import base64
    header = "AUTHORIZATION: basic " + base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()
    assert "GIT_CONFIG_KEY_0=http.https://github.com/.extraheader" in log and header in log
    assert TOKEN not in log.replace(header, "")                 # сам ключ в аргументах git не появляется
    assert TOKEN not in (server / ".git" / "config").read_text()
    assert TOKEN not in (app / "control" / "update.log").read_text()
    ver = json.loads((app / "control" / "version.json").read_text())
    assert ver["source"] == "stable" and TOKEN not in json.dumps(ver)


@pytest.mark.skipif(shutil.which("git") is None, reason="нужен git")
def test_server_does_not_switch_to_unchecked_branch_when_github_unreachable(tmp_path):
    """Нет связи с GitHub (или закрыт без ключа) — не подставлять вместо stable непроверенную рабочую ветку."""
    repo = tmp_path / "server"
    (repo / "ai-council" / "deploy").mkdir(parents=True)
    shutil.copy(ROOT / "deploy" / "web-control.sh", repo / "ai-council" / "deploy" / "web-control.sh")
    _git(repo, "init", "-q", "-b", "work")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "v1")
    _git(repo, "remote", "add", "origin", str(tmp_path / "nowhere"))
    script = f'source <(sed -n "/^github_token()/,/^}}/p;/^git_token()/,/^}}/p;/^git_ssh()/,/^}}/p;/^git_remote()/,/^}}/p;' \
             f'/^update_source()/,/^}}/p;/^env_get()/p" ' \
             f'{repo}/ai-council/deploy/web-control.sh); APP_DIR={repo}/ai-council; REPO_DIR={repo}; ' \
             f'GH_TOKEN_FILE=/nonexistent; update_source'
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)
    assert r.stdout.strip() == "stable", r.stdout + r.stderr


def test_settings_page_has_token_block():
    js = (ROOT / "council" / "web" / "static" / "settings.js").read_text(encoding="utf-8")
    assert "Доступ к закрытому репозиторию" in js and 'id="ghToken"' in js and 'type="password"' in js
    assert "/api/system/github-token" in js
    inst = (ROOT / "install.sh").read_text(encoding="utf-8")
    assert "GITHUB_TOKEN" in inst and 'reconfigure) bash "$APP_DIR/install.sh"' in inst
