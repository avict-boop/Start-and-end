/* Тема оформления на этом устройстве: «как в системе», светлая или тёмная.
   Подключён в <head> обычным (не отложенным) скриптом — тема ставится до первой отрисовки, без вспышки.
   Выбор хранится только в этом браузере (localStorage); сервер о нём не знает. */
(function () {
  "use strict";
  var KEY = "theme";
  var COLORS = { light: "#ffffff", dark: "#1b1a22" };  // строка состояния iPhone и рамка окна — цвет шапки
  var root = document.documentElement;
  var mq = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;

  function get() {
    try { var v = localStorage.getItem(KEY); return v === "light" || v === "dark" ? v : "auto"; } catch (e) { return "auto"; }
  }
  function effective(t) { return t === "auto" ? (mq && mq.matches ? "dark" : "light") : t; }

  function apply(t) {
    if (t === "light" || t === "dark") root.setAttribute("data-theme", t); else root.removeAttribute("data-theme");
    // у меток theme-color свои media: при выборе вручную обе получают цвет выбранной темы, иначе — каждая свой
    var metas = document.querySelectorAll('meta[name="theme-color"]');
    for (var i = 0; i < metas.length; i++) {
      var dark = /dark/.test(metas[i].getAttribute("media") || "");
      metas[i].setAttribute("content", t === "auto" ? (dark ? COLORS.dark : COLORS.light) : COLORS[t]);
    }
  }

  function set(t) {
    t = t === "light" || t === "dark" ? t : "auto";
    try { if (t === "auto") localStorage.removeItem(KEY); else localStorage.setItem(KEY, t); } catch (e) { /* приватный режим: до перезагрузки */ }
    apply(t);
    try { window.dispatchEvent(new CustomEvent("themechange", { detail: { theme: t, effective: effective(t) } })); } catch (e) { /* старый браузер */ }
  }

  apply(get());
  // выбор из другой вкладки или окна приложения
  window.addEventListener("storage", function (e) { if (e.key === KEY) { apply(get()); window.dispatchEvent(new CustomEvent("themechange")); } });

  window.Theme = { get: get, set: set, effective: effective,
    NAMES: { auto: "Как в системе", light: "Светлая", dark: "Тёмная" } };
})();

/* Переключатели темы: в шапке (выпадающий список поверх значка) и в «Настройки → Программа» (три кнопки). */
(function () {
  "use strict";
  var T = window.Theme;
  var ICON = { auto: "#i-auto", light: "#i-sun", dark: "#i-moon" };
  function sync() {
    var t = T.get();
    var sel = document.getElementById("themeSel");
    if (sel) sel.value = t;
    var ic = document.getElementById("themeIcon");
    if (ic) ic.setAttribute("href", ICON[t]);
    var nm = document.getElementById("themeName");
    if (nm) nm.textContent = T.NAMES[t].toLowerCase();  // «Тема: светлая»
    var rs = document.querySelectorAll('input[name="themeOpt"]');
    for (var i = 0; i < rs.length; i++) rs[i].checked = rs[i].value === t;
  }
  document.addEventListener("change", function (e) {
    var el = e.target;
    if (el && (el.id === "themeSel" || el.name === "themeOpt")) T.set(el.value);
  });
  window.addEventListener("themechange", sync);
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", sync); else sync();
  T.sync = sync;
})();
