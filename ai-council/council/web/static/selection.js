"use strict";
/* Режим «Отбор» на сайте: правка списков на остановках «проверьте», таблица с ползунками весов (ранг пересчитывает
   сервер, без моделей), копия источника, выгрузка в Excel. Общие помощники ($, esc, api, toast, md, plural) —
   из app.js (он подключается после этого файла; функции вызываются позже). */

const SEL_STATUS = { document: ["ok", "Д", "документ"], official: ["plain", "С", "сайт компании"], secondary: ["warn", "В", "вторичный источник"],
  unverified: ["bad", "?", "цитата не найдена"], none: ["plain", "—", "не найдено"], disputed: ["warn", "спор", "источники расходятся"] };
const SEL_STAGE = {
  framing: ["Рамка отбора", "председатель задаёт, кто кандидат, какие признаки сравнивать, их веса и где искать"],
  discover: ["Ищем кандидатов", "поиск по нескольким направлениям; дубли склеиваются, полнота списка оценивается"],
  screen: ["Отсев", "короткая проверка признаков отсева у всех кандидатов"],
  fill: ["Заполняем таблицу", "программа скачивает страницы, две модели заполняют ячейки, программа ищет каждую цитату"],
  dispute: ["Разбор спорного", "совет решает только ячейки, где источники расходятся"],
  verdict: ["Ранг и вывод", "ранг по весам считает программа, председатель пишет короткий вывод"],
};
// «Отбор» по досье: на каждую компанию — короткое досье одним поиском; лучших выбирают «Дебаты»
const SEL_STAGE_DOSSIER = {
  framing: SEL_STAGE.framing,
  discover: SEL_STAGE.discover,
  dossier: ["Досье", "поиск в интернете по каждой компании: сайт, что делает, подходит ли под условия и почему"],
  verdict: ["Вывод", "председатель коротко описывает список; лучших выбирает совет по кнопке «Обсудить финалистов»"],
};
const SEL_GROUP = { fit: ["Подходят", "ok"], maybe: ["Под вопросом", "warn"], unfit: ["Не подходят", "bad"] };
const SEL_FIT = { yes: "подходит", partly: "частично", no: "не подходит", unknown: "не выяснено" };
// ссылки приходят от моделей и поиска: в href — только http(s), иначе «javascript:…» выполнился бы по нажатию
const selUrl = (u) => (/^https?:\/\//i.test(String(u || "")) ? String(u) : "");
// короткий заголовок колонки: до скобки или запятой, не длиннее 34 знаков (полное название — при наведении)
const selShort = (n) => { const s = String(n || "").split(/\s*[(（]|\s+—\s+|,\s/)[0].trim() || String(n || ""); return s.length > 34 ? s.slice(0, 33) + "…" : s; };
const SEL_KIND = { number: "число", bool: "да/нет", list: "список", date: "дата", text: "текст" };
const SEL_GATE_TITLE = { frame: "Проверьте признаки и веса", candidates: "Проверьте найденных кандидатов",
  shortlist: "Утвердите короткий список" };

function selEvent(s, ev) {
  // события «Отбора» в журнал хода; true — событие обработано
  const n = (x, a, b, c) => `${x} ${plural(x, a, b, c)}`;
  switch (ev.type) {
    case "selection_frame":
      s.selFrame = ev.frame;
      s.selMethod = ev.method || "table";
      s.selAttrs = (ev.frame.attributes || []);
      logAdd(s, `Рамка: ${n((ev.frame.attributes || []).length, "признак", "признака", "признаков")}; `
        + (ev.start === "check" ? "проверяем ваш список" : ev.start === "extend" ? "ваш список плюс поиск недостающих" : "ищем кандидатов с нуля")
        + (ev.seeds ? ` (в задании ${n(ev.seeds, "объект", "объекта", "объектов")})` : ""), "k-ok");
      return true;
    case "labels":
      s.labels = { ...(s.labels || {}), ...(ev.labels || {}) };
      return true;
    case "progress":
      if (!s.prog || s.prog.stage !== ev.stage || (ev.round && s.prog.round !== ev.round)) s.progStart = s.at;
      s.prog = ev;
      return true;
    case "candidates_found":
      logAdd(s, `${ev.by ? `${memberName(s, ev.by)}, ` : ""}«${shortTitle(ev.angle, 60)}»: ${n(ev.count, "кандидат", "кандидата", "кандидатов")}`);
      return true;
    case "lists_read":
      logAdd(s, ev.opened ? `Готовые списки компаний: найдено ${ev.lists}, открылось ${ev.opened}, кандидатов из них ${ev.found}`
        : `Готовые списки компаний: найдено ${ev.lists}, ни один не открылся — ищем обычным поиском`, ev.opened ? "k-ok" : "k-warn");
      return true;
    case "candidates": {
      const c = ev.completeness || {};
      const pl = ev.plan || {};
      logAdd(s, `Найдено ${n(ev.count, "кандидат", "кандидата", "кандидатов")}${ev.merged ? `, склеено дублей: ${ev.merged}` : ""}`
        + (c.share != null ? `, полнота списка ≈ ${Math.round(c.share * 100)}% (оценка ~${c.estimate})` : "")
        + (pl.total ? `, направлений поиска выполнено ${pl.done} из ${pl.total}${pl.required ? ` (обязательных ${pl.required_done} из ${pl.required})` : ""}` : ""),
        pl.required && pl.required_done < pl.required ? "k-warn" : "k-ok");
      return true;
    }
    case "coverage": {
      const low = (ev.items || []).filter((x) => x.in < 3), add = (ev.items || []).reduce((t, x) => t + (x.added || 0), 0);
      logAdd(s, `Охват обязательных поисков: ${(ev.items || []).length - low.length} из ${(ev.items || []).length} с 3+ кандидатами в коротком списке`
        + (add ? `, добавлено ${add} для недостающих` : "") + (low.length ? `; мало найдено: ${low.map((x) => x.angle.slice(0, 40)).join("; ")}` : ""), low.length ? "k-warn" : "k-ok");
      return true;
    }
    case "candidates_cut":  // предел можно снять: «Без предела кандидатов» там же
      logAdd(s, `Найдено больше предела: показаны ${ev.shown}, ещё ${ev.cut} не вошли (предел ${ev.limit} — «Настройки → Проверка и голосование → Отбор»: «Кандидатов всего, до» или переключатель «Без предела кандидатов»). Каждому обязательному поиску задания — хотя бы одно место, остальные — по силе подтверждения`
        + ((ev.uncovered || []).length ? `; без места остались обязательные поиски: ${ev.uncovered.map((x) => shortTitle(x, 50)).join("; ")}` : ""), "k-warn");
      return true;
    case "screen_undone":
      logAdd(s, `Отсев: ${ev.count} из ${ev.total} исключений отменено — цитата «не подходит» не найдена на странице или вторая модель не согласилась, что она исключает; кандидаты остаются сомнительными`, "k-warn");
      return true;
    case "screened":
      logAdd(s, `Отсев: подходят ${ev.pass}, не подходят ${ev.fail}, не выяснено ${ev.unclear} из ${ev.total}`, "k-ok");
      return true;
    case "shortlist":
      s.selObjs = ev.objects || s.selObjs || [];
      s.selCells = s.selCells || {};
      logAdd(s, `Подробно проверяем ${n(ev.count, "объект", "объекта", "объектов")}${ev.excluded ? `, исключено при отсеве: ${ev.excluded}` : ""}`, "k-ok");
      return true;
    case "object_filling":
      (s.selBusy = s.selBusy || {})[ev.object] = true;
      if (s.selObjs && !s.selObjs.some((o) => o.id === ev.object)) s.selObjs.push({ id: ev.object, name: ev.name });
      return true;
    case "object_ruled":
      s.selCells = s.selCells || {};
      s.selCells[ev.object] = { ...(s.selCells[ev.object] || {}), ...(ev.cells || {}) };
      return true;
    case "object_filled":
      (s.selCells = s.selCells || {})[ev.object] = ev.cells || {};
      if (s.selBusy) delete s.selBusy[ev.object];
      logAdd(s, `${ev.name}: открыто страниц ${ev.pages} из ${ev.urls}; подтверждено ${(ev.n_document || 0) + (ev.n_official || 0) + (ev.n_secondary || 0)}`
        + `${ev.n_disputed ? `, спорных ${ev.n_disputed}` : ""}${ev.n_unverified ? `, без найденной цитаты ${ev.n_unverified}` : ""}`, ev.n_disputed ? "k-warn" : "");
      return true;
    case "disputes_done":
      logAdd(s, `Спорные ячейки решены: ${ev.cells}`, "k-ok");
      return true;
    case "dossiers": {
      const g = ev.groups || {}, st = ev.stats || {};
      s.selMethod = "dossier";
      s.selDossiers = ev;
      logAdd(s, `Досье собраны: подходят ${g.fit || 0}, под вопросом ${g.maybe || 0}, не подходят ${g.unfit || 0}`
        + (st.memory ? `, по памяти модели ${st.memory}` : "") + (st.dead ? `, у ${st.dead} ссылки не открылись` : ""), "k-ok");
      return true;
    }
    case "ranked":
      if (s.selMethod === "dossier") return true;  // у досье ранга нет
      s.selRank = ev;
      logAdd(s, `Ранг посчитан: первым — ${(ev.names || {})[(ev.ranking[0] || {}).object] || "—"}`, "k-ok");
      return true;
    case "review":
      logAdd(s, `Остановка: ${SEL_GATE_TITLE[ev.gate] || "проверьте список"} — заседание ждёт вас`, "k-warn");
      return true;
    case "review_applied":
      logAdd(s, `Ваше решение по остановке «${SEL_GATE_TITLE[ev.gate] || ev.gate}» применено`, "k-ok");
      return true;
    default:
      return false;
  }
}

/* ---------------------------------------------------------------- ход этапа: сколько готово, сколько найдено, сколько осталось */

// имя участника на экране: модель поиска «Отбора» — «поиск · Sonar Pro», а не служебное «факт-чек»
function memberName(s, name) { return (s && s.labels && s.labels[name]) || name; }

function selProgress(s, now) {
  const p = s.prog;
  if (!p || p.stage !== s.stage || !p.total) return null;
  const n = (x, a, b, c) => `${x} ${plural(x, a, b, c)}`;
  const el = s.progStart ? (now - s.progStart) / 1000 : 0;
  const left = p.total - p.done;
  // осталось — по средней скорости этого этапа (запросы идут параллельно, поэтому делим на уже готовые)
  const eta = p.done >= 2 && left > 0 && el > 5 ? (el / p.done) * left : null;
  const parts = [];
  if (p.stage === "discover") {
    parts.push(`поисков ${p.done} из ${p.total}${p.round > 1 ? ` (ещё круг)` : ""}`);
    parts.push(`найдено ${n(p.found || 0, "кандидат", "кандидата", "кандидатов")} без дублей${p.new != null ? ` (+${p.new} новых)` : ""}`);
  } else if (p.stage === "screen") {
    parts.push(`проверено ${p.checked} из ${n(p.objects, "кандидата", "кандидатов", "кандидатов")}`);
  } else {
    parts.push(`${p.unit === "объектов" ? "заполнено" : "готово"} ${p.done} из ${n(p.total, "объекта", "объектов", "объектов")}`);
  }
  if (eta != null) parts.push(`осталось ≈ ${eta < 90 ? `${Math.max(10, Math.round(eta / 10) * 10)} с` : `${Math.round(eta / 60)} мин`}`);
  return { text: parts.join(", "), share: p.done / p.total };
}

// подпись в строке модели на этапе поиска: сколько направлений она прошла и сколько нашла
function selMemberProgress(s, name) {
  const p = s.prog;
  if (!p || p.stage !== "discover" || p.stage !== s.stage || !p.by || !p.by[name]) return "";
  const b = p.by[name];
  return `${b.done}/${b.total} направл., нашла ${b.found}${b.failed ? `, сбоев ${b.failed}` : ""}`;
}

/* ---------------------------------------------------------------- живая таблица (пока идёт заполнение) */

function renderSelLive(s) {
  const box = $("selLiveSec");
  if (!box) return;
  const on = s.mode === "selection" && !s.done && (s.selObjs || []).length && (s.selAttrs || []).length;
  box.hidden = !on;
  if (!on) return;
  const attrs = s.selAttrs;
  const cells = s.selCells || {};
  const busy = s.selBusy || {};
  const done = s.selObjs.filter((o) => cells[o.id]).length;
  const rank = {};
  ((s.selRank || {}).ranking || []).forEach((r) => { rank[r.object] = r.rank; });
  const td = (oid, a) => {
    const row = cells[oid];
    if (!row) return `<td class="muted">${busy[oid] ? "…" : ""}</td>`;
    const c = row[a.id] || {};
    const [k, mark, word] = SEL_STATUS[c.status || "none"] || SEL_STATUS.none;
    if (c.status === "disputed") return `<td><span class="badge warn" title="источники расходятся — решит совет">спор</span></td>`;  // живая таблица
    if (!c.value) return `<td class="muted">—</td>`;
    const v = `${c.value}${c.unit && !c.value.includes(c.unit) ? ` ${c.unit}` : ""}`;
    return `<td title="${esc(word)}${c.quote ? ` — «${esc(c.quote)}»` : ""}">${esc(v.length > 34 ? v.slice(0, 32) + "…" : v)} <span class="badge ${k}">${mark}</span>${c.ruled ? ' <span class="muted small">решено</span>' : ""}</td>`;
  };
  // сверху — что заполняется сейчас, затем заполненные; очередь — одной строкой (150 пустых строк заслоняли бы работу)
  const byRank = (x, y) => (rank[x.id] || 999) - (rank[y.id] || 999);
  const rows = [...s.selObjs.filter((o) => busy[o.id]), ...s.selObjs.filter((o) => !busy[o.id] && cells[o.id]).sort(byRank)];
  const queued = s.selObjs.filter((o) => !busy[o.id] && !cells[o.id]);
  box.innerHTML = `<h2>Таблица заполняется</h2>
    <p class="muted small">Готово ${done} из ${s.selObjs.length}${Object.keys(busy).length ? `, сейчас ${Object.keys(busy).length}` : ""}. Д — документ, С — сайт компании, В — вторичный, ? — цитата не найдена,
      «спор» — источники расходятся, решит совет; «решено» — совет уже выбрал. Наведите на ячейку — цитата.</p>
    <div class="table-wrap"><table class="sel-table sel-wide sel-live"><thead><tr><th>Объект</th>${attrs.map((a) => `<th title="${esc(a.name)}">${esc(selShort(a.name))}</th>`).join("")}</tr></thead><tbody>
    ${rows.map((o) => `<tr class="${busy[o.id] ? "sel-busy" : ""}">
      <td><b>${esc(o.name)}</b>${busy[o.id] ? '<span class="sel-state">заполняется…</span>' : ""}</td>
      ${attrs.map((a) => td(o.id, a)).join("")}</tr>`).join("")}
    ${queued.length ? `<tr class="sel-queue"><td colspan="${attrs.length + 1}"><details><summary>В очереди ещё ${queued.length}</summary>
      <p class="muted small">${queued.map((o) => esc(o.name)).join(", ")}</p></details></td></tr>` : ""}</tbody></table></div>`;
}

/* ---------------------------------------------------------------- остановки «проверьте список» */

function renderReview(s) {
  const box = $("pReview");
  const p = s.paused;
  const rv = p && p.reason === "review" ? p.review : null;
  box.hidden = !rv;
  $("pResumeRow").hidden = !!rv;
  if (!rv) { box.innerHTML = ""; box.dataset.key = ""; return; }
  const key = `${s.id}|${rv.gate}`;
  if (box.dataset.key === key) return;  // уже нарисовано — не сбивать правки человека
  box.dataset.key = key;
  const pl = rv.payload || {};
  let body = "";
  if (rv.gate === "frame") {
    const fr = pl.frame || {};
    const attrs = fr.attributes || [];
    const li = (xs) => xs.map((x) => `<li>${esc(x)}</li>`).join("");
    body = `${selFrameSummary(fr, li)}
      <details class="sel-help"${innerWidth > 640 ? " open" : ""}><summary>Что значат вес, отсев и тип</summary>
        <dl>
          <dt>Вес 0–10</dt><dd>Насколько признак влияет на место в ранге. Справа от веса — его доля в итоговом балле: признак с весом 6
            влияет вдвое сильнее, чем с весом 3. <b>0</b> — значение соберём и покажем в таблице, но на ранг оно не влияет.
            Веса можно спокойно менять и после заседания ползунками — бесплатно, без моделей.</dd>
          <dt>Отсев</dt><dd>Быстрая дешёвая проверка <b>всех</b> найденных кандидатов по этому признаку ещё до подробной проверки;
            кто не проходит условие — выбывает (его можно вернуть на следующей остановке). Ставьте только на обязательные условия
            («производит сам, а не перепродаёт», «есть лицензия»). Каждый признак отсева удорожает этап отсева.</dd>
          <dt>Тип</dt><dd>Как сравниваем: <b>число</b> — по величине (больше или меньше — лучше); <b>да/нет</b>; <b>дата</b> — позже или раньше;
            <b>список</b> — сколько нужных пунктов есть (формы, сертификаты); <b>текст</b> — только для чтения, на ранг не влияет.</dd>
          <dt>Балл</dt><dd>Для каждого признака объект получает от 0 до 1 (лучший из найденных — 1), это умножается на надёжность
            источника (документ 1, сайт компании 0,8, вторичный 0,6, без цитаты 0,4) и на вес; сумма — балл из 100.</dd>
        </dl></details>
      <p class="muted small">Снимите галочку — признак уберётся совсем.</p>
      <div class="table-wrap"><table class="sel-review"><thead><tr><th class="c-chk" title="Оставить признак">✓</th><th>Признак и как он влияет</th><th class="c-kind">Тип</th><th class="c-w">Вес</th><th class="c-scr" title="Короткая проверка всех кандидатов: не прошёл — выбывает">Отсев</th></tr></thead><tbody>
      ${attrs.map((a) => `<tr data-attr="${esc(a.id)}" data-kind="${esc(a.kind)}"><td class="c-chk"><input type="checkbox" data-keep="${esc(a.id)}" checked aria-label="Оставить «${esc(a.name)}»"></td>
        <td><div><b>${esc(a.name)}</b></div>
          <div class="sel-effect small">${selEffect(a)}</div>
          <div class="muted small"><span class="kind-inline">${esc(SEL_KIND[a.kind] || a.kind)}${a.unit || a.evidence ? ", " : ""}</span>${a.unit ? `в единицах: ${esc(a.unit)}` : ""}${a.evidence ? `<span class="hide-sm">${a.unit ? ", " : ""}доказательство: ${esc(a.evidence)}</span>` : ""}</div>
          ${a.knockout ? `<div class="small sel-ko">Отсев выбивает, если: ${esc(a.knockout)}</div>` : a.screen ? '<div class="small muted">в отсеве без правила исключения — только предпочтение: подтверждённый поднимает кандидата, никого не выбрасывает</div>' : ""}</td>
        <td class="c-kind muted small">${esc(SEL_KIND[a.kind] || a.kind)}</td>
        <td class="c-w">${a.kind === "text" ? '<span class="muted small" title="Текст не сравнивается — на ранг не влияет">—</span>'
          : `<input type="number" min="0" max="10" step="1" value="${Number(a.weight)}" data-w="${esc(a.id)}" class="sel-w" aria-label="Вес «${esc(a.name)}»">`}
          <div class="sel-share muted small" data-share="${esc(a.id)}"></div></td>
        <td class="c-scr"><input type="checkbox" data-screen="${esc(a.id)}" ${a.screen ? "checked" : ""} aria-label="Отсев по «${esc(a.name)}»"></td></tr>`).join("")}</tbody></table></div>
      <label class="field"><span>Добавить признаки (через запятую)</span><input id="rvAddAttr" type="text" placeholder="например: MOQ, срок изготовления"></label>`;
  } else {
    const items = pl.items || [];
    const short = new Set(pl.shortlist || items.map((x) => x.id));
    const comp = pl.completeness || {};
    const sc = { pass: ["ok", "подходит"], fail: ["bad", "не подходит"], unclear: ["plain", "не выяснено"] };
    body = (rv.gate === "candidates" && comp.share != null ? `<p class="small">Полнота списка ≈ <b>${Math.round(comp.share * 100)}%</b> (найдено ${comp.found}, оценка всего ~${comp.estimate}): `
      + (comp.share >= 0.75 ? "разные направления поиска часто находят одних и тех же — список близок к полному." : "многих нашло только одно направление — вероятно, есть ещё; добавьте известных вам.") + "</p>" : "")
      + (rv.gate === "candidates" && pl.dossier ? `<p class="small">Дальше — короткое досье на каждого отмеченного: поиск в интернете по каждой компании,
        ≈ $${Number(pl.dossier.per || 0).toFixed(3)} за компанию — на всех ${items.length} ≈ <b>$${(items.length * (pl.dossier.per || 0)).toFixed(2)}</b>.
        Лучших потом выберет совет («Обсудить финалистов советом»).</p>` : "")
      + selPassedNote(rv, items, short)
      + (rv.gate === "candidates" ? selPlan(pl.plan) : "") + selCoverage(pl.coverage) + selGroups(pl.groups, items)
      + `<p class="muted small">${rv.gate === "candidates" ? "Снимите галочку у лишних; склеенные дубли отмечены «склеено»." : "Галочка — проверять подробно. Исключённые при отсеве можно вернуть."}
        ${rv.gate === "shortlist" ? `<button type="button" class="link small" id="rvSug">как предложено (${short.size})</button>, ` : ""}${rv.gate === "shortlist" && selPassed(items).length ? `<button type="button" class="link small" id="rvPass">все подходящие (${new Set([...short, ...selPassed(items)]).size})</button>, ` : ""}<button type="button" class="link small" id="rvAll">отметить всех (${items.length})</button>, <button type="button" class="link small" id="rvNone">снять все</button></p>
      <div class="sel-review-list">${items.map((x) => {
        const scr = x.screen ? sc[x.screen.result] : null;
        return `<label class="sel-item"><input type="checkbox" data-id="${esc(x.id)}" ${rv.gate === "candidates" || short.has(x.id) ? "checked" : ""}>
          <span><b>${esc(x.name)}</b>${(x.names || []).length > 1 ? ` <span class="muted small">${esc(x.names.slice(1, 4).join(", "))}</span>` : ""}
          ${x.merged ? '<span class="badge plain">склеено</span>' : ""}${x.seed ? '<span class="badge plain">ваш список</span>' : ""}
          ${scr ? `<span class="badge ${scr[0]}">${scr[1]}</span>` : ""}${x.status === "likely" ? '<span class="badge plain">вероятно подходит</span>' : ""}${x.expert && x.expert.verdict === "yes" ? `<span class="badge ok">эксперты: да ${(x.expert.yes || []).length} из ${(x.expert.yes || []).length + (x.expert.no || []).length + (x.expert.unknown || []).length}</span>` : x.expert && x.expert.verdict === "no" ? '<span class="badge plain">эксперты: нет</span>' : ""}
          <small class="muted">${[x.website ? esc(x.website) : "", x.location ? esc(x.location) : "",
            (x.models || []).length ? `нашли ${x.models.length} ${plural(x.models.length, "источник", "источника", "источников")}: ${esc(x.models.map((m) => memberName(s, m)).join(", "))}`
              : (x.angles || []).length ? `найден ${x.angles.length} ${plural(x.angles.length, "раз", "раза", "раз")}` : ""].filter(Boolean).join(", ")}</small>
          ${x.screen && x.screen.reason ? `<small class="muted">${esc(x.screen.reason)}</small>` : x.quote ? `<small class="muted">«${esc(x.quote.slice(0, 160))}»</small>` : ""}${x.expert && x.expert.knows ? `<small class="muted">эксперты: ${esc(x.expert.knows)}</small>` : ""}</span></label>`;
      }).join("")}</div>
      <p class="small" id="rvCount" aria-live="polite"></p>
      <label class="field"><span>Добавить своих (по одному в строке)</span><textarea id="rvAdd" rows="3"></textarea></label>`;
  }
  box.innerHTML = `<h3>${esc(SEL_GATE_TITLE[rv.gate] || "Проверьте")}</h3>${body}
    <div class="paused-row"><button type="button" class="primary" id="rvGo">${rv.gate === "frame" ? "Продолжить" : "Продолжить с выбранными"}</button></div>`;
  // короткий список: сколько выбрано и во что это обойдётся — 150 объектов на подробную проверку легко выбрать «все»
  const cnt = () => {
    const el = $("rvCount");
    if (!el) return;
    const n = box.querySelectorAll("input[data-id]:checked").length;
    const sug = ((rv.payload || {}).shortlist || []).length;
    el.innerHTML = `Выбрано <b>${n}</b>${rv.gate === "shortlist" ? `, подробная проверка ≈ $${(n * 0.08).toFixed(1)}–${(n * 0.25).toFixed(1)}, ≈ ${Math.max(1, Math.round(n * 0.6))} мин`
      + (sug && n > sug ? `, <span class="warn-text">больше предложенного (${sug})</span>` : "") : ""}`;
  };
  const all = (on) => { box.querySelectorAll("input[data-id]").forEach((i) => { i.checked = on; }); cnt(); };
  if ($("rvAll")) $("rvAll").addEventListener("click", () => {
    // на коротком списке «все» — это все найденные на подробную проверку: дорого, поэтому спрашиваем
    const sug = ((rv.payload || {}).shortlist || []).length;
    const n = box.querySelectorAll("input[data-id]").length;
    if (rv.gate === "shortlist" && n > sug && !confirm(`Отправить на подробную проверку всех ${n}, а не ${sug} предложенных?\n`
      + `Это ≈ $${(n * 0.08).toFixed(0)}–${(n * 0.25).toFixed(0)} и ≈ ${Math.round(n * 0.6)} мин.`)) return;
    all(true);
  });
  if ($("rvSug")) $("rvSug").addEventListener("click", () => {
    const sug = new Set((rv.payload || {}).shortlist || []);
    box.querySelectorAll("input[data-id]").forEach((i) => { i.checked = sug.has(i.dataset.id); });
    cnt();
  });
  if ($("rvNone")) $("rvNone").addEventListener("click", () => all(false));
  // «все подходящие»: предложенные и все, кого отсев признал подходящими, даже если их больше предела
  const passAll = () => {
    const on = new Set([...((rv.payload || {}).shortlist || []), ...selPassed((rv.payload || {}).items)]);
    box.querySelectorAll("input[data-id]").forEach((i) => { i.checked = on.has(i.dataset.id); });
    cnt();
  };
  if ($("rvPass")) $("rvPass").addEventListener("click", passAll);
  if ($("rvPass2")) $("rvPass2").addEventListener("click", passAll);
  if ($("rvSug2")) $("rvSug2").addEventListener("click", () => $("rvSug").click());
  if ($("rvTrim")) $("rvTrim").addEventListener("click", () => {
    const pl = rv.payload || {};
    const on = new Set((pl.shortlist || []).slice(0, Number(pl.limit || 0)));
    box.querySelectorAll("input[data-id]").forEach((i) => { i.checked = on.has(i.dataset.id); });
    cnt();
  });
  $("rvGo").addEventListener("click", () => sendReview(s, rv));
  box.querySelectorAll("input[data-id]").forEach((i) => i.addEventListener("change", cnt));
  cnt();
  if (rv.gate === "frame") {
    const upd = () => {
      const rows = [...box.querySelectorAll("tr[data-attr]")];
      const on = (r) => r.querySelector("input[data-keep]").checked;
      const w = (r) => { const i = r.querySelector("input[data-w]"); return i && on(r) ? Math.max(0, Number(i.value) || 0) : 0; };
      const total = rows.reduce((t, r) => t + w(r), 0);
      for (const r of rows) {
        const cell = r.querySelector("[data-share]");
        r.classList.toggle("sel-off", !on(r));
        if (r.dataset.kind === "text") { cell.textContent = "не в ранге"; continue; }
        cell.textContent = !on(r) ? "убран" : w(r) && total ? `${Math.round((w(r) / total) * 100)}% балла` : "не в ранге";
      }
    };
    box.querySelectorAll("input[data-w], input[data-keep]").forEach((i) => i.addEventListener("input", upd));
    upd();
  }
}

// как признак влияет на ранг — простыми словами
const SEL_BETTER = { high: "больше — лучше", low: "меньше — лучше", yes: "лучше, если «да»", no: "лучше, если «нет»",
  newer: "чем позже, тем лучше", older: "чем раньше, тем лучше" };
function selEffect(a) {
  if (a.kind === "text") return '<span class="muted">для чтения: на ранг не влияет</span>';
  const better = a.kind === "list"
    ? `чем больше нужных пунктов, тем лучше${(a.wanted || []).length ? `: ${esc(a.wanted.slice(0, 6).join(", "))}` : ""}`
    : SEL_BETTER[a.better] || (a.kind === "bool" ? SEL_BETTER.yes : a.kind === "date" ? SEL_BETTER.newer : SEL_BETTER.high);
  return `${better}${Number(a.weight) ? "" : ' <span class="muted">(вес 0 — сейчас не влияет)</span>'}`;
}

// кого ищем: кто считается кандидатом, кто нет, где ищем
function selFrameSummary(fr, li) {
  const parts = [];
  if ((fr.inclusion || []).length) parts.push(`<div><h4>Кто подходит</h4><ul>${li(fr.inclusion)}</ul></div>`);
  if ((fr.exclusion || []).length) parts.push(`<div><h4>Кто не подходит</h4><ul>${li(fr.exclusion)}</ul></div>`);
  if ((fr.benchmarks || []).length) parts.push(`<div><h4>Не кандидаты (конкуренты, примеры, исключённые)</h4><ul>${li(fr.benchmarks)}</ul></div>`);
  if ((fr.required_angles || []).length) parts.push(`<div><h4>Обязательные поиски по заданию (${fr.required_angles.length})</h4><ul>${li(fr.required_angles)}</ul></div>`);
  if ((fr.angles || []).length) parts.push(`<div><h4>Где ищем (${fr.angles.length} ${plural(fr.angles.length, "направление", "направления", "направлений")})</h4><ul>${li(fr.angles)}</ul></div>`);
  if (!parts.length) return "";
  const what = { find: "ищем кандидатов", check: "проверяем список из задания", extend: "проверяем список и ищем недостающих" }[fr.start] || "";
  const n = [what, fr.top_n ? `в первую группу — ${fr.top_n}` : "", fr.shortlist ? `подробно проверяем до ${fr.shortlist}` : ""].filter(Boolean).join(", ");
  return `<details class="sel-help"><summary>Кого ищем ${fr.object_kind ? `(${esc(fr.object_kind)})` : ""}${n ? ` <small>${esc(n)}</small>` : ""}</summary>
    <div class="sel-frame-grid">${parts.join("")}</div></details>`;
}

// кого отсев признал подходящими (и добавленные вами)
function selPassed(items) {
  return (items || []).filter((x) => (x.screen && x.screen.result === "pass") || (x.expert && x.expert.verdict === "yes") || x.seed).map((x) => x.id);
}

// подходящих больше, чем вошло в предложенный список: выбор — урезать до предела или оставить всех подходящих
function selPassedNote(rv, items, short) {
  if (rv.gate !== "shortlist") return "";
  const passed = selPassed(items);
  const out = passed.filter((id) => !short.has(id));
  const lim = Number((rv.payload || {}).limit || 0);
  if (!out.length && lim && short.size > lim) {
    return `<div class="set-notice small"><b>Подходят ${passed.length} — в список предложены все подходящие (${short.size}), хотя по заданию и настройкам — до ${lim}.</b>
      Подходящие не отсекаются сами: подтверждённые страницей или хоть одним экспертом. Можно
      <button type="button" class="link small" id="rvTrim">урезать до ${lim}</button> (первые ${lim} по порядку: подтверждённые и страницей, и экспертами → страницей → только экспертами).
      Подробная проверка — около $0,05–0,25 за кандидата.</div>`;
  }
  if (!out.length) return "";
  return `<div class="set-notice warn small"><b>Подходят ${passed.length}, а в предложенный список (${short.size}) вошли не все — ${out.length} подходящих за его пределами.</b>
    Выберите: <button type="button" class="link small" id="rvSug2">урезать до ${short.size}, как предложено</button> или
    <button type="button" class="link small" id="rvPass2">оставить всех подходящих (${new Set([...short, ...passed]).size})</button>.
    Подробная проверка — около $0,05–0,25 за кандидата.</div>`;
}

// охват обязательных поисков задания в коротком списке: сколько кандидатов каждой категории / типа
function selCoverage(cov) {
  if (!(cov || []).length) return "";
  const rows = cov.map((x) => `<tr class="${x.in < 3 ? "sel-cov-low" : ""}"><td>${esc(x.angle.length > 90 ? x.angle.slice(0, 88) + "…" : x.angle)}</td>`
    + `<td>${x.in}${x.added ? ` <span class="muted small">(+${x.added} добавлено)</span>` : ""}</td><td>${x.found}</td></tr>`).join("");
  const low = cov.filter((x) => x.in < 3).length;
  return `<details class="sel-help" ${low ? "open" : ""}><summary>Охват обязательных поисков задания${low ? ` — <span class="warn-text">мало в ${low}</span>` : ""}</summary>
    <p class="muted small">Сколько кандидатов каждого поиска из задания (категория, тип производителя) в коротком списке. Если меньше 3, программа сама добавила лучших из этого поиска; если и найдено меньше — больше взять неоткуда.</p>
    <div class="table-wrap"><table class="sel-table"><thead><tr><th>Поиск</th><th>В списке</th><th>Найдено</th></tr></thead><tbody>${rows}</tbody></table></div></details>`;
}

// план поиска: судьба каждого направления — выполнено, пропущено (и почему), не ответило; сколько нашло только оно
const SEL_PLAN = { done: ["ok", "выполнено"], skipped: ["plain", "пропущено"], failed: ["bad", "не ответило"], planned: ["plain", "не начато"] };
function selPlan(plan) {
  const items = (plan || {}).items || [], c = (plan || {}).counts || {};
  if (!items.length) return "";
  const bad = items.filter((x) => x.status !== "done");
  const rows = items.map((x) => {
    const b = SEL_PLAN[x.status] || SEL_PLAN.planned;
    return `<li><span class="badge ${b[0]}">${b[1]}</span> <b>${esc(shortTitle(x.angle, 90))}</b>`
      + `${x.required ? ' <span class="badge plain">обязательный</span>' : ""}${x.new ? ' <span class="badge plain">новое</span>' : ""}`
      + `<div class="muted small">${x.searches ? `ответило поисков ${x.ok} из ${x.searches}, нашло ${x.found}, только оно ${x.unique}` : "не искали"}`
      + `${x.reason ? `, ${esc(x.reason)}` : ""}</div></li>`;
  }).join("");
  return `<details class="sel-help" ${c.required && c.required_done < c.required ? "open" : ""}><summary>План поиска: выполнено ${c.done} из ${c.total}`
    + (c.required ? `, обязательных ${c.required_done} из ${c.required}` : "") + (bad.length ? ` — <span class="warn-text">не выполнено ${bad.length}</span>` : "") + `</summary>
    <p class="muted small">По каждому направлению: сколько поисков ответило, сколько кандидатов нашло и сколько из них не нашло ни одно другое направление. Необязательные направления пропускаются, только если список почти полон и контрольный поиск не принёс новых.</p>
    <ul class="sel-plan">${rows}</ul></details>`;
}

// возможно, одна группа компаний: склеить — по галочке
function selGroups(groups, items) {
  if (!(groups || []).length) return "";
  const nm = Object.fromEntries((items || []).map((x) => [x.id, x.name]));
  return `<div class="sel-groups"><p class="small"><b>Возможно, одна группа компаний</b> — задание считает группу одним кандидатом. Отметьте, что склеить:</p>`
    + groups.map((g, i) => `<label class="sel-item"><input type="checkbox" data-merge="${i}"><span>${g.ids.map((id) => `<b>${esc(nm[id] || id)}</b>`).join(" + ")}`
      + ` <small class="muted">группа: ${esc(g.group)}</small></span></label>`).join("") + "</div>";
}

async function sendReview(s, rv) {
  const box = $("pReview");
  let decision = {};
  if (rv.gate === "frame") {
    const drop = [...box.querySelectorAll("input[data-keep]")].filter((i) => !i.checked).map((i) => i.dataset.keep);
    const weights = Object.fromEntries([...box.querySelectorAll("input[data-w]")].map((i) => [i.dataset.w, Number(i.value) || 0]));
    const screen = [...box.querySelectorAll("input[data-screen]")].filter((i) => i.checked).map((i) => i.dataset.screen);
    const add = ($("rvAddAttr").value || "").split(",").map((x) => x.trim()).filter(Boolean);
    decision = { drop, weights, screen, add };
  } else {
    const boxes = [...box.querySelectorAll("input[data-id]")];
    const add = ($("rvAdd").value || "").split("\n").map((x) => x.trim()).filter(Boolean);
    decision = rv.gate === "candidates"
      ? { drop: boxes.filter((i) => !i.checked).map((i) => i.dataset.id), add }
      : { keep: boxes.filter((i) => i.checked).map((i) => i.dataset.id), add };
    if (rv.gate === "shortlist" && !decision.keep.length && !add.length) { toast("Отметьте хотя бы один объект"); return; }
    const groups = ((rv.payload || {}).groups) || [];
    const merge = [...box.querySelectorAll("input[data-merge]")].filter((i) => i.checked).map((i) => (groups[Number(i.dataset.merge)] || {}).ids || []).filter((x) => x.length > 1);
    if (merge.length) decision.merge = merge;
  }
  $("rvGo").disabled = true;
  try {
    await api(`/api/sessions/${encodeURIComponent(s.id)}/review`, { method: "POST", body: { gate: rv.gate, decision } });
    box.dataset.key = "";
    openSession(s.id);
  } catch (e) { toast(e.message); $("rvGo").disabled = false; }
}

/* ---------------------------------------------------------------- таблица с весами */

const selState = {};  // id заседания → { data, weights, trust }

async function renderSelection(s) {
  const box = $("vSelection");
  const on = s.mode === "selection" && s.done;
  box.hidden = !on;
  if (!on) { box.innerHTML = ""; return; }
  if (box.dataset.for === s.id) return;
  box.dataset.for = s.id;
  if (s.selMethod === "dossier") { await selDossiers(s.id); return; }
  box.innerHTML = '<p class="muted small">Загружаю таблицу…</p>';
  await selRank(s.id);
}

let selSeq = 0;  // номер последнего запроса пересчёта: ответы на старые (при быстром движении ползунка) отбрасываются

async function selRank(id, weights, trust) {
  const box = $("vSelection");
  const seq = ++selSeq;
  try {
    const d = await api(`/api/sessions/${encodeURIComponent(id)}/selection/rank`, { method: "POST", body: { weights: weights || null, use_trust: trust ?? null } });
    if (seq !== selSeq) return;
    const reset = !weights;
    selState[id] = { data: d, weights: { ...d.weights }, trust: trust ?? d.use_trust };
    // ползунки рисуются один раз: перерисовка посреди перетаскивания сбивала бы его; «как в заседании» — заново
    if (reset || box.dataset.ctrl !== id) selDraw(id); else selTable(id);
  } catch (e) { if (seq === selSeq) box.innerHTML = `<p class="muted small">Таблица недоступна: ${esc(e.message)}</p>`; box.dataset.ctrl = ""; }
}

function selDraw(id) {
  const st = selState[id];
  const d = st.data;
  const box = $("vSelection");
  const scored = (d.attributes || []).filter((a) => a.scorable_kind);
  box.dataset.ctrl = id;
  box.innerHTML = `<h3>Таблица и веса</h3>
    <p class="muted small">Двигайте веса — ранг пересчитывается сразу, без моделей и без денег. Нажмите на ячейку — источник, цитата и копия страницы.
      Д — документ, С — сайт компании, В — вторичный, ? — цитата не найдена.</p>
    <div class="sel-weights">${scored.map((a) => `<label><span>${esc(a.name)}</span>
      <input type="range" min="0" max="10" step="1" value="${st.weights[a.id] ?? a.weight}" data-wa="${esc(a.id)}"><b>${st.weights[a.id] ?? a.weight}</b></label>`).join("")}
      <label class="switch"><input type="checkbox" id="selTrust" ${st.trust !== false ? "checked" : ""}><span class="sw" aria-hidden="true"></span>
        <span>Учитывать надёжность источника</span></label></div>
    <div class="sel-actions"><a class="btn small" id="selXlsx" href="#"><svg class="ic" aria-hidden="true"><use href="#i-dl"/></svg>Excel с этими весами</a>
      <button type="button" class="link small" id="selReset">Веса как в заседании</button></div>
    <div id="selTableBox"></div>
    <div id="selCellBox" class="sel-cellbox" hidden></div>
    ${(d.directory || []).length ? `<h4>Найти компанию среди всех кандидатов (${d.directory.length})</h4>
      <input type="search" id="selFind" class="sel-find" placeholder="Название латиницей, иероглифами или сайт" autocomplete="off">
      <div id="selFindBox" class="sel-find-box"></div>` : ""}`;
  if ($("selFind")) $("selFind").addEventListener("input", () => selFind(id));
  let timer = null;
  box.querySelectorAll("input[data-wa]").forEach((inp) => inp.addEventListener("input", () => {
    inp.nextElementSibling.textContent = inp.value;
    selState[id].weights[inp.dataset.wa] = Number(inp.value);
    clearTimeout(timer);
    timer = setTimeout(() => selRank(id, selState[id].weights, $("selTrust").checked), 250);
  }));
  $("selTrust").addEventListener("change", () => selRank(id, selState[id].weights, $("selTrust").checked));
  $("selReset").addEventListener("click", () => selRank(id, null, null));
  selTable(id);
}

function selTable(id) {
  const st = selState[id];
  const d = st.data;
  const attrs = d.attributes || [];
  const names = d.names || {};
  const cell = (oid, a) => {
    const c = ((d.cells || {})[oid] || {})[a.id] || {};
    const [k, mark, word] = SEL_STATUS[c.status || "none"] || SEL_STATUS.none;
    if (!c.value) return `<td class="muted">—</td>`;
    const v = `${c.value}${c.unit && !String(c.value).includes(c.unit) ? ` ${c.unit}` : ""}`;
    return `<td><button type="button" class="sel-cell" data-o="${esc(oid)}" data-a="${esc(a.id)}" title="${esc(word)}${c.quote ? ` — «${esc(c.quote.slice(0, 200))}»` : ""}">
      ${esc(v.length > 48 ? v.slice(0, 46) + "…" : v)} <span class="badge ${k}">${mark}</span></button></td>`;
  };
  const top = d.top_n || (d.ranking || []).length;
  const w = st.weights;
  // допуск — отдельно от баллов: нарушенное обязательное условие не пускает в первую группу и в победители (S17)
  const elig = d.eligibility || {};
  const group = new Set(d.first_group || (d.ranking || []).filter((r) => r.rank <= top).map((r) => r.object));
  const GATE = { fail: ["bad", "нарушено условие"], conflict: ["warn", "условие спорно"], unknown: ["warn", "условие не подтверждено"] };
  const gate = (oid) => {
    const e = elig[oid];
    const g = e && GATE[e.status];
    if (!g) return "";
    const why = Object.values(e.items || {}).filter((x) => x.status !== "pass").map((x) => `${x.name}: ${x.why}`).join("; ");
    return `<br><span class="badge ${g[0]}" title="${esc(why)}">${g[1]}</span>`;
  };
  const none = Object.keys(elig).length && !Object.values(elig).some((e) => e.status !== "fail");
  $("selTableBox").innerHTML = `${none ? `<div class="alert warn">Подходящих нет: у каждого объекта нарушено обязательное условие — ранг только для сравнения.</div>` : ""}<div class="table-wrap"><table class="sel-table sel-wide"><thead><tr><th>№</th><th>Объект</th><th>Балл</th>${attrs.map((a) => `<th title="${esc(a.name)}">${esc(selShort(a.name))}${a.scorable_kind ? ` <span class="muted small">×${w[a.id] ?? a.weight}</span>` : ""}</th>`).join("")}</tr></thead>
    <tbody>${(d.ranking || []).map((r) => `<tr class="${group.has(r.object) ? "sel-top" : ""}"><td>${r.rank}${group.has(r.object) ? " ✓" : ""}</td>
      <td><b>${esc(names[r.object] || r.object)}</b>${(d.origin || {})[r.object] ? `<br><span class="muted small">${esc(d.origin[r.object])}</span>` : ""}${gate(r.object)}</td><td>${String(r.score).replace(".", ",")}</td>${attrs.map((a) => cell(r.object, a)).join("")}</tr>`).join("")}</tbody></table></div>
    ${(d.voi || []).length ? `<h4>Что выяснить, чтобы выбор не поменялся неожиданно</h4><ul>${d.voi.map((v) => `<li>${esc(names[v.object] || v.object)}: ${esc(v.text)}</li>`).join("")}</ul>` : ""}
    ${(d.sensitivity || []).length ? `<h4>Устойчивость ранга к весам</h4><ul>${d.sensitivity.slice(0, 8).map((x) => `<li>${esc(x.text)}</li>`).join("")}</ul>` : ""}`;
  $("selXlsx").href = `/api/sessions/${encodeURIComponent(id)}/selection.xlsx?weights=${encodeURIComponent(Object.entries(w).map(([k, v]) => `${k}:${v}`).join(","))}&trust=${st.trust === false ? 0 : 1}`;
  $("selTableBox").querySelectorAll(".sel-cell").forEach((b) => b.addEventListener("click", () => selCell(id, b.dataset.o, b.dataset.a)));
}

function selFind(id) {
  const q = $("selFind").value.trim().toLowerCase();
  const box = $("selFindBox");
  if (q.length < 2) { box.innerHTML = ""; return; }
  const hits = (selState[id].data.directory || []).filter((x) => [x.name, ...(x.names || []), x.website || ""]
    .some((n) => String(n).toLowerCase().includes(q))).slice(0, 30);
  box.innerHTML = hits.length ? `<ul>${hits.map((x) => `<li><b>${esc(x.name)}</b>${(x.names || []).filter((n) => n !== x.name).length ? ` <span class="muted small">${esc(x.names.filter((n) => n !== x.name).join(", "))}</span>` : ""}
    — ${esc(x.status)}${x.website ? `, <span class="muted small">${esc(x.website.replace(/^https?:\/\//, ""))}</span>` : ""}${x.reason ? `<br><span class="muted small">${esc(x.reason)}</span>` : ""}</li>`).join("")}</ul>`
    : '<p class="muted small">Такой компании среди найденных нет.</p>';
}

function selCell(id, oid, aid) {
  const d = selState[id].data;
  const c = ((d.cells || {})[oid] || {})[aid] || {};
  const a = (d.attributes || []).find((x) => x.id === aid) || {};
  const [k, , word] = SEL_STATUS[c.status || "none"] || SEL_STATUS.none;
  const opts = (c.options || []).map((o) => `<li>${esc(o.value)} ${esc(o.unit || "")} — ${esc(o.by)}${o.found ? ", цитата найдена" : ", цитата не найдена"}${selUrl(o.url) ? `, <a href="${esc(selUrl(o.url))}" target="_blank" rel="noopener noreferrer">${esc(o.url.replace(/^https?:\/\//, "").slice(0, 60))}</a>` : ""}</li>`).join("");
  const box = $("selCellBox");
  box.hidden = false;
  box.innerHTML = `<h4>${esc((d.names || {})[oid] || oid)}, ${esc(a.name || aid)}</h4>
    <p><b>${esc(c.value || "—")} ${esc(c.unit || "")}</b> <span class="badge ${k}">${esc(word)}</span>${c.as_of ? `, на ${esc(c.as_of)}` : ""}${c.ruled ? ", решено советом" : c.auto ? `, источники расходились, ${esc(c.auto)}` : c.neutral ? ", спорно, на выбор не влияет: при любом значении первая группа и лидер те же — совет не судил" : ""}</p>
    ${c.quote ? `<blockquote>«${esc(c.quote)}»</blockquote>` : ""}
    ${c.url ? `<p>${selUrl(c.url) ? `<a href="${esc(selUrl(c.url))}" target="_blank" rel="noopener noreferrer">${esc(c.url)}</a>` : esc(c.url)}${c.copy ? `, <button type="button" class="link small" id="selCopy">копия страницы</button>` : ""}</p>` : ""}
    ${c.context ? `<p class="muted small">Вокруг цитаты на странице: ${esc(c.context)}</p>` : ""}
    ${opts ? `<details><summary>Варианты источников (${(c.options || []).length})</summary><ul>${opts}</ul></details>` : ""}
    <div id="selCopyText" class="sel-copy" hidden></div>`;
  if ($("selCopy")) $("selCopy").addEventListener("click", async () => {
    try {
      const p = await api(`/api/sources/${encodeURIComponent(c.copy)}`);
      const t = $("selCopyText");
      t.hidden = false;
      t.innerHTML = `<p class="muted small">Копия от ${esc(p.fetched || "—")}, ${esc(p.url)}</p><pre>${esc((p.text || "").slice(0, 20000))}</pre>`;
    } catch (e) { toast(e.message); }
  });
  box.scrollIntoView({ behavior: "smooth", block: "nearest" });
}

/* ---------------------------------------------------------------- экран вопроса */

/* эксперты на это заседание: список моделей OpenRouter (пусто — как в настройках) */
let selExperts = [];
function selExpertsDraw() {
  const box = $("selExperts");
  if (!box) return;
  box.innerHTML = selExperts.length ? selExperts.map((m, i) => `<span class="chip">${esc(m)} <button type="button" class="link small" data-rmx="${i}" aria-label="Убрать ${esc(m)}">×</button></span>`).join("")
    : '<span class="muted small">как в настройках</span>';
  box.querySelectorAll("[data-rmx]").forEach((b) => b.addEventListener("click", () => { selExperts.splice(Number(b.dataset.rmx), 1); selExpertsDraw(); if (window.formChanged) formChanged(); }));
}
async function selModelsLoad() {
  if ($("modelList") && $("modelList").options.length) return;
  try {
    const r = await api("/api/models?limit=2000");
    if (r.available) $("modelList").innerHTML = r.items.map((m) => `<option value="${esc(m.id)}">${esc(m.date)}, $${m.prompt}/$${m.completion}</option>`).join("");
  } catch { /* без каталога — вводят вручную */ }
}
function selExpertAdd() {
  const inp = $("selExpertAdd");
  const v = inp.value.trim();
  if (!v) return;
  if (!v.includes("/") || /\s/.test(v)) { toast("Модель OpenRouter вида «поставщик/модель», например deepseek/deepseek-chat"); return; }
  if (!selExperts.includes(v)) selExperts.push(v);
  inp.value = "";
  selExpertsDraw();
  if (window.formChanged) formChanged();
}
// советник: сколько и каких экспертов взять под это задание (рынок, страны, языки)
async function selExpertAdvise() {
  const box = $("selExpertAdvice");
  const q = ($("question") || {}).value || "";
  if (q.trim().length < 3) { toast("Сначала напишите задание"); return; }
  box.hidden = false;
  box.innerHTML = '<p class="muted small">Советник разбирает задание…</p>';
  let r;
  try {
    r = await api("/api/advise/experts", { method: "POST", body: { question: q, current: selExperts, mock: !!($("mock") && $("mock").checked) } });
  } catch (e) { box.innerHTML = `<p class="muted small">Подбор не удался: ${esc(e.message)}</p>`; return; }
  const a = r.advice || {};
  const ex = a.experts || [];
  const money2 = (v) => String(v ?? "?").replace(".", ",");
  const meta = [a.market ? `рынок: ${esc(a.market)}` : "", (a.regions || []).length ? `регионы: ${esc(a.regions.join(", "))}` : "",
    (a.languages || []).length ? `языки: ${esc(a.languages.join(", "))}` : ""].filter(Boolean).join(", ");
  box.innerHTML = `<p class="small"><b>Советник предлагает экспертов: ${ex.length}</b>${r.source === "rules" ? " (по правилам)" : r.advisor_model ? ` (${esc(r.advisor_model)})` : ""}${meta ? `<br><span class="muted">${meta}</span>` : ""}</p>
    ${a.count_why ? `<p class="small muted">${esc(a.count_why)}</p>` : ""}
    <ul class="small">${ex.map((p) => `<li><b>${esc(p.model)}</b> — ≈ $${money2((r.price_700 || {})[p.model])} на 700 кандидатов${p.why ? `<br><span class="muted">${esc(p.why)}</span>` : ""}</li>`).join("")}</ul>
    ${(a.caveats || []).length ? `<p class="small muted">${a.caveats.map(esc).join("<br>")}</p>` : ""}
    <p class="small">Всего ≈ $${money2(r.total_700 ?? 0)} на 700 кандидатов${r.cost ? `, подбор стоил $${money2(r.cost)}` : ""}.</p>
    ${ex.length ? '<button type="button" class="btn small" id="selExpertTake">Взять этих экспертов</button>' : ""}`;
  if ($("selExpertTake")) $("selExpertTake").addEventListener("click", () => {
    selExperts = ex.map((p) => p.model);
    selExpertsDraw();
    box.hidden = true;
    if (window.formChanged) formChanged();
    toast(`Эксперты: ${selExperts.length}`);
  });
}
document.addEventListener("DOMContentLoaded", () => {
  if ($("selExpertAdvise")) $("selExpertAdvise").addEventListener("click", selExpertAdvise);
  const offNote = () => { if ($("selExpertOff")) $("selExpertOff").hidden = $("selStart").value !== "check"; };
  if ($("selStart")) { $("selStart").addEventListener("change", offNote); offNote(); }
  if (!$("selExpertAdd")) return;
  $("selExpertAdd").addEventListener("focus", selModelsLoad, { once: true });
  $("selExpertAdd").addEventListener("keydown", (ev) => { if (ev.key === "Enter") { ev.preventDefault(); selExpertAdd(); } });
  $("selExpertAddBtn").addEventListener("click", selExpertAdd);
  selExpertsDraw();
});

// метод «Отбора» из настроек: «досье» (по умолчанию) — досье на каждую компанию, лучших выбирают «Дебаты»;
// отсева экспертами, подробной таблицы, первой группы и остановки на коротком списке в нём нет (аудит, T2)
function selDossier() {
  return ((typeof config !== "undefined" && config && config.selection) || {}).method !== "table";
}

function selMethodSync() {
  const dossier = selDossier();
  for (const id of ["selTableRow", "selExpertsField", "selRevShortRow"]) if ($(id)) $(id).hidden = dossier;
  const note = $("selDossierNote");
  if (note) {
    note.hidden = !dossier;
    note.textContent = "Метод «досье»: каждая найденная компания получает короткое досье из поиска, лучших потом выбирает совет "
      + "(«Обсудить финалистов»). Отсева экспертами, подробной таблицы и первой группы в нём нет — эти поля появятся "
      + "при методе «таблица» (Настройки → Отбор).";
  }
}

function selectionRequest() {
  const num = (id) => { const v = $(id).value.trim(); return v === "" ? null : Math.max(0, Number(v) || 0); };
  const dossier = selDossier();
  const review = [["selRevFrame", "frame"], ["selRevCand", "candidates"], ["selRevShort", "shortlist"]]
    .filter(([id, g]) => $(id).checked && !(dossier && g === "shortlist")).map(([, g]) => g);
  const out = { start: $("selStart").value, review };
  if (dossier) return out;  // скрытые поля табличного метода не уходят в запрос
  const sl = num("selShortlist"), top = num("selTop");
  if (sl !== null) out.shortlist = sl;
  if (top !== null) out.top_n = top;
  if (selExperts.length) out.experts = [...selExperts];
  return out;
}

function selectionRestore(o) {
  if (o.start) { $("selStart").value = o.start; $("selStart").dispatchEvent(new Event("change")); }
  $("selShortlist").value = o.shortlist ?? "";
  $("selTop").value = o.top_n ?? "";
  selExperts = [...(o.experts || [])];
  selExpertsDraw();
  if (o.review) {
    $("selRevFrame").checked = o.review.includes("frame");
    $("selRevCand").checked = o.review.includes("candidates");
    $("selRevShort").checked = o.review.includes("shortlist");
  }
}

/* ---------------------------------------------------------------- «Отбор» по досье: группы и финалисты для «Дебатов» */

async function selDossiers(id) {
  const box = $("vSelection");
  box.innerHTML = '<p class="muted small">Загружаю список…</p>';
  let d;
  try { d = await api(`/api/sessions/${encodeURIComponent(id)}/selection/dossiers`); }
  catch (e) { box.innerHTML = `<p class="muted small">Список недоступен: ${esc(e.message)}</p>`; return; }
  const card = (o, g) => {
    const site = selUrl(o.website);
    const src = (o.sources || []).map(selUrl).filter(Boolean).slice(0, 3);
    // пометки, причина и оговорка — из единой структуры итога (этап Ж): те же, что в отчёте, Excel и файле финалистов
    const marks = o.marks || [o.memory ? "по памяти модели" : "", o.link === "dead" ? "ссылки не открылись" : "",
      o.link === "no_name" ? "на странице нет названия" : "", o.seed ? "из задания" : ""].filter(Boolean);
    const about = [o.kind, o.products].filter(Boolean).join("; ");
    return `<div class="sel-dos-row"><label class="sel-dos-pick"><input type="checkbox" class="sel-dos-chk" data-id="${esc(o.id)}" ${g === "fit" ? "checked" : ""} aria-label="${esc(o.name)}: в финалисты"></label>
      <details class="sel-dos"><summary>
        <span class="sel-dos-name"><b>${esc(o.name)}</b>${o.names && o.names.length ? ` <span class="muted small">${esc(o.names.join(", ").slice(0, 80))}</span>` : ""}
        <span class="muted small">${esc([o.location, about].filter(Boolean).join(", ").slice(0, 140))}</span></span><svg class="ic chev" aria-hidden="true"><use href="#i-down"/></svg></summary>
      <div class="sel-dos-body">
        ${site ? `<p><a href="${esc(site)}" target="_blank" rel="noopener noreferrer">${esc(site.replace(/^https?:\/\//, "").replace(/\/$/, ""))}</a></p>` : ""}
        ${o.facts ? `<p>${esc(o.facts)}</p>` : ""}
        <p><span class="badge ${(SEL_GROUP[g] || [])[1] || "plain"}">${esc(SEL_FIT[o.fit] || "не выяснено")}</span> ${esc(o.reason || "")}
          ${marks.length ? `<span class="muted small">(${esc(marks.join(", "))})</span>` : ""}</p>
        ${o.doubt ? `<p class="small">Под вопросом: ${esc(o.doubt)}</p>` : ""}
        ${(o.other || []).map((v) => `<p class="small muted">Другая версия досье — ${esc(v)}</p>`).join("")}
        ${src.length ? `<p class="small">Источники: ${src.map((u) => `<a href="${esc(u)}" target="_blank" rel="noopener noreferrer">${esc(u.replace(/^https?:\/\//, "").split("/")[0])}</a>`).join(", ")}</p>` : ""}
      </div></details></div>`;
  };
  const groups = d.groups || {};
  const st = d.stats || {};
  box.innerHTML = `<h3>Найденные компании</h3>
    <p class="muted small">У каждой — короткое досье из поиска в интернете: сайт, что делает, подходит ли под условия задания и почему.
      Отметьте финалистов (по умолчанию — все «подходят») и передайте их совету: «Подробное обсуждение» сравнит их и выберет лучших.</p>
    <div class="sel-actions"><button type="button" class="btn primary" id="selDebate">Обсудить финалистов советом</button>
      <span class="muted small" id="selPickN"></span></div>
    ${["fit", "maybe", "unfit"].filter((g) => (groups[g] || []).length).map((g) => `<section class="sel-dos-group">
      <h4><span class="badge ${SEL_GROUP[g][1]}">${SEL_GROUP[g][0]}</span> ${groups[g].length}
        <button type="button" class="link small" data-all="${g}">отметить все</button>
        <button type="button" class="link small" data-none="${g}">снять</button></h4>
      ${groups[g].map((o) => card(o, g)).join("")}</section>`).join("")}
    ${d.summary && d.summary.unprocessed ? `<p class="muted small">${esc(d.summary.unprocessed_line)} Список — в полном отчёте и Excel.</p>`
      : !d.summary && d.pending ? `<p class="muted small">Ещё ${d.pending} не вошли в предел кандидатов — список в полном отчёте.</p>` : ""}
    ${st.total ? `<p class="muted small">Досье поиском: ${st.searched || 0} из ${st.total}${st.memory ? `, по памяти модели ${st.memory}` : ""}.</p>` : ""}`;
  const count = () => { const n = box.querySelectorAll(".sel-dos-chk:checked").length; $("selPickN").textContent = `выбрано ${n}`; $("selDebate").disabled = !n; };
  box.querySelectorAll(".sel-dos-chk").forEach((c) => {
    c.addEventListener("change", count);
  });
  box.querySelectorAll("[data-all],[data-none]").forEach((b) => b.addEventListener("click", () => {
    const g = b.dataset.all || b.dataset.none;
    box.querySelectorAll(`.sel-dos-group:has([data-all="${g}"]) .sel-dos-chk`).forEach((c) => { c.checked = !!b.dataset.all; });
    count();
  }));
  $("selDebate").addEventListener("click", async () => {
    const ids = [...box.querySelectorAll(".sel-dos-chk:checked")].map((c) => c.dataset.id);
    if (!ids.length) return;
    $("selDebate").disabled = true;
    // сначала — что уйдёт в «Дебаты» и сколько это может стоить (аудит 13.12, S10)
    let p;
    try { p = await api(`/api/sessions/${encodeURIComponent(id)}/selection/debate`, { method: "POST", body: { ids, preview: true } }); }
    catch (e) { toast(`Не получилось подготовить: ${e.message}`, 6000); $("selDebate").disabled = false; return; }
    const usd = (x) => (x == null ? "?" : `$${Number(x).toFixed(x < 1 ? 2 : 1)}`);
    const grp = Object.entries(p.groups || {}).map(([g, n]) => `${(SEL_GROUP[g] || [g])[0].toLowerCase()} ${n}`).join(", ");
    const kept = [p.context ? "контекст" : "", (p.criteria || []).length ? `критерии (${p.criteria.length})` : "",
      p.web_search ? `поиск у ${p.web_search} участн.` : "", p.fact_check ? "проверка фактов" : ""].filter(Boolean);
    const msg = [`В «Подробное обсуждение» уйдёт ${p.count} ${plural(p.count, "компания", "компании", "компаний")} (${grp}).`,
      `Из «Отбора» переносятся: ${kept.length ? kept.join(", ") : "только состав участников"}.`,
      `Файлы: ${(p.files || []).join(", ")}.`,
      ...(p.warnings || []),
      p.low != null ? `Оценка цены: ${usd(p.low)}–${usd(p.high)}, лимит ${usd(p.budget)}.` : `Лимит расходов: ${usd(p.budget)}.`,
      ].map((x) => `<p>${esc(x)}</p>`).join("");
    if (!(await ask({ title: "Обсудить финалистов советом?", html: msg, ok: "Начать обсуждение" }))) { $("selDebate").disabled = false; return; }
    try {
      const r = await api(`/api/sessions/${encodeURIComponent(id)}/selection/debate`, { method: "POST", body: { ids } });
      toast(`Совет обсуждает финалистов: ${ids.length}`);
      openSession(r.id);
    } catch (e) { toast(`Не запустилось: ${e.message}`, 6000); $("selDebate").disabled = false; }
  });
  count();
}
