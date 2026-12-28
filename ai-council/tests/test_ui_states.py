"""Экран заседания: «нет заседания», «нет связи» и «прервано» — разные состояния; подписи страницы без лишних знаков."""
from __future__ import annotations

import json
import pathlib
import re
import shutil
import subprocess

import pytest

STATIC = pathlib.Path(__file__).parent.parent / "council" / "web" / "static"
APP = (STATIC / "app.js").read_text(encoding="utf-8")
PAGE = (STATIC / "index.html").read_text(encoding="utf-8")
CSS = (STATIC / "style.css").read_text(encoding="utf-8")


def test_ids_are_unique_across_page_and_settings():
    """Настройки рисуются в ту же страницу: одинаковый id — и getElementById берёт не тот элемент (так было с sBudget)."""
    ids = re.findall(r'\bid="([A-Za-z][\w-]*)"', PAGE)
    assert len(ids) == len(set(ids)), sorted({i for i in ids if ids.count(i) > 1})
    drawn = set(re.findall(r'\bid="([A-Za-z][\w-]*)"', (STATIC / "settings.js").read_text(encoding="utf-8")))
    assert not drawn & set(ids)


@pytest.mark.skipif(not shutil.which("node"), reason="нет node")
@pytest.mark.parametrize("code,missing,offline,again", [(404, True, False, False), (502, False, True, True), (0, False, True, True), (200, False, False, True)])
def test_refused_stream_is_not_an_interrupted_session(code, missing, offline, again):
    """Отказ потока не значит, что заседание прервано: 404 — его нет, остальное — подключаемся снова."""
    fn = APP[APP.index("async function streamRefused("):]
    fn = fn[:fn.index("\n}\n") + 3]
    js = f"""
      let stream = null, tries = 0, location = {{ reload() {{}} }};
      const s = {{ lastId: "0:7" }}, current = s, closeStream = () => {{}}, scheduleRender = () => {{}};
      const connect = (x, id, after) => {{ if (after === "0:7") tries++; }}, setTimeout = (f) => f();
      const fetch = async () => {{ if (!{code}) throw new Error("сети нет"); return {{ status: {code} }}; }};
      {fn}
      streamRefused(s, "x").then(() => console.log(JSON.stringify([!!s.missing, !!s.offline, tries, s.error || ""])));
    """
    out = json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True).stdout)
    assert out == [missing, offline, int(again), ""]


def test_states_have_their_own_blocks():
    assert 'id="sMissing"' in PAGE and 'id="sOffline"' in PAGE and 'id="missArchive"' in PAGE
    assert ".session.missing > :not(#sMissing)" in CSS
    assert "$(\"sOffline\").hidden = !s.offline || finished;" in APP


def test_page_text_has_no_dot_separators():
    """Перечисления на экране — запятыми и отступами, а не «А · Б · В»."""
    for f in ("app.js", "settings.js", "selection.js", "pwa.js", "index.html"):
        for n, line in enumerate((STATIC / f).read_text(encoding="utf-8").splitlines(), 1):
            if " · " in line and "replace(/ · /g" not in line:
                assert line.lstrip().startswith(("//", "/*", "*")), f"{f}:{n}: {line.strip()[:120]}"
