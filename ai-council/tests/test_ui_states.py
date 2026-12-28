"""Экран заседания: «нет заседания», «нет связи» и «прервано» — разные состояния; подписи страницы без лишних знаков."""
from __future__ import annotations

import json
import pathlib
import re
import shutil
import subprocess

import pytest

from council.web.auth import login_page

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


# ---------------------------------------------------------------- палитра: спокойная основа, один акцент

def _tokens(block: str) -> dict[str, str]:
    return dict(re.findall(r"--([\w-]+): (#[0-9a-f]{6});", block))


def _palettes() -> dict[str, dict[str, str]]:
    light = _tokens(re.search(r"\n:root \{(.*?)\n\}", CSS, re.S)[1])
    chosen = _tokens(re.search(r'\n:root\[data-theme="dark"\] \{(.*?)\n\}', CSS, re.S)[1])
    system = _tokens(re.search(r':root:not\(\[data-theme="light"\]\) \{(.*?)\n  \}', CSS, re.S)[1])
    assert chosen == system, "тёмная тема «как в системе» и выбранная вручную разошлись"
    return {"light": light, "dark": {**light, **chosen}}


def _contrast(a: str, b: str) -> float:
    def lum(h: str) -> float:
        c = [int(h[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        c = [x / 12.92 if x <= .04045 else ((x + .055) / 1.055) ** 2.4 for x in c]
        return .2126 * c[0] + .7152 * c[1] + .0722 * c[2]
    hi, lo = sorted((lum(a), lum(b)), reverse=True)
    return (hi + .05) / (lo + .05)


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_palette_is_calm_and_readable(theme):
    """Большие поверхности — без цвета (на зелёных «рябило в глазах»), а текст и рамки полей читаются."""
    t = _palettes()[theme]
    for name in ("bg", "surface", "surface-2", "surface-3", "line", "bar", "bar-2", "btn", "text", "muted"):
        rgb = [int(t[name][i:i + 2], 16) for i in (1, 3, 5)]
        assert max(rgb) - min(rgb) <= 8, f"{theme}: --{name} {t[name]} окрашен"
    pairs = [("text", b) for b in ("bg", "surface", "surface-3", "btn", "btn-hover", "bar-2", "plate", "table", "accent-soft")]
    pairs += [("muted", b) for b in ("bg", "surface", "surface-2", "bar-2", "plate", "table")]
    pairs += [("accent", b) for b in ("bg", "surface", "accent-soft")] + [("on-primary", "primary"), ("on-primary", "primary-hover")]
    pairs += [(s, b) for s in ("ok", "warn", "bad") for b in ("bg", "surface", "bar-2", f"{s}-soft")]
    low = [f"{a}/{b} {_contrast(t[a], t[b]):.2f}" for a, b in pairs if _contrast(t[a], t[b]) < 4.5]
    low += [f"{a}/{b} {_contrast(t[a], t[b]):.2f}" for a in ("line-strong", *(f"m-{i}" for i in range(9))) for b in ("surface",)
            if _contrast(t[a], t[b]) < 3]
    assert not low, f"{theme}: слабый контраст {low}"


def test_status_bar_matches_page_background():
    """Шапка на телефоне — того же цвета, что страница: строка состояния iPhone не должна выделяться полосой."""
    p = _palettes()
    light, dark = p["light"]["bg"], p["dark"]["bg"]
    assert f'content="{light}" media="(prefers-color-scheme: light)"' in PAGE and f'content="{dark}" media="(prefers-color-scheme: dark)"' in PAGE
    assert 'status-bar-style" content="default"' in PAGE, "на светлой шапке белые часы iPhone не видны"
    assert f'light: "{light}", dark: "{dark}"' in (STATIC / "theme.js").read_text(encoding="utf-8")
    login = login_page()
    assert f"--bg:{light};" in login and f"--bg:{dark};" in login
