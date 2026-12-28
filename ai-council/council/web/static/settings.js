/* Страница «Настройки»: участники и модели, параметры заседания, проверка фактов, оформление, версия программы.
   Использует общие функции из app.js: $, esc, api, showView, closeStream, markActiveHistory, initForm. */

const SET = { data: null, orig: "", tab: "members", writable: true, logo: "", models: null, updates: null, rev: 0,
  sys: null, check: null, poll: null, restarting: false };
const EFFORTS = [["", "как в общих"], ["none", "не задавать"], ["low", "низкая"], ["medium", "средняя"], ["high", "высокая"]];
const MODES = [["debate", "Подробное обсуждение"], ["research", "Исследование"], ["quick", "Быстрый ответ"]];

function setDirty() {
  const dirty = JSON.stringify(SET.data) !== SET.orig;
  if ($("setBody").querySelector(".set-src")) setMarks();
  $("setSave").disabled = !dirty || !SET.writable;
  $("setState").textContent = dirty ? "Есть несохранённые изменения" : "";
  $("saveBar").classList.toggle("clean", !dirty);
  return dirty;
}

function notice(html, kind = "") {
  $("setNotice").innerHTML = html ? `<div class="set-notice ${kind}">${html}</div>` : "";
}

async function openSettings(tab = "") {
  if (typeof closeStream === "function") closeStream();
  current = null;
  go(tab ? `#/settings/${tab}` : "#/settings");
  showView("settings");
  SET.query = ""; $("setSearch").value = "";
  SET.tab = SET_TABS[tab] ? tab : "members";
  $("settings").classList.toggle("at-list", !tab);
  markActiveHistory();
  notice("");
  try {
    const r = await api("/api/settings");
    SET.data = r.settings; SET.orig = JSON.stringify(r.settings); SET.writable = r.writable; SET.logo = r.logo;
    SET.rev = r.models_rev || 0;
    SET.defaults = r.defaults || null;
    SET.logoWritable = r.logo_writable;
    if (typeof showConfigProblem === "function") showConfigProblem(r.config_problem);
  } catch (e) {
    $("setBody").innerHTML = `<div class="error">${esc(e.message)}</div>`;
    return;
  }
  if (!SET.writable) {
    notice("Настройки сейчас только для просмотра: у веб-интерфейса нет прав на запись config.yaml. "
      + "На сервере один раз выполните:<br><code>sudo bash /opt/ai-council/ai-council/deploy/web-control.sh install</code>", "warn");
  }
  loadModels();
  loadUpdates();
  renderSettings();
  setDirty();
}
window.openSettings = openSettings;

// раздел настроек по адресу; несохранённые изменения при переходе между разделами остаются
function settingsRoute(tab) {
  if (view !== "settings" || !SET.data) { openSettings(tab); return; }
  $("settings").classList.toggle("at-list", !tab);
  SET.query = ""; $("setSearch").value = "";
  SET.tab = SET_TABS[tab] ? tab : "members";
  renderSettings();
  if (window.matchMedia("(max-width: 899px)").matches) window.scrollTo({ top: 0 });
}
window.settingsRoute = settingsRoute;

async function loadModels() {
  try {
    const r = await api("/api/models?limit=2000");
    SET.models = r.available ? r.items : [];
    $("modelList").innerHTML = SET.models.map((m) => `<option value="${esc(m.id)}">${esc(m.date)}, $${m.prompt}/$${m.completion}</option>`).join("");
    if (SET.tab === "members") renderSettings();
  } catch { SET.models = SET.models || []; }
}

function modelInfo(id) {
  if (!SET.models || !SET.models.length) return "";
  const m = SET.models.find((x) => x.id === id);
  if (!m) return `<span class="bad-text">нет на OpenRouter</span>`;
  return `Вышла ${esc(m.date)}, $${m.prompt} / $${m.completion} за 1M токенов${m.image ? ", видит картинки" : ""}${m.audio ? ", понимает звук" : ""}`
    + `<div class="m-tags">${tagChips(m.tags)}<button type="button" class="link small" data-card="${esc(id)}">О модели…</button></div>`;
}

function tagChips(tags) {
  return (tags || []).map(([k, t]) => `<span class="badge ${k === "plain" ? "plain" : k}">${esc(t)}</span>`).join("");
}

// карточка модели: метки, для каких ролей подходит, ваша история, описание разработчика и пересказ по-русски
async function openModelCard(id) {
  let c;
  try { c = await api(`/api/models/card?model=${encodeURIComponent(id)}`); } catch (e) { toast(e.message); return; }
  const r = c.row || {};
  const k = (n) => (n == null ? "—" : n >= 1000 ? `${Math.round(n / 1000)} тыс.` : String(n));
  const h = c.history;
  const hist = h ? `<ul class="card-list"><li>заседаний: <b>${h.sessions}</b>${h.cost_per_session != null ? `, в среднем $${h.cost_per_session} за заседание` : ""}</li>
      ${h.proposals ? `<li>вариант модели победил: <b>${h.wins} из ${h.proposals}</b>${h.win_rate != null ? ` (${Math.round(h.win_rate * 100)}%)` : ""}${h.avg_score != null ? `, средняя оценка критиков ${h.avg_score}` : ""}</li>` : ""}
      ${h.by_mode && Object.keys(h.by_mode).length > 1 ? `<li>по режимам: ${Object.entries(h.by_mode).filter(([, b]) => b.proposals)
        .map(([m, b]) => `${({ debate: "обсуждение", quick: "быстрый", evaluate: "сравнение", research: "исследование", creative: "креатив" })[m] || m} — ${b.wins} из ${b.proposals}`).join("; ")}</li>` : ""}
      <li>сбоев: <b>${h.failures}</b>${h.reasoning_off ? `; рассуждения пришлось выключать в ${h.reasoning_off} заседаниях` : ""}</li></ul>`
    : '<p class="muted small">В ваших заседаниях эта модель ещё не участвовала.</p>';
  const html = !c.found ? `<p class="bad-text">${c.available ? "Такой модели сейчас нет в каталоге OpenRouter." : "Каталог OpenRouter недоступен."}</p>${hist}` : `
    <div class="m-tags">${tagChips(c.tags)}</div>
    <p class="muted small">${esc(r.date)}, $${r.prompt} вход / $${r.completion} выход за 1M токенов, контекст ${k(r.context)}${r.max_out ? `, ответ до ${k(r.max_out)}` : ""}</p>
    <h4>Для чего подходит в совете</h4><ul class="card-list">${(c.roles || []).map((x) => `<li>${esc(x)}</li>`).join("")}</ul>
    <p class="muted small">Подсказка по характеристикам модели, а не оценка её качества: качество лучше видно по вашей истории ниже.</p>
    <h4>В ваших заседаниях</h4>${hist}
    <h4>Описание разработчика</h4>
    <p id="cardDesc">${c.description_tr ? esc(c.description_tr) : c.description ? '<span class="muted small">Перевожу описание…</span>' : ""}</p>
    <div id="cardSummary">${c.summary ? `<p>${esc(c.summary)}</p><p class="muted small">Пересказ по описанию разработчика (сделан моделью).</p>` : ""}</div>
    ${c.description && !c.summary ? '<button type="button" class="btn small" id="cardSum">Кратко по-русски</button> <span class="muted small">доли цента, запоминается</span>' : ""}
    ${c.description ? `<details class="card-desc"><summary>Оригинальный текст разработчика</summary><p>${esc(c.description)}</p></details>` : '<p class="muted small">Описания в каталоге нет.</p>'}`;
  const done = ask({ title: id, html, ok: "Закрыть", cancel: null, wide: true });
  if (c.description && !c.description_tr) {
    api("/api/models/translate", { method: "POST", body: { ids: [id], full: true } }).then((t) => {
      const el = document.getElementById("cardDesc");
      if (!el) return;
      const tr = (t.translations || {})[id];
      el.innerHTML = tr ? esc(tr) : `<span class="muted small">${esc(t.unavailable || "перевод недоступен")} — оригинал ниже.</span>`;
    }).catch(() => { const el = document.getElementById("cardDesc"); if (el) el.innerHTML = '<span class="muted small">Перевод недоступен — оригинал ниже.</span>'; });
  }
  const btn = document.getElementById("cardSum");
  if (btn) btn.addEventListener("click", async () => {
    btn.disabled = true; btn.textContent = "Пересказываю…";
    try {
      const s = await api("/api/models/card/summary", { method: "POST", body: { model: id } });
      document.getElementById("cardSummary").innerHTML = `<p>${esc(s.summary)}</p><p class="muted small">Пересказ по описанию разработчика (сделан моделью).</p>`;
      btn.remove();
    } catch (e) { btn.disabled = false; btn.textContent = "Кратко по-русски"; toast(e.message); }
  });
  await done;
}

function sel(id, options, value, attrs = "") {
  return `<select id="${id}" ${attrs}>${options.map(([v, t]) => `<option value="${esc(v)}"${String(v) === String(value ?? "") ? " selected" : ""}>${esc(t)}</option>`).join("")}</select>`;
}

function renderSettings() {
  if (!SET_TABS[SET.tab]) SET.tab = "members";
  for (const b of $("setTabs").querySelectorAll("button")) {
    const on = !SET.query && b.dataset.tab === SET.tab;
    b.classList.toggle("active", on);
    if (on) b.setAttribute("aria-current", "page"); else b.removeAttribute("aria-current");
  }
  $("setBody").classList.toggle("searching", !!SET.query);
  // на телефоне раздел открывается вместо списка — заголовком его имя
  const alone = !SET.query && !$("settings").classList.contains("at-list") && window.matchMedia("(max-width: 899px)").matches;
  $("setTitle").textContent = alone ? SET_TAB_NAME[SET.tab] : "Настройки";
  const d = SET.data;
  if (!d) return;
  const ro = SET.writable ? "" : "disabled";
  const parts = [];
  for (const src of settingsSources()) {
  let html = "";
  if (src === "members") {
    const enabled = d.members.filter((m) => m.enabled).map((m) => [m.name, m.name]);
    const upd = d.models_update;
    html = `
      <h2>Участники</h2>
      <p class="muted small">Переключатель — садится ли модель за стол по умолчанию. Нажмите на строку, чтобы сменить модель или глубину рассуждений. Изменения действуют со следующего заседания.</p>
      <div class="set-models">${d.members.map((m, i) => {
        const open = SET.openModel === m.name;
        const role = [m.name === d.chair ? "председатель" : "", m.name === d.devil_advocate ? "возражает" : ""].filter(Boolean).join(", ");
        const about = [m.reasoning_effort ? `рассуждения: ${EFFORTS.find(([v]) => v === m.reasoning_effort)?.[1] || m.reasoning_effort}` : "",
          upd.enabled && upd.keep.includes(m.model) ? "закреплена" : ""].filter(Boolean).join(", ");
        return `<div class="set-model${m.enabled ? "" : " off"}${open ? " open" : ""}"${seatStyle(m.name)}>
          <div class="set-model-head">
            <button type="button" class="set-model-open" data-open-model="${esc(m.name)}" aria-expanded="${open}" aria-controls="smb${i}"><span class="plate"><b>${esc(m.name)}</b>${role ? `<small>${role}</small>` : ""}</span>
              <span class="sm-model">${esc((m.model || "модель не выбрана").split("/").pop())}${about ? `<small>${esc(about)}</small>` : ""}</span></button>
            <label class="switch small" title="Участвует в заседаниях"><input type="checkbox" data-mi="${i}" data-f="enabled" ${m.enabled ? "checked" : ""} ${ro} aria-label="${esc(m.name)} участвует в заседаниях"><span class="sw" aria-hidden="true"></span></label>
            <svg class="ic chev" aria-hidden="true"><use href="#i-down"/></svg>
          </div>
          <div class="set-model-body" id="smb${i}">
            ${m._new ? `<label class="field wide"><span>Имя участника</span><input type="text" data-mi="${i}" data-f="name" value="${esc(m.name)}" ${ro} maxlength="40"></label>` : ""}
            <div class="field wide"><label for="mdl${i}">Модель на OpenRouter</label><input type="text" id="mdl${i}" data-mi="${i}" data-f="model" value="${esc(m.model)}" list="modelList" ${ro} placeholder="начните вводить — появятся подсказки">
              <div class="muted small" data-info="${i}">${modelInfo(m.model)}</div></div>
            <label class="field"><span>Глубина рассуждений</span>${sel(`eff${i}`, EFFORTS, m.reasoning_effort || "", `data-mi="${i}" data-f="reasoning_effort" ${ro}`)}</label>
            <label class="field"><span>Лимит ответа, токенов</span><input type="number" min="500" max="128000" step="1000" data-mi="${i}" data-f="max_tokens" value="${m.max_tokens ?? ""}" placeholder="${d.max_tokens}" ${ro}>
              <small class="hint">вместе со скрытыми рассуждениями; пусто — общий. Для глубины «средняя» и «высокая» — 16 000–24 000</small></label>
            ${upd.enabled && m.model.includes("/") ? `<label class="switch wide"><input type="checkbox" data-keep="${i}" ${upd.keep.includes(m.model) ? "checked" : ""} ${ro}><span class="sw" aria-hidden="true"></span>
              <span><b>Закрепить эту модель</b><small>Программа не будет сама менять её на новую версию.</small></span></label>` : ""}
            <div class="wide row-actions">${SET.writable && m.model.includes("/") ? `<button type="button" class="btn small" data-family="${i}">Выбрать другую модель</button>` : ""}
              <button type="button" class="btn small danger" data-del="${i}" ${ro}>Удалить участника</button></div>
          </div></div>`;
      }).join("")}</div>
      <button type="button" class="btn" id="addMember" ${ro}><svg class="ic" aria-hidden="true"><use href="#i-plus"/></svg>Добавить участника</button>
      <h2>Обновление моделей</h2>
      <label class="switch"><input type="checkbox" id="uEnabled" ${upd.enabled ? "checked" : ""} ${ro}><span class="sw" aria-hidden="true"></span>
        <span><b>Ставить новые версии автоматически</b><small>При каждом запуске программа загружает свежий список OpenRouter и меняет модель на новую версию той же линейки: Sonnet на Sonnet, Pro на Pro. Так же обновляются модели для поиска, проверки фактов и голоса.</small></span></label>
      <div class="row2"><label class="field"><span>Спросить, если новая версия дороже</span><input type="number" id="uRatio" min="0" max="100" step="0.1" value="${upd.max_price_ratio}" ${ro}><small class="hint">больше чем во столько раз; 0 — ставить при любой цене</small></label></div>
      <div id="modelUpdates" aria-live="polite"></div>
      <h2>Председатель и правила</h2>
      <div class="row2">
        <label class="field"><span>Председатель</span>${sel("sChair", enabled, d.chair, ro)}</label>
        <label class="field"><span>Кто возражает (адвокат дьявола)</span>${sel("sDevil", [["", "никто"], ...enabled], d.devil_advocate || "", ro)}</label>
      </div>
      <div id="sDevilWarn" class="set-notice warn small" role="status" ${d.devil_advocate && d.devil_advocate === d.chair ? "" : "hidden"}>${DEVIL_WARN}</div>
      <label class="switch"><input type="checkbox" id="sChairProposes" ${d.chair_proposes ? "checked" : ""} ${ro}><span class="sw" aria-hidden="true"></span>
        <span><b>Председатель тоже предлагает решение</b><small>По умолчанию он только ставит задачу, голосует и пишет итог.</small></span></label>
      <label class="switch"><input type="checkbox" id="sChairFollows" ${d.chair_follows_vote ? "checked" : ""} ${ro}><span class="sw" aria-hidden="true"></span>
        <span><b>Председатель следует голосованию</b><small>Другой вариант — только при опровергнутых фактах, серьёзном риске или если лидер не отвечает на вопрос.</small></span></label>
      <label class="switch"><input type="checkbox" id="sCondRules" ${d.condition_rules !== false ? "checked" : ""} ${ro}><span class="sw" aria-hidden="true"></span>
        <span><b>Обязательные условия влияют на выбор</b><small>Вариант с установленным нарушением не может стать решением; если нарушают все — «подходящих нет»; исходная версия автора, сменившего подход, тоже идёт в голосование; в таблице «Отбора» первым не ставится объект с нарушенным условием. Выключите, чтобы выбирать только по голосам и баллам: нарушения будут показаны для сведения, в итоге и отчёте — пометка.</small></span></label>`;
  } else if (src === "session") {
    html = `
      <p class="muted small">Значения по умолчанию для новых заседаний (в форме вопроса их можно поменять для отдельного заседания).</p>
      <div class="row2">
        <label class="field"><span>Режим по умолчанию</span>${sel("sMode", MODES, d.mode, ro)}</label>
        <label class="field"><span>Раундов критики</span><input type="number" id="sRounds" min="0" max="5" value="${d.debate_rounds}" ${ro}><small class="hint">0 — без критики и доработки: варианты сразу идут в голосование</small></label>
        <label class="field"><span>Лимит заседания, $</span><input type="number" id="sBudget" min="0.01" max="1000" step="any" value="${d.max_cost_usd}" ${ro}></label>
        <label class="field"><span>Кворум</span><input type="number" id="sQuorum" min="1" value="${d.min_quorum}" ${ro}><small class="hint">минимум вариантов, чтобы продолжить; при 4+ авторах в обсуждении и исследовании — не меньше «Кворума при 4+ авторах» (сейчас ${esc(String(d.quorum_large ?? 3))}, «Тонкая настройка»)</small></label>
        <label class="field"><span>Глубина рассуждений</span>${sel("sEffort", EFFORTS.slice(1), d.reasoning_effort, ro)}<small class="hint">для «думающих» моделей</small></label>
        <label class="field"><span>Лимит длины ответа, токенов</span><input type="number" id="sMaxTokens" min="500" step="500" value="${d.max_tokens}" ${ro}><small class="hint">платится только написанное; при меньшем пределе длинные ответы дописываются продолжениями, и каждое заново читает весь вход — рекомендуем 16000</small></label>
        <label class="field"><span>Температура</span><input type="number" id="sTemp" min="0" max="2" step="0.1" value="${d.temperature}" ${ro}><small class="hint">0 — строже, 1 — креативнее</small></label>
        <label class="field"><span>Язык ответов</span><input type="text" id="sLang" value="${esc(d.language)}" ${ro}><small class="hint">по-английски: Russian, English…</small></label>
      </div>
      <h2>Экономия</h2>
      <label class="switch"><input type="checkbox" id="sCompact" ${d.compact_proposals ? "checked" : ""} ${ro}><span class="sw" aria-hidden="true"></span>
        <span><b>Компактные варианты по умолчанию</b><small>Участники пишут суть сжато, полный ответ — только председатель. Примерно в 2–3 раза дешевле; в «Параметрах» вопроса можно поменять для отдельного заседания.</small></span></label>
      <label class="field" style="max-width:20rem;margin-top:.6rem"><span>Длина компактного варианта, слов</span>
        <input type="number" id="sCompactWords" min="150" max="5000" step="50" value="${d.compact_words}" ${ro}></label>
      <h2>Надёжность и пределы</h2>
      <p class="muted small">Значения по умолчанию — по рекомендациям аудита совета. Менять стоит, если видно, что мешают.</p>
      ${[["quick_keep", "Идеи проигравших в «Быстром ответе»", "голосующие называют ценное из вариантов не на первом месте — его не теряем"],
         ["evaluate_allow_none", "«Ни один вариант не подходит» в «Выборе из вариантов»", "председатель может честно сказать, что все варианты непригодны, с причиной и цитатой"],
         ["chair_critiques", "Председатель участвует в критике", "эксперимент пилота: выключите — дешевле, но у каждой пары вариантов меньше оценок"],
         ["chair_votes", "Председатель голосует", "эксперимент пилота: выключите — дешевле, но меньше бюллетеней"],
         ["web_tools", "Поиск через инструмент OpenRouter", "новый способ поиска (web_search); выключите, только если поиск у участников перестал работать — вернётся прежний плагин"],
         ["json_mode", "Строгий JSON в ответах", "модели, которые умеют, отвечают строго JSON — меньше платных повторов из-за сломанного формата; кто не умеет — без этого"],
         ["key_reserve", "Общий учёт лимита ключа", "сайт и бот вместе следят за остатком лимита OpenRouter: пауза до того, как ключ откажет посреди этапа"],
         ["budget_reserve", "Резерв бюджета на запросы", "новый запрос не уходит, если с ним и уже отправленными бюджет будет превышен — цена каждого запроса оценивается по каталогу; пауза — чуть раньше, но без перерасхода"]].map(([k, t, h]) =>
        `<label class="switch"><input type="checkbox" data-kb="${k}" ${d[k] ? "checked" : ""} ${ro}><span class="sw" aria-hidden="true"></span><span><b>${t}</b><small>${h}</small></span></label>`).join("")}
      <div class="row2" style="margin-top:.6rem">
        ${[["judge_temperature", "Температура оценок и итога", "0", "2", "0.1", "постановка, критика, голосование, итог; пусто — как у авторов"],
           ["verdict_max_tokens", "Предел ответа председателя на итоге, токенов", "0", "64000", "1000", "длинный итог одним ответом, без склеек; 0 — общий предел"],
           ["framing_max_tokens", "Потолок ответа на постановке задачи, токенов", "0", "128000", "1000", "только понижает общий предел; 0 — без потолка"],
           ["critique_max_tokens", "Потолок ответа критики, токенов", "0", "128000", "1000", "OpenRouter откладывает на балансе деньги под весь предел — меньше потолок, меньше ожиданий «баланс зарезервирован»; упёрся — дописывается"],
           ["vote_max_tokens", "Потолок ответа голосования, токенов", "0", "128000", "1000", "бюллетень обычно ~3 000 токенов"],
           ["max_requirements", "Обязательных требований из запроса, до", "1", "40", "1", "длинные ТЗ бывают с 10+ требованиями"],
           ["quorum_large", "Кворум при 4+ авторах", "2", "10", "1", "в обсуждении и исследовании; при двух вариантах выбор по сути делает председатель"],
           ["max_concurrency", "Запросов к моделям одновременно", "1", "16", "1", "меньше — меньше перерасход у границы бюджета, но дольше"],
           ["reserve_output_share", "Резерв: доля предела ответа", "0.1", "1", "0.1", "сколько от предела ответа модели закладывать в резерв; 1 — худший случай"],
           ["reports_memory_mb", "Память для сборки отчётов, МБ", "0", "16000", "50", "реально занятая память; превысит — сборка остановится с ошибкой, сайт работает; 0 — без предела"]].map(([k, t, mn, mx, st, h]) =>
          `<label class="field"><span>${t}</span><input type="number" data-k="${k}" min="${mn}" max="${mx}" step="${st}" value="${d[k] ?? ""}" ${ro}><small class="hint">${h}</small></label>`).join("")}
      </div>
      <label class="field" style="max-width:360px"><span>Поисковик у авторов</span>
        <select id="sEngine" ${ro}>${[["exa", "Exa через OpenRouter — с лимитом (рекомендуем)"], ["auto", "встроенный поиск провайдера, где есть"], ["parallel", "Parallel"], ["perplexity", "Perplexity Search"]]
          .map(([v, t]) => `<option value="${v}" ${(d.search_engine ?? "exa") === v ? "selected" : ""}>${t}</option>`).join("")}</select>
        <small class="hint">Exa соблюдает лимит: не больше 3 поисков по 5 результатов за запрос. Встроенный поиск OpenAI и Google лимитов не знает — автор может прочитать миллионы токенов (12.11: $1,14 за один запрос)</small></label>
      <div class="row2">
        <div class="field"><label for="sSearchUses">Поисков у автора за запрос</label>
          <label class="switch-row"><input type="checkbox" data-kb="search_unlimited" ${d.search_unlimited ? "checked" : ""} ${ro}><span>без ограничения — сколько сочтёт нужным</span></label>
          <input type="number" id="sSearchUses" data-k="search_uses" min="1" max="10" step="1" value="${d.search_uses ?? 3}" ${ro}><small class="hint">3 — обычный вопрос; 6–10 — широкий скрининг (20–30 компаний). «Без ограничения» — модель ищет, пока не сочтёт достаточным: полнее, но дольше и дороже (каждый поиск заново читает весь запрос; на одну попытку — до 18 минут). Председатель при итоге всё равно ищет не больше этого числа раз</small></div>
        <label class="field"><span>Результатов в каждом поиске</span><input type="number" data-k="search_results" min="1" max="10" step="1" value="${d.search_results ?? 5}" ${ro}><small class="hint">страниц на один поиск; всего за запрос — поисков × результатов</small></label>
      </div>
      <label class="field" style="max-width:360px"><span>Поставщик модели в OpenRouter</span>
        <select id="sProvSort" ${ro}>${[["throughput", "самый быстрый (рекомендуем)"], ["price", "самый дешёвый"], ["latency", "быстрее начинает отвечать"], ["", "как решит OpenRouter"]]
          .map(([v, t]) => `<option value="${v}" ${(d.provider_sort ?? "throughput") === v ? "selected" : ""}>${t}</option>`).join("")}</select>
        <small class="hint">одну и ту же модель обслуживают разные серверы; скорость у них различается в разы, ответ — тот же. Завис один — следующая попытка идёт к другому</small></label>
      <label class="switch-row"><input type="checkbox" data-kb="cheap_open_models" ${d.cheap_open_models ?? true ? "checked" : ""} ${ro}><span>сначала самый дешёвый поставщик, а если долго не начинает отвечать — самый быстрый</span></label>
      <label class="field" style="max-width:360px"><span>Ждать начала ответа от дешёвого поставщика, с</span><input type="number" data-k="cheap_wait_s" min="10" max="600" step="5" value="${d.cheap_wait_s ?? 45}" ${ro}><small class="hint">с поиском в интернете — втрое дольше; у моделей OpenAI (не показывают рассуждения) не ограничивается. Модель та же, ответы те же; у открытых моделей (Kimi, GLM, DeepSeek…) — только полноточные версии. Выключено — всегда поставщик из списка выше</small></label>
      <label class="field" style="max-width:360px"><span>Глубина рассуждений на голосовании</span>
        <select id="sVoteReason" ${ro}>${[["", "как у участника"], ["low", "низкая — дешевле (рекомендуем)"], ["medium", "средняя"], ["high", "высокая"]]
          .map(([v, t]) => `<option value="${v}" ${(d.vote_reasoning ?? "low") === v ? "selected" : ""}>${t}</option>`).join("")}</select>
        <small class="hint">голосование — ранжирование готовых вариантов; глубокие скрытые рассуждения здесь дороги и почти не нужны</small></label>
      <div class="row2">
        ${[["sCritReason", "critique_reasoning", "Глубина рассуждений на критике (потолок)"], ["sRevReason", "revision_reasoning", "Глубина рассуждений на доработке (потолок)"]].map(([id, k, t]) => `
        <label class="field"><span>${t}</span>
          <select id="${id}" ${ro}>${[["", "как у участника"], ["low", "низкая"], ["medium", "средняя — дешевле, без потери (рекомендуем)"], ["high", "высокая"]]
            .map(([v, n]) => `<option value="${v}" ${(d[k] ?? "medium") === v ? "selected" : ""}>${n}</option>`).join("")}</select>
          <small class="hint">только понижает: у участника ниже — так и останется. Полная глубина — у вариантов и итога</small></label>`).join("")}
      </div>
      <h2>Журнал программы</h2>
      <div class="row2">
        <label class="field"><span>Подробность</span>
          <select id="sLogLevel" ${ro}>${[["debug", "максимально подробно (каждый запрос к модели и действие)"], ["info", "главное"], ["warning", "только сбои"]]
            .map(([v, t]) => `<option value="${v}" ${(d.log_level ?? "debug") === v ? "selected" : ""}>${t}</option>`).join("")}</select>
          <small class="hint">runs/logs/web.log; скачать — «Программа → Скачать журналы программы». Уровень меняется сразу. Ключи и токены в журнал не попадают</small></label>
        <label class="field"><span>Размер файла журнала, МБ</span><input type="number" data-k="log_file_mb" min="1" max="200" step="1" value="${d.log_file_mb ?? 10}" ${ro}></label>
        <label class="field"><span>Сколько файлов хранить</span><input type="number" data-k="log_files" min="2" max="50" step="1" value="${d.log_files ?? 10}" ${ro}><small class="hint">старые удаляются сами; новый размер — после перезапуска</small></label>
      </div>
      <p class="muted small" id="reportPeaks"></p>`;
    loadReportPeaks();
  } else if (src === "facts") {
    const fc = d.fact_check;
    html = `
      <h2>Проверка фактов</h2>
      <p class="muted small">После голосования модель с поиском в интернете проверяет ключевые факты лидеров; председатель учитывает результат.</p>
      <label class="switch"><input type="checkbox" id="fEnabled" ${fc.enabled ? "checked" : ""} ${ro}><span class="sw" aria-hidden="true"></span><span><b>Включена по умолчанию</b></span></label>
      <div class="row2" style="margin-top:.6rem">
        <label class="field"><span>Модель с поиском</span><input type="text" id="fModel" list="modelList" value="${esc(fc.model)}" ${ro}>
          <div class="muted small">${modelInfo(fc.model)}</div></label>
        <label class="field"><span>Сколько лидеров проверять</span><input type="number" id="fTop" min="1" max="5" value="${fc.top}" ${ro}></label>
        <label class="field"><span>Утверждений на вариант</span><input type="number" id="fClaims" min="1" max="10" value="${fc.max_claims}" ${ro}></label>
        <label class="field"><span>Ссылок автора открывает программа</span><input type="number" id="fLeads" min="0" max="5" value="${fc.read_leads === false ? 0 : (fc.lead_pages ?? 2)}" ${ro}><small class="hint">программа сама скачивает страницы, на которые сослался автор утверждения, и даёт модели проверки нужные отрывки — поиск модели часто не находит сайты компаний на турецком, китайском и других языках. Бесплатно, до пары минут; 0 — не открывать</small></label>
        <label class="field"><span>Страниц читать целиком</span><input type="number" id="fFetch" min="0" max="10" value="${fc.fetch_pages ?? 3}" ${ro}><small class="hint">модель проверки открывает страницу, а не довольствуется фрагментом выдачи (около $0,01 за страницу); 0 — не читать</small></label>
      </div>
      <div class="row2" style="margin-top:.4rem"><button type="button" class="btn" id="searchTest">Проверить поиск</button>
        <span class="muted small" id="searchTestOut">Один короткий запрос к модели с поиском (обычно меньше цента): работает ли поиск, сколько стоит и возвращает ли он ссылки.</span></div>
      <h2>Режим «Исследование»</h2>
      <p class="muted small">Каждую часть можно выключить, чтобы на пилоте сравнить, что помогает.</p>
      ${[["rLenses", "lenses", "Углы зрения авторов", "у каждого автора своя линза: рынок, технология, экономика, скептик"],
         ["rArb", "arbitration", "Арбитраж доказательств", "после критики модель с поиском проверяет утверждения всех вариантов"],
         ["rDigest", "revision_digest", "Доработка по выжимкам", "авторы видят реестр источников и тезисы чужих вариантов, а не их полные тексты"],
         ["rRevSearch", "revision_search", "Поиск и на доработке", "авторы с поиском ищут и при доработке; дорого — каждый поиск заново читает весь контекст (чужие варианты, критику, реестр). Выключено: доработка по реестру проверенных источников"],
         ["rSection", "section_vote", "Голосование по подвопросам", "участники выбирают лучший вариант для каждого подвопроса"],
         ["rShorten", "shorten_long", "Сокращать слишком длинные варианты", "вариант намного длиннее заданного возвращается автору на сокращение (по умолчанию; можно поменять для отдельного вопроса)"],
         ["rDedupe", "dedupe_claims", "Объединять одинаковые утверждения", "одно и то же утверждение разных авторов проверяется поиском один раз"],
         ["rDefer", "defer_private", "Непубличное — сразу в «неизвестно»", "права, внутренние цены и «нигде нет» поиском не решить: не тратим на них проверки, пишем, где узнать"],
         ["rCover", "coverage_first", "Сначала покрыть подвопросы", "на проверку — по утверждению на каждый подвопрос, потом по автору, потом самые важные"],
         ["rVoteLedger", "vote_ledger", "Голосующие видят реестр источников", "что подтверждено, а что «из памяти» — при выборе лучшего варианта"],
         ["rCard", "decision_card", "Карточка решения", "председатель пишет решение на одну страницу — оно первым в итоге"],
         ["rMark", "mark_unconfirmed", "Помечать неподтверждённое в тексте итога", "если «известно» без источника перенесено в «неизвестно» — предупреждение в начале итога, пометка на месте и полный список"],
         ["rClaimIds", "require_claim_ids", "«Известно» — только с проверенным утверждением", "каждый пункт называет утверждения реестра, на которые опирается; без них — в «неизвестно»"],
         ["rNums", "known_numbers_check", "Не расширять проверенное", "в «известно» нет чисел, которых нет в проверенном утверждении; иначе — в «неизвестно» с причиной"],
         ["rDecisive", "check_decisive_private", "Решающее «непубличное» — проверять", "автор мог ошибиться с меткой: правообладатель и регистрация часто публичны — один публичный поиск"],
         ["rSemantic", "semantic_audit", "Теневая сверка смысла «известно»", "одна модель без поиска проверяет, следует ли каждый пункт из своей опоры; только показывается, статус не меняет (центы)"],
         ["rQuote", "quote_check", "Искать цитату на странице", "поиск приводит дословную фразу источника, программа находит её на самой странице; для важного утверждения не нашлась — не засчитано (бесплатно)"],
         ["rLinks", "link_check", "Проверять ссылки", "открыть каждую ссылку реестра: мёртвая ничего не подтверждает"],
         ["rObjects", "object_coverage", "Обязательный охват объектов задания", "если в задании список объектов (компании, продукты): автор без фактов о каком-то из них получает вариант назад, а на проверку сначала идут факты о каждом объекте. Без списка ничего не делает"],
         ["rPatches", "revision_patches", "Доработка правками", "автор присылает только изменённые блоки своего варианта, программа собирает новую версию — доработка в разы дешевле, текст и утверждения те же; сменивший подход автор может прислать вариант целиком"],
         ["rVoteDigest", "vote_digest", "Голосование по выжимке", "голосующие видят главный вывод, утверждения, таблицы, риски и правки, а не полные тексты (их читают критики и председатель) — голосование в 3–5 раз дешевле"],
         ["rAutoSplit", "auto_split", "Председатель разбивает большой список на серию", "объектов больше, чем «объектов в части», — председатель группирует их по смыслу, части идут друг за другом с теми же настройками (по 2 одновременно), потом совет сводит их в один отчёт. Каждая часть получает полное задание без сокращений"]].map(([id, k, t, h]) =>
        `<label class="switch"><input type="checkbox" id="${id}" data-r="${k}" ${d.research[k] ? "checked" : ""} ${ro}><span class="sw" aria-hidden="true"></span><span><b>${t}</b><small>${h}</small></span></label>`).join("")}
      <div class="row2" style="margin-top:.6rem">
        <label class="field"><span>Поисковых заданий (подтвердить / опровергнуть)</span><input type="number" id="rMissions" data-rn="missions" min="1" max="2" value="${d.research.missions}" ${ro}></label>
        <label class="field"><span>Фактов на объект</span><input type="number" data-rn="facts_per_object" min="1" max="5" value="${d.research.facts_per_object ?? 1}" ${ro}><small class="hint">при охвате объектов: сколько разных фактов о каждом объекте проверять в первую очередь; «Каталог» считает проверки как объекты × это число</small></label>
        <label class="field"><span>Доля поиска параллельно с критикой</span><input type="number" data-rn="early_search_share" min="0" max="1" step="0.1" value="${d.research.early_search_share ?? 0.7}" ${ro}><small class="hint">столько проверок (факты об объектах, по подвопросам) уходят в поиск сразу после вариантов, пока идёт критика; остальное — после неё (что выделили критики). 0 — весь поиск после критики</small></label>
        <label class="field"><span>Авторов сводки серии</span><input type="number" data-rn="summary_authors" min="0" max="10" value="${d.research.summary_authors ?? 2}" ${ro}><small class="hint">варианты сводки пишут председатель и лучшие по частям; критикует и голосует весь совет. 0 — пишут все (дороже в 2–3 раза)</small></label>
        <label class="field"><span>Поиск председателя на итоге</span>
          <select data-rs="chair_search" ${ro}>${[["gaps", "только при пробелах в реестре (рекомендуем)"], ["always", "всегда"], ["never", "никогда"]].map(([v, t]) => `<option value="${v}" ${(d.research.chair_search ?? "gaps") === v ? "selected" : ""}>${t}</option>`).join("")}</select>
          <small class="hint">если у председателя включён поиск: «при пробелах» — когда остались невыясненные важные утверждения или объекты без проверенных фактов; иначе итог пишется по реестру без поиска (итог с поиском читает в разы больше)</small></label>
        <label class="field"><span>Объектов в одной части серии</span><input type="number" data-rn="objects_per_part" min="3" max="40" value="${d.research.objects_per_part ?? 10}" ${ro}><small class="hint">больше — председатель разбивает задание на части (если включено выше)</small></label>
        <label class="field"><span>Утверждений на проверку</span><input type="number" id="rClaims" data-rn="arbitration_claims" min="3" max="100" value="${d.research.arbitration_claims}" ${ro}></label>
        <label class="field"><span>Авторов с поиском по умолчанию (исследование)</span><input type="number" id="rScouts" data-rn="fresh_scouts" min="0" max="2" value="${d.research.fresh_scouts}" ${ro}>
          <div class="muted small">начальное значение «Свежих данных» на экране вопроса в исследовании — вместе с участниками, у которых поиск включён в «Моделях»; для вопроса меняется там. 0 — независимо и дешевле</div></label>
        <label class="field"><span>Длина варианта, слов</span><input type="number" id="rWords" data-rn="max_words" min="0" max="5000" step="100" value="${d.research.max_words}" ${ro}><small class="hint">0 — без ограничения длины (или от 300)</small>
          <div class="muted small">по умолчанию; в «Параметрах» вопроса можно поменять для отдельного исследования</div></label>
        <label class="field"><span>«Слишком длинный» — во сколько раз длиннее</span><input type="number" id="rFactor" data-rn="long_factor" min="1.2" max="5" step="0.1" value="${d.research.long_factor}" ${ro}></label>
        <label class="field"><span>«Не удалось проверить» — второй поиск, до</span><input type="number" data-rn="recheck_unclear" min="0" max="15" value="${d.research.recheck_unclear}" ${ro}>
          <div class="muted small">утверждений; ищутся другими запросами; 0 — без второго поиска</div></label>
        <label class="field"><span>Новые утверждения после доработки — проверить, до</span><input type="number" data-rn="post_revision_claims" min="0" max="10" value="${d.research.post_revision_claims}" ${ro}></label>
        <label class="field"><span>Фрагмент страницы — не подтверждение</span>
          <select data-rs="snippet_rule" ${ro}>${[["critical", "для спорных и быстро меняющихся"], ["all", "для всех утверждений"], ["off", "не применять"]].map(([v, t]) => `<option value="${v}" ${d.research.snippet_rule === v ? "selected" : ""}>${t}</option>`).join("")}</select></label>
        <label class="field"><span>Утверждений в варианте, до</span><input type="number" data-rn="max_claims" min="3" max="80" value="${d.research.max_claims}" ${ro}></label>
        <label class="field"><span>Строк таблиц в выжимке для доработки</span><input type="number" data-rn="digest_table_rows" min="0" max="40" value="${d.research.digest_table_rows}" ${ro}><small class="hint">таблица чужого варианта идёт в выжимку целиком, до 40 строк; 0 — без таблиц</small></label>
        <label class="field"><span>Предел ответа автора: токенов на слово</span><input type="number" data-rn="author_tokens_per_word" min="0" max="20" step="0.5" value="${d.research.author_tokens_per_word}" ${ro}>
          <div class="muted small">× длина варианта; 0 — общий предел</div></label>
        <label class="field"><span>…и не меньше, токенов (и не меньше общего лимита ответа)</span><input type="number" data-rn="author_min_tokens" min="1000" max="64000" step="500" value="${d.research.author_min_tokens}" ${ro}>
          <div class="muted small">думающим моделям нужно место на скрытые рассуждения</div></label>
      </div>
      <h2>Страницы, PDF и сканы</h2>
      <p class="muted small">Как программа читает страницы и файлы: ссылки авторов в «Исследовании», источники «Отбора», вложения и ответы заводов. Распознавание и браузер нужны процессору и памяти — на сервере от 4 ядер и 8 ГБ держите включёнными.</p>
      ${(() => { const F = d.fetch || {}; const v = (k, def) => (F[k] ?? def); return `
      <label class="switch"><input type="checkbox" data-fb="ocr" ${v("ocr", true) ? "checked" : ""} ${ro}><span class="sw" aria-hidden="true"></span><span><b>Распознавать сканы</b><small>PDF без текстового слоя и картинки (сертификаты, лицензии, страницы отчётов) — по-китайски, по-английски и по-русски</small></span></label>
      <label class="switch"><input type="checkbox" data-fb="browser" ${v("browser", true) ? "checked" : ""} ${ro}><span class="sw" aria-hidden="true"></span><span><b>Браузер для «трудных» страниц</b><small>сайты на JavaScript и с защитой от программ: открываются в браузере, только если обычное скачивание не дало текста</small></span></label>
      <div class="row2">
        <label class="field"><span>Страниц PDF читать, до</span><input type="number" data-fn="pdf_pages" min="10" max="2000" value="${v("pdf_pages", 300)}" ${ro}><small class="hint">годовые отчёты — сотни страниц; мощности часто на 60–150-й</small></label>
        <label class="field"><span>Размер PDF, до МБ</span><input type="number" data-fn="pdf_mb" min="2" max="200" value="${v("pdf_mb", 40)}" ${ro}></label>
        <label class="field"><span>Страниц скана распознавать, до</span><input type="number" data-fn="ocr_pages" min="1" max="300" value="${v("ocr_pages", 20)}" ${ro}><small class="hint">страница — несколько секунд процессора</small></label>
        <label class="field"><span>Страниц распознавать одновременно</span><input type="number" data-fn="ocr_parallel" min="1" max="16" value="${v("ocr_parallel", 4)}" ${ro}><small class="hint">не больше числа ядер сервера</small></label>
        <label class="field"><span>Языки распознавания</span><input type="text" data-ft="ocr_langs" value="${esc(v("ocr_langs", "auto"))}" ${ro}><small class="hint">auto — программа сама определяет письменность (иероглифы, кириллица, латиница, японская, корейская, арабская…); или коды Tesseract через «+»: chi_sim+eng+rus</small></label>
        <label class="field"><span>Вкладок браузера одновременно</span><input type="number" data-fn="browser_pages" min="1" max="10" value="${v("browser_pages", 3)}" ${ro}><small class="hint">≈300–500 МБ памяти каждая</small></label>
        <label class="field"><span>Ждать страницу в браузере, с</span><input type="number" data-fn="browser_timeout" min="10" max="180" value="${v("browser_timeout", 45)}" ${ro}></label>
        <label class="field"><span>Одна ссылка с распознаванием — не дольше, с</span><input type="number" data-fn="link_deadline" min="10" max="600" value="${v("link_deadline", 120)}" ${ro}></label>
        <label class="field"><span>Все ссылки этапа — не дольше, с</span><input type="number" data-fn="total_deadline" min="30" max="1800" value="${v("total_deadline", 420)}" ${ro}></label>
      </div>`; })()}
      <h2>Отбор</h2>
      <p class="muted small">Режим «Отбор»: широкий поиск кандидатов и короткое досье на каждого из интернета — «подходят / под вопросом / не подходят». Лучших из списка выбирает совет: кнопка «Обсудить финалистов советом» запускает «Подробное обсуждение». Прежний путь — таблица «объекты × признаки» с цитатами и ранг по весам — включается ниже.</p>
      ${(() => { const S = d.selection || {}; const v = (k, def) => (S[k] ?? def); return `
      <div class="row2">
        <label class="field"><span>Как проверять найденных</span>
          <select data-ss="method" ${ro}>${[["dossier", "досье на каждого поиском, лучших выбирает совет"], ["table", "таблица признаков с цитатами и ранг (прежний путь)"]].map(([x, t]) => `<option value="${x}" ${v("method", "dossier") === x ? "selected" : ""}>${t}</option>`).join("")}</select>
          <small class="hint">досье: один поиск на компанию — сайт, что делает, подходит ли и почему, ссылки (≈ 1,5 цента за компанию с Sonar Pro)</small></label>
        <label class="field"><span>Кто собирает досье (пусто — модель поиска)</span><input type="text" list="modelList" data-st="dossier_model" value="${esc(v("dossier_model", ""))}" ${ro}></label>
        <label class="field"><span>Компаний в одном запросе досье</span><input type="number" data-sn="dossier_batch" min="1" max="8" value="${v("dossier_batch", 4)}" ${ro}><small class="hint">поиск по каждой отдельно; больше — дешевле, но короче досье</small></label>
        <label class="field"><span>С чего начинать по умолчанию</span>
          <select data-ss="start" ${ro}>${[["auto", "сам: есть список — проверить, нет — найти"], ["find", "найти с нуля"], ["check", "проверить список из задания"], ["extend", "список + найти недостающих"]].map(([x, t]) => `<option value="${x}" ${v("start", "auto") === x ? "selected" : ""}>${t}</option>`).join("")}</select></label>
        <label class="field"><span>Признаков в таблице, до</span><input type="number" data-sn="max_attributes" min="3" max="20" value="${v("max_attributes", 12)}" ${ro}></label>
        <label class="field"><span>Направлений поиска кандидатов</span><input type="number" data-sn="angles" min="2" max="10" value="${v("angles", 8)}" ${ro}><small class="hint">выставки, биржевые отчёты, реестры, рейтинги, поиск на языке страны…</small></label>
        <label class="field"><span>Кто ищет кандидатов</span>
          <select data-ss="discover_by" ${ro}>${[["scouts", "разведчики: поисковики разных компаний через их младшие модели"], ["all", "модели совета (дороже)"], ["search", "только модель поиска (дешевле всего)"]].map(([x, t]) => `<option value="${x}" ${v("discover_by", "scouts") === x ? "selected" : ""}>${t}</option>`).join("")}</select>
          <small class="hint">разведчики: Perplexity (Sonar и Sonar Pro), Google, OpenAI, Anthropic и xAI со своим поиском — каждый по всем направлениям; у поисковиков разные «слепые зоны», а читают найденное младшие модели — в разы дешевле</small></label>
        <label class="field"><span>Свои разведчики (через запятую; пусто — подобрать самые новые младшие модели)</span><input type="text" data-sl="scouts" value="${esc((v("scouts", []) || []).join(", "))}" placeholder="например: google/…-flash, openai/…-mini" ${ro}></label>
        <label class="field"><span>Моделей совета на одно направление (если ищут модели совета)</span><input type="number" data-sn="discover_models" min="0" max="10" value="${v("discover_models", 2)}" ${ro}><small class="hint">по очереди, плюс модель поиска всегда; 0 — все модели по всем направлениям (в разы дороже)</small></label>
        <label class="field"><span>Поисков в одном запросе (все поисковые этапы «Отбора»)</span><input type="number" data-sn="search_uses" min="1" max="10" value="${v("search_uses", 3)}" ${ro}><small class="hint">свой предел, не из общих настроек: каждая найденная страница идёт модели на вход</small></label>
        <label class="field"><span>Результатов на поиск</span><input type="number" data-sn="search_results" min="1" max="10" value="${v("search_results", 8)}" ${ro}></label>
        <label class="field"><span>Рассуждения при поиске и отсеве</span>
          <select data-ss="search_reasoning" ${ro}>${[["low", "короткие (дешевле, хватает для списка)"], ["medium", "средние"], ["high", "глубокие"], ["default", "как у модели в настройках"]].map(([x, t]) => `<option value="${x}" ${v("search_reasoning", "low") === x ? "selected" : ""}>${t}</option>`).join("")}</select></label>
        <label class="field"><span>Поиск моделей совета при поиске кандидатов</span>
          <select data-ss="discover_engine" ${ro}>${[["native", "свой поисковик модели (где есть)"], ["exa", "у всех поиск OpenRouter (дешевле)"]].map(([x, t]) => `<option value="${x}" ${v("discover_engine", "native") === x ? "selected" : ""}>${t}</option>`).join("")}</select></label>
        <label class="field"><span>Готовых списков компаний, до</span><input type="number" data-sn="lists" min="0" max="20" value="${v("lists", 6)}" ${ro}><small class="hint">участники выставок, реестры, ассоциации, рейтинги: программа скачивает список целиком, дешёвая модель выписывает всех подходящих; 0 — не искать</small></label>
        <label class="field"><span>Знаков одного списка читать, до</span><input type="number" data-sn="list_chars" min="10000" max="1000000" step="10000" value="${v("list_chars", 150000)}" ${ro}></label>
        <label class="field"><span>Кандидатов на направление, до</span><input type="number" data-sn="per_angle" min="5" max="60" value="${v("per_angle", 25)}" ${ro}></label>
        <label class="field"><span>Кругов поиска, до</span><input type="number" data-sn="rounds" min="1" max="3" value="${v("rounds", 2)}" ${ro}><small class="hint">ещё круг с новыми направлениями, если список по оценке полон меньше чем на долю ниже</small></label>
        <label class="field"><span>Полнота списка, достаточная</span><input type="number" data-sn="saturation" min="0.3" max="1" step="0.05" value="${v("saturation", 0.75)}" ${ro}></label>
        <label class="field"><span>Кандидатов всего, до</span><input type="number" data-sn="max_candidates" min="10" max="2000" value="${v("max_candidates", 300) || 300}" ${ro}><small class="hint">больше — каждому обязательному поиску задания хотя бы одно место, остальные — по силе подтверждения; сколько не вошло, видно в ходе заседания и в охвате итога</small></label>
        <label class="field"><span>Отсев</span>
          <select data-ss="screen_by" ${ro}>${[["pages", "читать найденные страницы (дёшево)"], ["search", "искать заново моделью поиска"]].map(([x, t]) => `<option value="${x}" ${v("screen_by", "pages") === x ? "selected" : ""}>${t}</option>`).join("")}</select></label>
        <label class="field"><span>Проверять подробно, до</span><input type="number" data-sn="max_deep" min="3" max="200" value="${v("max_deep", 40) || 40}" ${ro}><small class="hint">предел подробной проверки; если задание само называет размер списка («60–80 заводов»), берётся его число</small></label>
        <label class="field"><span>Первая группа (0 — как в задании или 12)</span><input type="number" data-sn="top_n" min="0" max="100" value="${v("top_n", 0)}" ${ro}></label>
        <label class="field"><span>Кто решает спорное — участников</span><input type="number" data-sn="judges" min="1" max="7" value="${v("judges", 3)}" ${ro}><small class="hint">председатель и другие, по возможности не заполнявшие таблицу</small></label>
        <label class="field"><span>Страниц на объект скачивать, до</span><input type="number" data-sn="pages_per_object" min="1" max="15" value="${v("pages_per_object", 6)}" ${ro}></label>
        <label class="field"><span>Знаков страницы модели, до</span><input type="number" data-sn="page_chars" min="2000" max="60000" step="1000" value="${v("page_chars", 9000)}" ${ro}><small class="hint">отрывки, где больше всего слов признаков; меньше — дешевле</small></label>
        <label class="field"><span>Объектов одновременно</span><input type="number" data-sn="parallel" min="1" max="10" value="${v("parallel", 4)}" ${ro}></label>
        <label class="field"><span>Модель поиска (пусто — модель проверки фактов)</span><input type="text" list="modelList" data-st="search_model" value="${esc(v("search_model", ""))}" ${ro}></label>
        <label class="field"><span>Заполняют (два участника через запятую; пусто — два самых дешёвых)</span><input type="text" data-sl="fillers" value="${esc((v("fillers", []) || []).join(", "))}" ${ro}></label>
        <label class="field"><span>Предел папки копий страниц, МБ</span><input type="number" data-sn="snapshot_mb" min="10" max="10000" value="${v("snapshot_mb", 300)}" ${ro}></label>
      </div>
      <label class="switch"><input type="checkbox" data-sb="reuse_sessions" ${v("reuse_sessions", true) ? "checked" : ""} ${ro}><span class="sw" aria-hidden="true"></span><span><b>Кандидаты прежних заседаний с тем же заданием</b><small>новое заседание с тем же текстом или заголовком задания бесплатно берёт всех кандидатов, найденных в прежних: поиск каждый раз находит разное, а однажды найденная компания не теряется</small></span></label>
      <label class="switch"><input type="checkbox" data-sb="expert" ${v("expert", true) ? "checked" : ""} ${ro}><span class="sw" aria-hidden="true"></span><span><b>Мнение эксперта при отсеве</b><small>председатель (большая модель) по своей памяти, без поиска, говорит о каждом кандидате «подходит / нет / не знает» (≈ $0,5–1,5 на 700 кандидатов). В таблицу идёт тот, кому «да» сказал хоть кто-то — эксперт или проверка по страницам; в отчёте видно, кто именно</small></span></label>
      <label class="field"><span>Эксперты по умолчанию</span><textarea data-sx="experts" rows="2" placeholder="модели OpenRouter, по одной в строке; пусто — председатель" ${ro}>${esc((v("experts", []) || []).join("\n"))}</textarea>
        <small class="hint">Любые модели из каталога OpenRouter, сколько угодно (например openai/gpt-6.2-sol, x-ai/grok-4.7). На экране вопроса можно выбрать других на одно заседание.</small></label>
      <label class="switch"><input type="checkbox" data-sb="shortlist_only_pass" ${v("shortlist_only_pass", true) ? "checked" : ""} ${ro}><span class="sw" aria-hidden="true"></span><span><b>В таблицу — только подтверждённые</b><small>отсевом по страницам или хотя бы одним экспертом; подробная проверка — самый дорогой этап: остальные «не выяснено» добавляйте на остановке вручную; где по категории подтверждённых мало, программа добавит лучших «не выяснено» сама</small></span></label>
      <label class="switch"><input type="checkbox" data-sb="discover_search_model" ${v("discover_search_model", false) ? "checked" : ""} ${ro}><span class="sw" aria-hidden="true"></span><span><b>Модель поиска тоже ищет кандидатов</b><small>выключено — ищут разведчики (дешёвый Sonar, Haiku, GPT mini); по разбору модель поиска (Sonar Pro) давала мало новых компаний за заметные деньги</small></span></label>
      <label class="switch"><input type="checkbox" data-sb="no_deep_limit" ${v("max_deep", 40) === 0 ? "checked" : ""} ${ro}><span class="sw" aria-hidden="true"></span><span><b>Проверять подробно всех</b><small>в таблицу идут все прошедшие отсев и сомнительные, без предела «Проверять подробно» и числа из задания; подробная проверка — около $0,05 за кандидата (500 кандидатов ≈ $25), на остановке «короткий список» видна точная оценка</small></span></label>
      <label class="switch"><input type="checkbox" data-sb="no_cand_limit" ${v("max_candidates", 300) === 0 ? "checked" : ""} ${ro}><span class="sw" aria-hidden="true"></span><span><b>Без предела кандидатов</b><small>в отсев идут все найденные поиском (предел «Кандидатов всего, до» не действует); больше кандидатов — дороже отсев, примерно $0,1 на каждые 100</small></span></label>
      <label class="switch"><input type="checkbox" data-sb="screen" ${v("screen", true) ? "checked" : ""} ${ro}><span class="sw" aria-hidden="true"></span><span><b>Отсев</b><small>короткая проверка 2–4 признаков отсева у всех кандидатов перед подробной</small></span></label>
      <label class="switch"><input type="checkbox" data-sb="discover_waves" ${v("discover_waves", true) ? "checked" : ""} ${ro}><span class="sw" aria-hidden="true"></span><span><b>Поиск кандидатов волнами</b><small>сначала обязательные поиски и половина остальных направлений; если список уже почти полон (≥ 90%), контрольный поиск по одному из оставшихся — не нашёл новых, остальные не запускаются. Выключено — все направления всегда</small></span></label>
      <label class="switch"><input type="checkbox" data-sb="second_read_need" ${v("second_read", "need") === "need" ? "checked" : ""} ${ro}><span class="sw" aria-hidden="true"></span><span><b>Второе прочтение — только где нужно</b><small>вторая модель перечитывает признаки, влияющие на ранг и не подтверждённые дословной цитатой из документа или с сайта компании; выключено — обе модели читают всё</small></span></label>
      <label class="switch"><input type="checkbox" data-sb="judges_on_demand" ${v("judges_on_demand", true) ? "checked" : ""} ${ro}><span class="sw" aria-hidden="true"></span><span><b>Судьи по необходимости</b><small>сначала судей ровно на большинство; согласны — остальных не спрашивают (их голос ничего не изменит), разошлись — остальные решают только эти ячейки</small></span></label>
      <label class="switch"><input type="checkbox" data-sb="skip_neutral_disputes" ${v("skip_neutral_disputes", true) ? "checked" : ""} ${ro}><span class="sw" aria-hidden="true"></span><span><b>Не судить споры, не влияющие на выбор</b><small>если при любом из спорных значений первая группа и лидер те же — в таблице оба значения с пометкой, совет не тратит запросы</small></span></label>
      <label class="switch"><input type="checkbox" data-sb="use_trust" ${v("use_trust", true) ? "checked" : ""} ${ro}><span class="sw" aria-hidden="true"></span><span><b>Ранг с учётом надёжности источника</b><small>документ 1; сайт компании 0,8; вторичный 0,6; цитата не найдена 0,4</small></span></label>
      <label class="switch"><input type="checkbox" data-sb="snapshots" ${v("snapshots", true) ? "checked" : ""} ${ro}><span class="sw" aria-hidden="true"></span><span><b>Хранить копии страниц</b><small>текст скачанных страниц с датой — «копия источника» в таблице; продолжение после паузы читает те же тексты</small></span></label>`; })()}
      <h2>Сравнение с одной моделью</h2>
      <label class="field"><span>Модель для «ответа одной модели с поиском»</span><input type="text" list="modelList" id="pSolo" value="${esc(d.pilot_solo_model || "")}" ${ro}>
        <div class="muted small">контрольная группа к совету: если одиночный ответ не хуже — совет не окупается; пусто — модель председателя</div></label>
      <h2>Подбор состава</h2>
      <p class="muted small">Кнопка «Подобрать состав» в форме вопроса.</p>
      <label class="switch"><input type="checkbox" data-ab="dossier" ${d.advisor.dossier ? "checked" : ""} ${ro}><span class="sw" aria-hidden="true"></span>
        <span><b>Обзоры моделей из интернета</b><small>советник опирается на найденные обзоры и известные проблемы моделей</small></span></label>
      <div class="row2" style="margin-top:.6rem">
        <label class="field"><span>Модель-советник</span><input type="text" list="modelList" data-as="model" value="${esc(d.advisor.model)}" ${ro}><div class="muted small">пусто — модель председателя</div></label>
        ${[["dossier_days", "Обзор свежий, дней", "1", "180"], ["max_candidates", "Моделей каталога на выбор", "6", "60"],
           ["question_chars", "Знаков вопроса видит советник", "2000", "200000"], ["history_min_sessions", "Ваша история — довод, с заседаний", "1", "100"],
           ["max_arbitration_claims", "Потолок «утверждений на проверку»", "3", "100"], ["max_words_cap", "Потолок длины варианта, слов", "300", "5000"]].map(([k, t, mn, mx]) =>
          `<label class="field"><span>${t}</span><input type="number" data-an="${k}" min="${mn}" max="${mx}" value="${d.advisor[k]}" ${ro}></label>`).join("")}
      </div>
      <h2>Голосовые сообщения</h2>
      <label class="field"><span>Модель для расшифровки речи <em>(должна понимать звук — это видно в подсказке)</em></span>
        <input type="text" id="tModel" list="modelList" value="${esc(d.transcribe_model)}" ${ro}>
        <div class="muted small">${modelInfo(d.transcribe_model)}</div></label>`;
  } else if (src === "brand") {
    const b = d.branding;
    html = `
      <p class="muted small">Оформление отчётов PDF, Word и Markdown. Новые отчёты получат его сразу; чтобы обновить старые — «Пересобрать отчёты архива» ниже.</p>
      <div class="row2">
        <label class="field"><span>Название в шапке</span><input type="text" id="bTitle" value="${esc(b.title)}" ${ro}><small class="hint">пусто — «Совет нейросетей»</small></label>
        <label class="field"><span>Текст в колонтитуле</span><input type="text" id="bFooter" value="${esc(b.footer)}" ${ro}><small class="hint">например, «Конфиденциально»</small></label>
        <label class="field"><span>Фирменный цвет</span>
          <div class="color-row"><input type="color" id="bColorPick" value="${/^#[0-9a-f]{6}$/i.test(b.color) ? b.color : "#15171a"}" ${ro}>
          <input type="text" id="bColor" value="${esc(b.color)}" placeholder="#0a7d5a" ${ro}></div></label>
        <div class="field"><span>Логотип <em>— PNG или JPG до 2 МБ</em></span>
          <div class="logo-row">${b.logo ? `<img src="/api/branding/logo?t=${Date.now()}" alt="логотип" class="logo-prev">` : '<span class="muted small">не задан</span>'}
            <label class="btn">Загрузить<input type="file" id="bLogo" accept="image/png,image/jpeg" hidden ${SET.logoWritable ? "" : "disabled"}></label>
            ${b.logo ? `<button type="button" class="link" id="bLogoDel" ${ro}>Убрать</button>` : ""}</div></div>
      </div>
      <button type="button" class="btn" id="bRebuild">Пересобрать отчёты архива</button>
      <span class="muted small" id="bRebuildState"></span>`;
  } else if (src === "system") {
    html = `<div id="sysBox"><div class="set-sec muted">Загрузка…</div></div><div id="viewPref" class="set-plain"></div><div id="pwaBox" class="set-plain"></div>`;
  }
  parts.push([src, html]);
  }
  $("setBody").innerHTML = parts.map(([src, h]) => `<div class="set-src" data-src="${src}">${h}</div>`).join("");
  arrangeSettings();
  bindSettings();
  setMarks();
  requestAnimationFrame(() => markAllScroll($("setBody")));
  if (SET.tab === "system" && !SET.query) { viewPrefRender(); renderSystem(true); if (typeof pwaRender === "function") pwaRender(); }
  if (SET.tab === "members" && !SET.query) renderUpdates();
}

/* ------------------------------------------------------------ этап Е: разделы, «Основное» и «Тонкая настройка»,
   зависимые поля, отличия от рекомендуемого, поиск. Ни одна настройка не убрана — только разложены по смыслу. */

// вкладка: из каких шаблонов собирается и какие разделы общего шаблона «facts» (по заголовку) в неё входят
const SET_TABS = {
  members: { src: ["members", "facts"], secs: ["Подбор состава"] },
  session: { src: ["session", "facts"], secs: ["Сравнение с одной моделью", "Голосовые сообщения"] },
  research: { src: ["facts"], secs: ["Режим «Исследование»"] },
  selection: { src: ["facts"], secs: ["Отбор"] },
  checks: { src: ["facts"], secs: ["Проверка фактов", "Страницы, PDF и сканы"] },
  brand: { src: ["brand"] },
  system: { src: ["system"] },
};
const SET_TAB_NAME = { members: "Модели", session: "Заседание", research: "Исследование", selection: "Отбор",
  checks: "Проверка и страницы", brand: "Отчёты", system: "Программа" };
// раздел общего шаблона → вкладка (для поиска: где лежит найденное)
const SET_SEC_TAB = Object.fromEntries(Object.entries(SET_TABS).flatMap(([t, c]) => (c.secs || []).map((s) => [s, t])));

// «Основное» — то, что меняют чаще всего; остальное — в свёрнутой «Тонкой настройке» своего раздела
const SET_BASIC = [
  "#sMode", "#sRounds", "#sBudget", "#sLang", "#sEffort", "#sCompact", "#sCompactWords", "#sEngine", '[data-k="search_uses"]',
  "#tModel", '[data-as="model"]', '[data-ab="dossier"]',
  '[data-r="lenses"]', '[data-r="arbitration"]', '[data-r="shorten_long"]', '[data-r="auto_split"]', '[data-r="object_coverage"]',
  "#rWords", "#rClaims", "#rScouts", '[data-rn="objects_per_part"]', '[data-rs="chair_search"]',
  '[data-ss="method"]', '[data-ss="start"]', '[data-ss="discover_by"]', '[data-sn="max_candidates"]', '[data-sb="no_cand_limit"]',
  '[data-st="search_model"]', '[data-sn="top_n"]', '[data-sb="screen"]', '[data-sn="max_deep"]',
  "#fEnabled", "#fModel", "#fTop", '[data-fb="ocr"]', '[data-fb="browser"]', '[data-fn="pdf_pages"]',
];

function settingsSources() {
  if (SET.query) return ["members", "session", "facts", "brand"];  // поиск — по всем вкладкам, кроме «Программы»
  return SET_TABS[SET.tab].src;
}

function sectionize(root) {
  let cur = document.createElement("section");
  cur.className = "set-sec"; cur.dataset.title = "";
  root.prepend(cur);
  for (const n of [...root.childNodes].slice(1)) {
    if (n.nodeType === 1 && n.tagName === "H2") {
      cur = document.createElement("section");
      cur.className = "set-sec"; cur.dataset.title = n.textContent.trim();
      root.insertBefore(cur, n);
    }
    cur.appendChild(n);
  }
  for (const s of root.querySelectorAll(":scope > section.set-sec")) if (!s.children.length && !s.textContent.trim()) s.remove();
}

// поле-«единица»: подпись с полем ввода; .row2 — сетка из нескольких таких
function settingUnits(sec) {
  const out = [];
  for (const n of [...sec.children]) {
    if (n.matches(".row2")) { for (const c of [...n.children]) if (c.querySelector("input,select,textarea")) out.push([c, n]); }
    else if (n.matches(".field, label.switch, .switch-row") && n.querySelector("input,select,textarea")) out.push([n, null]);
  }
  return out;
}

function arrangeSettings() {
  SET.fineOpen = SET.fineOpen || new Set();
  for (const root of $("setBody").querySelectorAll(":scope > .set-src")) {
    const src = root.dataset.src;
    if (src === "system") continue;
    sectionize(root);
    const tab = SET_TABS[SET.tab] || {};
    if (src === "facts" && !SET.query) {  // общий шаблон: на вкладке — только её разделы
      for (const s of root.querySelectorAll(":scope > section.set-sec")) if (!(tab.secs || []).includes(s.dataset.title)) s.remove();
    }
    if (SET.query) continue;
    if (src === "members" || src === "brand") continue;  // участники и оформление — всё основное
    for (const sec of root.querySelectorAll(":scope > section.set-sec")) {
      const fine = settingUnits(sec).filter(([u]) => !SET_BASIC.some((q) => u.matches(q) || u.querySelector(q)));
      if (!fine.length || (fine.length <= 3 && fine.length === settingUnits(sec).length)) continue;  // короткий раздел незачем прятать
      const det = document.createElement("details");
      det.className = "set-fine";
      const key = `${src}:${sec.dataset.title}`;
      det.open = SET.fineOpen.has(key);
      det.addEventListener("toggle", () => { if (det.open) SET.fineOpen.add(key); else SET.fineOpen.delete(key); });
      det.innerHTML = `<summary><span>Ещё настройки <span class="muted" data-fine-n>(${fine.length})</span></span><svg class="ic chev" aria-hidden="true"><use href="#i-down"/></svg></summary><div class="set-fine-body"></div>`;
      const body = det.querySelector(".set-fine-body");
      const grids = new Map();
      for (const [u, grid] of fine) {
        if (!grid) { body.appendChild(u); continue; }
        if (!grids.has(grid)) { const g = document.createElement("div"); g.className = "row2"; body.appendChild(g); grids.set(grid, g); }
        grids.get(grid).appendChild(u);
      }
      for (const g of sec.querySelectorAll(":scope > .row2")) if (!g.children.length) g.remove();
      sec.appendChild(det);
    }
  }
  if (SET.query) filterSettings(SET.query);
}

// поиск по настройкам: подходящие поля — с заголовком раздела и названием вкладки, остальное скрыто
function filterSettings(q) {
  const words = q.toLowerCase().split(/\s+/).filter(Boolean);
  let found = 0;
  for (const root of $("setBody").querySelectorAll(":scope > .set-src")) {
    for (const sec of root.querySelectorAll(":scope > section.set-sec")) {
      let hit = 0;
      const units = new Set();
      for (const [u] of settingUnits(sec)) {
        const keys = [...u.querySelectorAll("input,select,textarea")].map((el) => (settingPath(el) || []).join(".")).join(" ");
        const text = `${u.textContent} ${keys}`.toLowerCase();
        const ok = words.every((w) => text.includes(w));
        u.hidden = !ok; hit += ok; units.add(u);
      }
      for (const n of [...sec.children]) {  // пояснения, таблица участников, кнопки — в поиске не показываем
        if (n.tagName === "H2" || units.has(n)) continue;
        if (n.matches(".row2")) {
          for (const c of [...n.children]) if (!units.has(c)) c.hidden = true;
          n.hidden = ![...n.children].some((c) => units.has(c) && !c.hidden);
        } else n.hidden = true;
      }
      sec.hidden = !hit;
      found += hit;
      const h = sec.querySelector(":scope > h2");
      const tab = root.dataset.src === "facts" ? SET_SEC_TAB[sec.dataset.title] : root.dataset.src;
      if (h && !h.querySelector(".set-where")) h.insertAdjacentHTML("beforeend", ` <span class="set-where muted small">${esc(SET_TAB_NAME[tab] || "")}</span>`);
      if (!h && hit) sec.insertAdjacentHTML("afterbegin", `<h2 class="set-where-h">${esc(SET_TAB_NAME[tab] || "")}</h2>`);
    }
  }
  $("setBody").insertAdjacentHTML("afterbegin", found ? `<p class="muted small set-found">Найдено настроек: ${found}. Очистите поиск, чтобы вернуться к разделам.</p>`
    : `<p class="muted set-found">Ничего не нашлось по «${esc(q)}».</p>`);
}

// зависимые поля: [переключатель, действует при включённом?, зависимые, почему не действует, гасить только поле ввода]
const SET_DEPS = [
  ['[data-r="arbitration"]', true, ['[data-rn="missions"]', '[data-rn="recheck_unclear"]', '[data-rn="post_revision_claims"]',
    '[data-rs="snippet_rule"]', '[data-r="quote_check"]', '[data-r="link_check"]', '[data-rn="early_search_share"]'],
    "не действует: выключен «Арбитраж доказательств»"],
  ['[data-kb="search_unlimited"]', false, ['[data-k="search_uses"]'], "не действует: включено «без ограничения»", true],
  ['[data-kb="cheap_open_models"]', true, ['[data-k="cheap_wait_s"]'], "не действует: выключено «сначала самый дешёвый поставщик»"],
  ['[data-fb="ocr"]', true, ['[data-fn="ocr_pages"]', '[data-fn="ocr_parallel"]', '[data-ft="ocr_langs"]'], "не действует: распознавание сканов выключено"],
  ['[data-fb="browser"]', true, ['[data-fn="browser_pages"]', '[data-fn="browser_timeout"]'], "не действует: браузер для «трудных» страниц выключен"],
  ['[data-ab="dossier"]', true, ['[data-an="dossier_days"]'], "не действует: обзоры моделей из интернета выключены"],
];

function setOff(el, yes, why, inputOnly = false) {
  if (!el) return;
  if (SET.writable) el.disabled = yes;
  if (inputOnly) { el.title = yes ? why : ""; el.classList.toggle("is-off-input", yes); return; }
  const f = el.closest(".field, .switch, .switch-row");
  if (f) { f.classList.toggle("is-off", yes); f.dataset.off = why; const sm = f.querySelector("small"); if (sm) sm.dataset.off = why; }
}

function setDepends() {
  for (const [ctl, when, deps, why, inputOnly] of SET_DEPS) {
    const c = $("setBody").querySelector(ctl);
    if (!c) continue;
    for (const q of deps) setOff($("setBody").querySelector(q), c.checked !== when, why, !!inputOnly);
  }
}

// поле → путь в настройках (для отметки «отличается от рекомендуемого» и возврата)
const SET_ID_PATH = {
  sMode: ["mode"], sRounds: ["debate_rounds"], sBudget: ["max_cost_usd"], sQuorum: ["min_quorum"], sEffort: ["reasoning_effort"],
  sMaxTokens: ["max_tokens"], sTemp: ["temperature"], sLang: ["language"], sCompact: ["compact_proposals"], sCompactWords: ["compact_words"],
  fEnabled: ["fact_check", "enabled"], fModel: ["fact_check", "model"], fTop: ["fact_check", "top"], fClaims: ["fact_check", "max_claims"],
  fFetch: ["fact_check", "fetch_pages"], fLeads: ["fact_check", "lead_pages"], sVoteReason: ["vote_reasoning"], sCritReason: ["critique_reasoning"],
  sProvSort: ["provider_sort"], sRevReason: ["revision_reasoning"], sEngine: ["search_engine"], sLogLevel: ["log_level"],
  uEnabled: ["models_update", "enabled"], uRatio: ["models_update", "max_price_ratio"],
  tModel: ["transcribe_model"], pSolo: ["pilot_solo_model"], sChairProposes: ["chair_proposes"], sChairFollows: ["chair_follows_vote"], sCondRules: ["condition_rules"],
};
const SET_ATTR_PATH = [["k", null], ["kb", null], ["r", "research"], ["rn", "research"], ["rs", "research"], ["fn", "fetch"], ["ft", "fetch"],
  ["fb", "fetch"], ["sn", "selection"], ["ss", "selection"], ["st", "selection"], ["sl", "selection"], ["sx", "selection"], ["sb", "selection"],
  ["ab", "advisor"], ["an", "advisor"], ["as", "advisor"]];
const SET_UI_ONLY = new Set(["no_deep_limit", "no_cand_limit", "second_read_need"]);  // переводят другое поле

function settingPath(el) {
  if (el.id && SET_ID_PATH[el.id]) return SET_ID_PATH[el.id];
  for (const [a, grp] of SET_ATTR_PATH) {
    const k = el.dataset[a];
    if (k === undefined) continue;
    if (SET_UI_ONLY.has(k)) return null;
    return grp ? [grp, k] : [k];
  }
  return null;
}
const pathGet = (o, p) => p.reduce((x, k) => (x == null ? undefined : x[k]), o);
function pathSet(o, p, v) { let x = o; for (const k of p.slice(0, -1)) x = x[k] = x[k] || {}; x[p[p.length - 1]] = v; }
const sameVal = (a, b) => JSON.stringify(a ?? null) === JSON.stringify(b ?? null) || (a ?? "") === (b ?? "");
const showVal = (v) => (v === true ? "вкл" : v === false ? "выкл" : v == null || v === "" ? "пусто" : Array.isArray(v) ? (v.join(", ") || "пусто") : String(v));

// отметка «изменено»: значение отличается от рекомендуемого (по умолчанию программы) — с кнопкой вернуть
function setMarks() {
  setDepends();
  const def = SET.defaults;
  if (!def || !SET.data) return;
  for (const el of $("setBody").querySelectorAll("input,select,textarea")) {
    const p = settingPath(el);
    const f = el.closest(".field, .switch, .switch-row");
    if (!p || !f) continue;
    const dv = pathGet(def, p);
    if (dv === undefined) continue;
    const changed = !sameVal(pathGet(SET.data, p), dv);
    f.classList.toggle("is-changed", changed);
    let b = f.querySelector(".set-reset");
    if (changed && !b && SET.writable) {
      b = document.createElement("button");
      b.type = "button"; b.className = "link small set-reset";
      b.addEventListener("click", (e) => {
        e.preventDefault(); e.stopPropagation();
        pathSet(SET.data, p, JSON.parse(JSON.stringify(dv)));
        if (p[0] === "fact_check" && p[1] === "lead_pages") SET.data.fact_check.read_leads = Number(dv) > 0;
        renderSettings(); setDirty();
      });
      // в конец подписи: у переключателя — в его текст (после пояснения), у поля — после поля ввода
      (f.matches(".switch, .switch-row") ? f.querySelector(":scope > span:last-child") || f : f).appendChild(b);
    }
    if (b) {
      const o = el.tagName === "SELECT" && [...el.options].find((x) => x.value === String(dv ?? ""));
      b.hidden = !changed; b.textContent = `Вернуть рекомендуемое: ${o ? o.textContent : showVal(dv)}`;
    }
  }
  for (const det of $("setBody").querySelectorAll("details.set-fine")) {
    const n = det.querySelectorAll(".is-changed").length;
    const s = det.querySelector("[data-fine-n]");
    const total = settingUnits(det.querySelector(".set-fine-body")).length;
    if (s) s.textContent = n ? `(${total}, изменено ${n})` : `(${total})`;
  }
}

// «Отбор»: что действует при выбранном «Кто ищет кандидатов» — остальное неактивно (не спорит с выбором)
function selDepends() {
  const by = (document.querySelector('[data-ss="discover_by"]') || {}).value;
  if (!by) return;
  const off = (sel, yes, why = "не действует при выбранном «Кто ищет кандидатов»") => {
    const el = document.querySelector(sel);
    if (!el) return;
    if (SET.writable) el.disabled = yes;  // настройки только для чтения — поля и так неактивны
    const f = el.closest(".field, .switch");
    if (f) { f.classList.toggle("is-off", yes); f.dataset.off = why; const sm = f.querySelector("small"); if (sm) sm.dataset.off = why; }
  };
  off('[data-sl="scouts"]', by !== "scouts");
  // модель поиска среди разведчиков и «GPT только по обязательным» — только когда ищут разведчики
  off('[data-sb="discover_search_model"]', by !== "scouts");
  off('[data-sn="discover_models"]', by !== "all");
  off('[data-ss="discover_engine"]', by !== "all");
  // отсев выключен — способ отсева не действует; готовых списков 0 — длина списка не действует;
  // «Без предела кандидатов» — число предела не действует
  const chk = (s) => { const el = document.querySelector(s); return !!(el && el.checked); };
  off('[data-ss="screen_by"]', !chk('[data-sb="screen"]'), "не действует: отсев выключен");
  off('[data-sb="expert"]', !chk('[data-sb="screen"]'), "не действует: отсев выключен");
  off('[data-sx="experts"]', !chk('[data-sb="screen"]') || !chk('[data-sb="expert"]'), "не действует: мнение эксперта выключено");
  off('[data-sb="shortlist_only_pass"]', !chk('[data-sb="screen"]'), "не действует: отсев выключен — в таблицу идут все");
  const lists = document.querySelector('[data-sn="lists"]');
  off('[data-sn="list_chars"]', !!lists && Number(lists.value || 0) === 0, "не действует: готовые списки не ищутся (0)");
  off('[data-sn="max_candidates"]', chk('[data-sb="no_cand_limit"]'), "не действует: включено «Без предела кандидатов»");
  off('[data-sn="max_deep"]', chk('[data-sb="no_deep_limit"]'), "не действует: включено «Проверять подробно всех»");
  // досье: отсев по страницам, эксперты, таблица, споры и ранг не используются
  const dossier = (document.querySelector('[data-ss="method"]') || {}).value === "dossier";
  const why = "не действует: найденных проверяют досье";
  off('[data-st="dossier_model"]', !dossier, "не действует: выбрана таблица признаков");
  off('[data-sn="dossier_batch"]', !dossier, "не действует: выбрана таблица признаков");
  for (const k of ["top_n", "judges", "pages_per_object", "page_chars"]) off(`[data-sn="${k}"]`, dossier, why);
  for (const k of ["no_deep_limit", "screen", "second_read_need", "judges_on_demand", "skip_neutral_disputes", "use_trust"]) off(`[data-sb="${k}"]`, dossier, why);
  off('[data-sl="fillers"]', dossier, why);
  if (dossier) {  // у этих выше свои условия — гасим поверх них, а не вместо
    off('[data-ss="screen_by"]', true, why);
    off('[data-sn="max_deep"]', true, why);
    for (const k of ["expert", "shortlist_only_pass"]) off(`[data-sb="${k}"]`, true, why);
    off('[data-sx="experts"]', true, why);
  }
}

function bindSettings() {
  const d = SET.data;
  const on = (id, ev, fn) => { const el = $(id); if (el) el.addEventListener(ev, fn); };
  const num = (v) => (v === "" ? null : Number(v));
  for (const b of $("setBody").querySelectorAll("[data-open-model]")) b.addEventListener("click", () => {
    const row = b.closest(".set-model"), open = !row.classList.contains("open");
    for (const r of $("setBody").querySelectorAll(".set-model.open")) { r.classList.remove("open"); r.querySelector("[data-open-model]").setAttribute("aria-expanded", "false"); }
    row.classList.toggle("open", open); b.setAttribute("aria-expanded", String(open));
    SET.openModel = open ? b.dataset.openModel : null;
  });
  for (const el of $("setBody").querySelectorAll("[data-mi]")) {
    el.addEventListener(el.type === "checkbox" ? "change" : "input", () => {
      const m = d.members[+el.dataset.mi];
      const f = el.dataset.f;
      m[f] = el.type === "checkbox" ? el.checked : f === "reasoning_effort" ? (el.value || null)
        : f === "max_tokens" ? (el.value ? Number(el.value) : null) : el.value.trim();
      if (f === "model") { const info = $("setBody").querySelector(`[data-info="${el.dataset.mi}"]`); if (info) info.innerHTML = modelInfo(m.model); }
      if (f === "name") { SET.openModel = m.name; el.closest(".set-model").querySelector(".plate b").textContent = m.name; fixRoles(); setDirty(); return; }  // без перерисовки — курсор не теряется
      if (f === "model") el.closest(".set-model").querySelector(".sm-model").firstChild.textContent = m.model.split("/").pop() || "модель не выбрана";
      if (f === "enabled") { fixRoles(); setDirty(); renderSettings(); return; }
      setDirty();
    });
  }
  for (const b of $("setBody").querySelectorAll("[data-del]")) {
    b.addEventListener("click", async () => {
      const m = d.members[+b.dataset.del];
      if (!(await ask({ title: `Удалить участника «${m.name}»?`, html: "<p>Если нужно на время — просто выключите его переключателем.</p>", ok: "Удалить", danger: true }))) return;
      d.members.splice(+b.dataset.del, 1); fixRoles(); renderSettings(); setDirty();
    });
  }
  on("addMember", "click", () => {
    let n = 1; while (d.members.some((m) => m.name === `model${n}`)) n++;
    d.members.push({ name: `model${n}`, model: "", enabled: true, reasoning_effort: null, temperature: null, max_tokens: null, _new: true });
    SET.openModel = `model${n}`;
    renderSettings(); setDirty();
  });
  // председатель — он же адвокат дьявола: сам пишет нарочно спорный вариант и сам выбирает итог (аудит G-02)
  const devilWarn = () => { if ($("sDevilWarn")) $("sDevilWarn").hidden = !(d.devil_advocate && d.devil_advocate === d.chair); };
  on("sChair", "change", (e) => { d.chair = e.target.value; devilWarn(); setDirty(); });
  on("sDevil", "change", (e) => { d.devil_advocate = e.target.value || null; devilWarn(); setDirty(); });
  on("sChairProposes", "change", (e) => { d.chair_proposes = e.target.checked; setDirty(); });
  on("sChairFollows", "change", (e) => { d.chair_follows_vote = e.target.checked; setDirty(); });
  on("sCondRules", "change", (e) => { d.condition_rules = e.target.checked; setDirty(); });
  on("uEnabled", "change", (e) => { d.models_update.enabled = e.target.checked; setDirty(); renderSettings(); });
  on("uRatio", "input", (e) => { d.models_update.max_price_ratio = num(e.target.value); setDirty(); });
  for (const c of $("setBody").querySelectorAll("[data-keep]")) c.addEventListener("change", () => {
    const id = d.members[+c.dataset.keep].model;
    d.models_update.keep = c.checked ? [...d.models_update.keep, id] : d.models_update.keep.filter((x) => x !== id);
    setDirty(); renderSettings();
  });
  for (const b of $("setBody").querySelectorAll("[data-family]")) b.addEventListener("click", () => pickFromFamily(+b.dataset.family));
  $("setBody").addEventListener("click", (e) => { const b = e.target.closest("[data-card]"); if (b) openModelCard(b.dataset.card); });
  const bindVal = (id, fn) => on(id, id.startsWith("f") && $(id) && $(id).type === "checkbox" ? "change" : "input", (e) => { fn(e.target); setDirty(); });
  bindVal("sMode", (t) => { d.mode = t.value; });
  bindVal("sRounds", (t) => { d.debate_rounds = num(t.value); });
  bindVal("sBudget", (t) => { d.max_cost_usd = num(t.value); });
  bindVal("sQuorum", (t) => { d.min_quorum = num(t.value); });
  bindVal("sEffort", (t) => { d.reasoning_effort = t.value; });
  bindVal("sMaxTokens", (t) => { d.max_tokens = num(t.value); });
  bindVal("sTemp", (t) => { d.temperature = num(t.value); });
  bindVal("sLang", (t) => { d.language = t.value; });
  on("sCompact", "change", (e) => { d.compact_proposals = e.target.checked; setDirty(); });
  bindVal("sCompactWords", (t) => { d.compact_words = num(t.value); });
  on("fEnabled", "change", (e) => { d.fact_check.enabled = e.target.checked; setDirty(); });
  bindVal("fModel", (t) => { d.fact_check.model = t.value.trim(); });
  bindVal("fTop", (t) => { d.fact_check.top = num(t.value); });
  bindVal("fClaims", (t) => { d.fact_check.max_claims = num(t.value); });
  bindVal("fFetch", (t) => { d.fact_check.fetch_pages = num(t.value); });
  bindVal("fLeads", (t) => { const n = num(t.value) || 0; d.fact_check.lead_pages = n; d.fact_check.read_leads = n > 0; });
  bindVal("sVoteReason", (t) => { d.vote_reasoning = t.value; });
  bindVal("sCritReason", (t) => { d.critique_reasoning = t.value; });
  bindVal("sProvSort", (t) => { d.provider_sort = t.value; });
  bindVal("sRevReason", (t) => { d.revision_reasoning = t.value; });
  bindVal("sEngine", (t) => { d.search_engine = t.value; });
  bindVal("sLogLevel", (t) => { d.log_level = t.value; });
  bindVal("tModel", (t) => { d.transcribe_model = t.value.trim(); });
  bindVal("pSolo", (t) => { d.pilot_solo_model = t.value.trim(); });
  for (const el of $("setBody").querySelectorAll("[data-r]")) el.addEventListener("change", () => { d.research[el.dataset.r] = el.checked; setDirty(); });
  for (const el of $("setBody").querySelectorAll("[data-rn]")) el.addEventListener("input", () => { d.research[el.dataset.rn] = num(el.value); setDirty(); });
  for (const el of $("setBody").querySelectorAll("[data-rs]")) el.addEventListener("change", () => { d.research[el.dataset.rs] = el.value; setDirty(); });
  d.fetch = d.fetch || {};
  for (const el of $("setBody").querySelectorAll("[data-fn]")) el.addEventListener("input", () => { d.fetch[el.dataset.fn] = num(el.value); setDirty(); });
  for (const el of $("setBody").querySelectorAll("[data-ft]")) el.addEventListener("input", () => { d.fetch[el.dataset.ft] = el.value.trim(); setDirty(); });
  for (const el of $("setBody").querySelectorAll("[data-fb]")) el.addEventListener("change", () => { d.fetch[el.dataset.fb] = el.checked; setDirty(); });
  d.selection = d.selection || {};
  for (const el of $("setBody").querySelectorAll("[data-sn]")) el.addEventListener("input", () => { d.selection[el.dataset.sn] = num(el.value); setDirty(); if (el.dataset.sn === "lists") selDepends(); });
  for (const el of $("setBody").querySelectorAll("[data-ss]")) el.addEventListener("change", () => { d.selection[el.dataset.ss] = el.value; setDirty(); selDepends(); });
  selDepends();
  for (const el of $("setBody").querySelectorAll("[data-st]")) el.addEventListener("input", () => { d.selection[el.dataset.st] = el.value.trim(); setDirty(); });
  for (const el of $("setBody").querySelectorAll("[data-sl]")) el.addEventListener("input", () => { d.selection[el.dataset.sl] = el.value.split(",").map((x) => x.trim()).filter(Boolean); setDirty(); });
  for (const el of $("setBody").querySelectorAll("[data-sx]")) el.addEventListener("change", () => {
    d.selection[el.dataset.sx] = el.value.split(/[\n,]/).map((x) => x.trim()).filter(Boolean);
    setDirty();
  });
  for (const el of $("setBody").querySelectorAll("[data-sb]")) el.addEventListener("change", () => {
    if (el.dataset.sb === "second_read_need") d.selection.second_read = el.checked ? "need" : "always";
    else if (el.dataset.sb === "no_deep_limit") {
      const box = document.querySelector('[data-sn="max_deep"]');
      d.selection.max_deep = el.checked ? 0 : Number((box && box.value) || 40) || 40;
    }
    else if (el.dataset.sb === "no_cand_limit") {
      const box = document.querySelector('[data-sn="max_candidates"]');
      d.selection.max_candidates = el.checked ? 0 : Number((box && box.value) || 300) || 300;
    }
    else d.selection[el.dataset.sb] = el.checked;
    setDirty();
    selDepends();
  });
  for (const el of $("setBody").querySelectorAll("[data-kb]")) el.addEventListener("change", () => { d[el.dataset.kb] = el.checked; setDirty(); });
  for (const el of $("setBody").querySelectorAll("[data-k]")) el.addEventListener("input", () => { d[el.dataset.k] = num(el.value); setDirty(); });
  for (const el of $("setBody").querySelectorAll("[data-ab]")) el.addEventListener("change", () => { d.advisor[el.dataset.ab] = el.checked; setDirty(); });
  for (const el of $("setBody").querySelectorAll("[data-an]")) el.addEventListener("input", () => { d.advisor[el.dataset.an] = num(el.value); setDirty(); });
  for (const el of $("setBody").querySelectorAll("[data-as]")) el.addEventListener("input", () => { d.advisor[el.dataset.as] = el.value.trim(); setDirty(); });
  on("searchTest", "click", async () => {
    const out = $("searchTestOut");
    out.textContent = "Проверяю…";
    try {
      const r = await api("/api/search-test", { method: "POST", body: { model: d.fact_check.model } });
      out.innerHTML = `<b>${r.ok ? "Поиск работает" : r.answered ? "Поиск не подтверждён" : "Поиск не сработал"}</b>: ${esc(r.model || "")}, $${Number(r.cost || 0).toFixed(4)}, ссылок от поиска: ${r.citations.length}`
        + (r.citations.length ? "" : " (модель ответила, но поиск не вернул ни одной ссылки — ответ мог быть по памяти; в арбитраже ссылки будут приниматься по ответу модели)")
        + (r.error ? `<div class="error">${esc(r.error)}</div>` : "");
    } catch (e) { out.textContent = e.message; }
  });
  bindVal("bTitle", (t) => { d.branding.title = t.value; });
  bindVal("bFooter", (t) => { d.branding.footer = t.value; });
  bindVal("bColor", (t) => { d.branding.color = t.value.trim(); });
  on("bColorPick", "input", (e) => { d.branding.color = e.target.value; $("bColor").value = e.target.value; setDirty(); });
  on("bLogo", "change", uploadLogo);
  on("bRebuild", "click", async () => {
    if (setDirty() && !(await ask({ title: "Пересобрать отчёты?", html: "<p>Есть несохранённые изменения — отчёты соберутся по уже сохранённым настройкам.</p>", ok: "Пересобрать" }))) return;
    try {
      const r = await api("/api/reports/rebuild", { method: "POST" });
      $("bRebuildState").textContent = `Запущено: ${r.sessions} заседаний, отчёты обновятся в фоне за несколько минут.`;
    } catch (e) { $("bRebuildState").textContent = e.message; }
  });
  on("bLogoDel", "click", () => { d.branding.logo = ""; renderSettings(); setDirty(); });
}

const DEVIL_WARN = "Председатель — он же адвокат дьявола: пишет нарочно спорный вариант и сам подводит итог. Лучше назначить адвокатом другого участника.";

function fixRoles() {
  const d = SET.data;
  const on = d.members.filter((m) => m.enabled).map((m) => m.name);
  if (!on.includes(d.chair) && on.length) d.chair = on[0];
  if (d.devil_advocate && !on.includes(d.devil_advocate)) d.devil_advocate = null;
}

// число вне допустимого — показать поле и границы по-русски до отправки (а не «log_files: Input should be…»)
function checkRanges() {
  for (const inp of $("setBody").querySelectorAll('input[type="number"]')) {
    if (inp.disabled || inp.value === "") continue;
    const v = Number(inp.value), mn = inp.min === "" ? -Infinity : Number(inp.min), mx = inp.max === "" ? Infinity : Number(inp.max);
    if (Number.isFinite(v) && v >= mn && v <= mx) continue;
    const lab = inp.closest("label, .field");
    const name = ((lab && lab.querySelector("span, .label")) || {}).textContent || "поле";
    inp.classList.add("bad-input");
    inp.scrollIntoView({ behavior: "smooth", block: "center" });
    inp.focus();
    setTimeout(() => inp.classList.remove("bad-input"), 4000);
    return `«${name.trim()}» — допустимо от ${inp.min} до ${inp.max}, сейчас ${inp.value}`;
  }
  return "";
}

async function saveSettings() {
  const d = SET.data;
  const bad = checkRanges();
  if (bad) { $("setState").textContent = `Не сохранено: ${bad}`; toast(`Не сохранено: ${bad}`); return; }
  const body = { ...d, members: d.members.map(({ _new, ...m }) => m), models_rev: SET.rev };
  $("setSave").disabled = true;
  $("setState").textContent = "Сохраняю…";
  try {
    const r = await api("/api/settings", { method: "PUT", body });
    SET.data = r.settings; SET.orig = JSON.stringify(r.settings); SET.rev = r.models_rev;
    notice("Сохранено. Изменения действуют со следующего заседания."
      + (r.warnings && r.warnings.length ? `<ul>${r.warnings.map((w) => `<li>${esc(w)}</li>`).join("")}</ul>` : ""),
      r.warnings && r.warnings.length ? "warn" : "ok");
    renderSettings();
    loadUpdates();
    try { await initForm(); } catch { /* форма обновится при следующем открытии */ }
  } catch (e) {
    notice(`Не сохранено: ${esc(e.message)}`, "bad");
  }
  setDirty();
}
$("setSave").addEventListener("click", saveSettings);

async function uploadLogo(e) {
  const f = e.target.files[0];
  if (!f) return;
  try {
    const res = await fetch("/api/branding/logo", { method: "POST", body: f });
    const r = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(r.detail || `HTTP ${res.status}`);
    SET.data.branding.logo = r.logo;
    const orig = JSON.parse(SET.orig); orig.branding.logo = r.logo; SET.orig = JSON.stringify(orig);
    notice("Логотип загружен.", "ok");
    renderSettings(); setDirty();
  } catch (err) { notice(`Логотип не загружен: ${esc(err.message)}`, "bad"); }
}

// выбор любой доступной модели того же разработчика: линейки, новые сверху, цены, контекст, рассуждения
// выбор любой модели того же разработчика (по линейкам, с описаниями) — для настроек и для отдельного вопроса
async function chooseFamilyModel(current, title, note = "") {
  let r;
  try { r = await api(`/api/models/family?model=${encodeURIComponent(current)}`); } catch (e) { toast(e.message); return null; }
  if (!r.available) { toast("Каталог OpenRouter сейчас недоступен"); return null; }
  const k = (n) => (n == null ? "—" : n >= 1000 ? `${Math.round(n / 1000)}K` : String(n));
  const row = (x) => `<li class="fam-item${x.id === current ? " cur" : ""}" data-text="${esc((x.id + " " + x.name).toLowerCase())}">
      <div class="fam-main"><code>${esc(x.id)}</code>${x.id === current ? ' <span class="badge plain">сейчас</span>' : ""}
        <div class="muted small">${esc(x.date)}, $${x.prompt} / $${x.completion} за 1M, контекст ${k(x.context)}${x.max_out ? `, ответ до ${k(x.max_out)}` : ""}</div>
        <div class="m-tags">${tagChips(x.tags)}</div>${x.desc ? `<div class="small fam-desc" data-desc="${esc(x.id)}">${esc(x.desc_tr || x.desc)}</div>` : ""}</div>
      ${x.id === current ? "" : `<button type="button" class="btn small" data-pick="${esc(x.id)}">Выбрать</button>`}</li>`;
  const html = `<p class="muted small">Все модели <b>${esc(r.provider)}</b>, доступные сейчас на OpenRouter, по линейкам, новые сверху.${note ? " " + note : ""}</p>
    <div class="fam-search"><input type="search" id="famSearch" placeholder="Поиск: pro, flash, r1…" aria-label="Поиск модели"></div>
    <div class="fam-list">${r.groups.map((g) => `<h4>${esc(g.family)}</h4><ul>${g.items.map(row).join("")}</ul>`).join("")}</div>`;
  let chosen = null;
  const done = ask({ title, html, ok: "Закрыть", cancel: null, wide: true });
  const untranslated = r.groups.flatMap((g) => g.items).filter((x) => x.desc && !x.desc_tr).map((x) => x.id);
  if (untranslated.length) {
    api("/api/models/translate", { method: "POST", body: { ids: untranslated } }).then((t) => {
      for (const [mid, text] of Object.entries(t.translations || {})) {
        const el = $("dBody").querySelector(`[data-desc="${CSS.escape(mid)}"]`);
        if (el) el.textContent = text;
      }
    }).catch(() => {});
  }
  const body = $("dBody");
  body.querySelector("#famSearch").addEventListener("input", (e) => {
    const q = e.target.value.toLowerCase().trim();
    for (const li of body.querySelectorAll(".fam-item")) li.hidden = !!q && !li.dataset.text.includes(q);
    for (const h of body.querySelectorAll(".fam-list h4")) h.hidden = ![...h.nextElementSibling.children].some((li) => !li.hidden);
  });
  for (const btn of body.querySelectorAll("[data-pick]")) btn.addEventListener("click", () => { chosen = btn.dataset.pick; $("dOk").click(); });
  await done;
  return chosen;
}

async function pickFromFamily(i) {
  const m = SET.data.members[i];
  const chosen = await chooseFamilyModel(m.model, `Модель для «${m.name}»`,
    "Глубину рассуждений задайте в той же строке участника.");
  if (!chosen) return;
  m.model = chosen;
  renderSettings(); setDirty();
  notice(`Модель участника «${esc(m.name)}» — <code>${esc(chosen)}</code>. Нажмите «Сохранить», а затем «Программа → Перезапустить», чтобы сбросить запомненные настройки рассуждений.`, "ok");
}

/* ------------------------------------------------------------ обновление моделей по списку OpenRouter */

async function loadUpdates() {
  try { SET.updates = await api("/api/models/updates"); } catch { return; }
  renderUpdates();
}

// «вход / выход за 1M»: во сколько раз новая дороже или дешевле
function priceWord(it) {
  const c = (v) => (v < 0.1 ? v : Math.round(v * 100) / 100), p = (x) => (x ? `$${c(x[0])} / $${c(x[1])}` : "");
  if (!it.price_from) return `цена ${p(it.price_to)}`;
  const same = p(it.price_from) === p(it.price_to), r = it.ratio;
  const n = (x) => String(Math.round(x * 10) / 10).replace(".", ",");
  if (same) return `цена та же: ${p(it.price_to)}`;
  const how = !r ? "" : r >= 1.05 ? `дороже в ${n(r)} раза: ` : r <= 0.95 ? `дешевле в ${n(1 / r)} раза: ` : "";
  return `${how}${p(it.price_to)} вместо ${p(it.price_from)}`;
}

const HELD_WHY = { price: "сама не поставлена из-за цены", pinned: "модель закреплена", off: "автоматическая замена выключена" };

function renderUpdates() {
  const box = $("modelUpdates"), u = SET.updates;
  if (!box || !u) return;
  const day = (s) => new Date(s * 1000).toLocaleDateString("ru-RU", { day: "numeric", month: "long" });
  const row = (it, sub, btn) => `<li class="upd"><div class="upd-main">${it.to ? `<b>${esc(it.to_name)}</b> вместо ${esc(it.from_name)}` : `<code>${esc(it.from)}</code>`}`
    + `<small>${esc(it.title)}: ${sub}</small></div>${btn || ""}</li>`;
  const btn = (act, it, rev, text) => (SET.writable
    ? `<button type="button" class="btn small" data-upd="${act}" data-where="${esc(JSON.stringify(it.where))}" data-model="${esc(act === "accept" ? it.to : it.from)}" data-rev="${rev}">${text}</button>` : "");
  const held = u.held.map((it) => row(it, `${esc(priceWord(it))}; ${HELD_WHY[it.why] || ""}`, btn("accept", it, 0, "Поставить")));
  const missing = u.missing.map((it) => row(it, '<span class="bad-text">этой модели больше нет на OpenRouter, а замены в той же линейке нет — выберите другую</span>'));
  const past = u.history.flatMap((h) => h.items.map((it) => row(it, `${esc(day(h.at))}, ${it.gone ? "прежней больше нет на OpenRouter" : esc(priceWord(it))}${it.reverted ? "; возвращена прежняя" : ""}`,
    it.back && !it.reverted ? btn("revert", it, h.rev, "Вернуть") : "")));
  const few = past.slice(0, 5), rest = past.slice(5);
  const when = u.fetched_at ? `Список OpenRouter загружен ${new Date(u.fetched_at * 1000).toLocaleString("ru-RU", { day: "numeric", month: "long", hour: "2-digit", minute: "2-digit" })}, в нём ${u.count} ${plural(u.count, "модель", "модели", "моделей")}.` : "Список OpenRouter ещё не загружен.";
  box.innerHTML = `${u.error ? `<div class="set-notice warn">${esc(u.error)}</div>` : ""}
    ${u.waiting ? '<div class="set-notice">Есть новые версии. Они встанут, когда закончится идущая серия.</div>' : ""}
    <div class="upd-state"><span class="muted small">${when}</span><button type="button" class="btn" id="updNow">Проверить сейчас</button></div>
    ${held.length || missing.length ? `<h3 class="sub-h">Ждут вашего решения</h3><ul class="upd-list">${missing.concat(held).join("")}</ul>` : ""}
    ${past.length ? `<h3 class="sub-h">Что заменено</h3><ul class="upd-list">${few.join("")}</ul>
      ${rest.length ? `<details><summary>Раньше (${rest.length})</summary><ul class="upd-list">${rest.join("")}</ul></details>` : ""}` : ""}`;
  $("updNow").addEventListener("click", (e) => updateNow(e.currentTarget));
  for (const b of box.querySelectorAll("[data-upd]")) b.addEventListener("click", () => switchModel(b));
}

const jsonSame = (a, b) => JSON.stringify(a) === JSON.stringify(b);
// модели на сервере сменились, а форма открыта: взять новое, не потеряв несохранённые правки (was → now — на сервере)
function mergeSettings(was, now, mine) {
  if (jsonSame(was, now)) return mine;
  if (jsonSame(was, mine)) return now;
  if (Array.isArray(mine)) {
    if (!Array.isArray(was) || !Array.isArray(now) || !mine.every((x) => x && x.name)) return mine;
    const by = (list, n) => list.find((x) => x.name === n);
    return mine.map((m) => (by(was, m.name) && by(now, m.name) ? mergeSettings(by(was, m.name), by(now, m.name), m) : m));
  }
  if (mine && was && now && typeof mine === "object" && typeof was === "object" && typeof now === "object") {
    return Object.fromEntries(Object.keys(mine).map((k) => [k, mergeSettings(was[k], now[k], mine[k])]));
  }
  return mine;
}

async function takeSettings(settings, rev) {
  SET.data = mergeSettings(JSON.parse(SET.orig), settings, SET.data);
  SET.orig = JSON.stringify(settings); SET.rev = rev;
  renderSettings(); setDirty();
  if (typeof refreshLineup === "function") await refreshLineup();
}

async function updateNow(btn) {
  btn.disabled = true; btn.textContent = "Загружаю список…";
  const before = SET.rev;
  try {
    const u = await api("/api/models/sync", { method: "POST", body: { force: true } });
    SET.updates = u;
    await loadModels();
    if (u.rev !== before) await takeSettings((await api("/api/settings")).settings, u.rev);
    toast(u.error ? "Список не обновлён" : u.rev !== before ? "Модели обновлены" : u.held.length ? "Новые версии ждут вашего решения" : "Все модели самые новые в своих линейках");
  } catch (e) { toast(e.message); }
  renderUpdates();
}

async function switchModel(b) {
  const act = b.dataset.upd;
  b.disabled = true;
  try {
    const r = await api(`/api/models/${act}`, { method: "POST", body: { where: JSON.parse(b.dataset.where), model: b.dataset.model, rev: Number(b.dataset.rev) } });
    const { settings, ...u } = r;
    SET.updates = u;
    await takeSettings(settings, u.rev);
    toast(act === "accept" ? "Модель поставлена" : "Прежняя модель возвращена и закреплена");
  } catch (e) { toast(e.message); b.disabled = false; }
}

/* ------------------------------------------------------------ программа: версия, обновление, перезапуск */

// тема — на этом устройстве, без сохранения настроек сервера и без перезапуска
function viewPrefRender() {
  const box = $("viewPref");
  if (!box) return;
  const T = window.Theme;
  const theme = T ? `<h2 class="sub-h">Оформление</h2>
    <div class="seg" role="radiogroup" aria-label="Тема оформления">${["auto", "light", "dark"].map((v) =>
      `<label><input type="radio" name="themeOpt" value="${v}" ${T.get() === v ? "checked" : ""}><span>${T.NAMES[v]}</span></label>`).join("")}</div>
    <p class="hint">«Как в системе» — как настроено на телефоне или компьютере. Выбор действует на этом устройстве; тему можно сменить и значком в шапке.</p>` : "";
  box.innerHTML = theme;
}

async function renderSystem(first) {
  const box = $("sysBox");
  if (!box) return;
  let sys;
  try { sys = await api("/api/system"); } catch (e) {
    if (SET.restarting) { box.innerHTML = '<div class="set-notice warn">Программа перезапускается… страница обновится сама.</div>'; return; }
    box.innerHTML = `<div class="error">${esc(e.message)}</div>`; return;
  }
  SET.sys = sys;
  const v = sys.version;
  const st = sys.status || {};
  const running = st.state === "running" || sys.pending;
  const when = (iso) => (iso ? new Date(iso).toLocaleString("ru-RU") : "");
  const ver = v ? `<b>${esc(v.label || (v.commit || "").slice(0, 7))}</b> <span class="muted small">от ${esc(when(v.date))}</span>`
      + `${v.source === "stable" ? ' <span class="badge ok">прошла все тесты</span>' : ""}<div class="muted small">${esc(v.subject || "")}</div>`
      + ((v.changes || []).length ? `<details><summary class="small">Что изменилось в этой версии (${v.changes.length})</summary><ul class="commits">${v.changes.map((x) => `<li>${esc(x)}</li>`).join("")}</ul></details>` : "")
    : '<span class="muted">неизвестна</span>';
  const ch = SET.check;
  let upd = "";
  if (ch && ch.error) upd = `<div class="error">${esc(ch.error)}</div>`;
  else if (ch && ch.behind == null && ch.checking) upd = '<div class="set-notice">Служба на сервере проверяет обновления…</div>';
  else if (ch && ch.behind === 0) upd = '<div class="set-notice ok">Установлена последняя версия.</div>';
  else if (ch) upd = `<div class="set-notice warn"><b>Доступно обновление: ${ch.behind} ${plural(ch.behind, "изменение", "изменения", "изменений")}</b>
      <ul class="commits">${ch.commits.map((c) => `<li>${esc(c.title)} <span class="muted small">${esc(when(c.date))}</span></li>`).join("")}</ul></div>`;
  if (ch && ch.via === "server" && ch.checked_at && !ch.error) {  // репозиторий закрыт — проверяла служба на сервере
    upd += `<p class="muted small">Проверено сервером ${esc(new Date(ch.checked_at * 1000).toLocaleString("ru-RU"))}${ch.checking ? ", проверяю заново…" : ""}</p>`;
  }
  const stText = { running: "выполняется", done: "выполнено", failed: "ошибка", idle: "" }[st.state] || "";
  const typed = $("ghToken") ? $("ghToken").value : "";
  box.innerHTML = `<h2>Версия и обновление</h2>
    ${!sys.control ? `<div class="set-notice warn">Обновление и перезапуск из браузера ещё не включены. На сервере один раз выполните:<br>
      <code>sudo bash /opt/ai-council/ai-council/deploy/web-control.sh install</code><br>
      <span class="small">Это включит службу, которая выполняет кнопки ниже, и даст веб-интерфейсу право сохранять настройки.</span></div>` : ""}
    <div class="sys-grid">
      <div><div class="muted small">Установленная версия</div>${ver}</div>
      <div class="sys-btns">
        <button type="button" class="btn" id="sysCheck">Проверить обновления</button>
        <button type="button" class="btn primary" id="sysUpdate" ${!sys.control || running ? "disabled" : ""}>Обновить программу</button>
        <button type="button" class="btn" id="sysRestart" ${!sys.control || running ? "disabled" : ""}>Перезапустить</button>
        ${v && v.previous ? `<button type="button" class="btn" id="sysRollback" ${!sys.control || running ? "disabled" : ""} title="Вернуть версию, стоявшую до последнего обновления">Вернуть прошлую версию</button>` : ""}
      </div>
    </div>
    ${upd}
    ${st.action ? `<div class="sys-status"><b>${{ update: "Обновление", restart: "Перезапуск", backup: "Резервная копия", rollback: "Возврат прошлой версии" }[st.action] || st.action}:</b> ${stText}
      ${st.at ? `<span class="muted small">${esc(when(st.at))}</span>` : ""}${st.message && st.state === "failed" ? `<div class="bad-text">${esc(st.message)}</div>` : ""}</div>` : ""}
    ${sys.log ? `<details ${running || st.state === "failed" ? "open" : ""}><summary class="small">Журнал</summary><pre class="sys-log">${esc(sys.log)}</pre></details>` : ""}
    <p class="muted small">Обновление: программа скачивает новую версию, пересобирается и перезапускается (обычно 1–5 минут).
      Приходят только версии, прошедшие все тесты на GitHub (ветка stable): если тесты упали, обновление не появится.
      Ваши настройки, отчёты и архив сохраняются. Идущие заседания прервутся — обновляйте, когда совет не заседает.
      Что-то пошло не так после обновления — «Вернуть прошлую версию» ставит предыдущую (настройки и архив не трогаются).</p>
    ${githubBlock(sys, v)}
    <h2>Журналы для разбора ошибок</h2>
    <p class="muted small">Журнал программы и прерванные заседания одним архивом — его можно прислать для разбора.
      Ключи и пароли в журналах скрываются; вопросы и ответы моделей — внутри. Журнал отдельного заседания —
      в его «Журнале событий».</p>
    <a class="btn" href="/api/diagnostics"><svg class="ic" aria-hidden="true"><use href="#i-file"/></svg>Скачать журналы программы</a>
    <div id="failedList" class="small" style="margin-top:.6rem"></div>
    <h2>Резервные копии всего</h2>
    <p class="muted small">Каждую ночь (около 3:30 по времени сервера) служба на сервере сохраняет ключи, настройки, логотип,
      архив заседаний и проекты закупки — хранятся последние 14 копий. Скачайте копию себе на компьютер: с ней программу
      можно восстановить на любом сервере (<code>sudo bash /opt/ai-council/ai-council/deploy/web-control.sh restore backups/ИМЯ</code>).
      В копии — ключи: храните её как пароль.</p>
    <div id="fullBackups" class="small muted">Загружаю список…</div>
    <button type="button" class="btn" id="backupNow" ${!sys.control || running ? "disabled" : ""}>Сделать копию сейчас</button>
    <h2>Резервные копии настроек</h2>
    <p class="muted small">Перед каждым сохранением прежняя версия config.yaml сохраняется — можно вернуть.</p>
    <div id="backups"><button type="button" class="link" id="showBackups">Показать копии</button></div>`;
  sectionize(box);  // каждый раздел — своим листом
  if (typed && $("ghToken")) $("ghToken").value = typed;  // опрос состояния перерисовывает блок — введённое не теряем
  $("ghSave").addEventListener("click", saveGithubToken);
  if ($("ghDel")) $("ghDel").addEventListener("click", deleteGithubToken);
  $("sysCheck").addEventListener("click", () => checkVersion(true));
  $("sysUpdate").addEventListener("click", () => requestAction("update"));
  $("sysRestart").addEventListener("click", () => requestAction("restart"));
  if ($("sysRollback")) $("sysRollback").addEventListener("click", () => requestAction("rollback"));
  $("showBackups").addEventListener("click", showBackups);
  $("backupNow").addEventListener("click", backupNow);
  loadFullBackups();
  loadFailed();
  if (first && v && !SET.check) checkVersion(false);
  if (running && !SET.poll) startPolling();
  if (!running && SET.poll && !SET.restarting) { clearInterval(SET.poll); SET.poll = null; }
}

// ключ доступа к закрытому репозиторию: по нему сервер скачивает обновления и проверяет новые версии
function githubBlock(sys, v) {
  const g = sys.github || {};
  const m = /github\.com[:/]([^/]+\/[^/.]+?)(?:\.git)?\/?$/.exec((v && v.remote) || "");
  const repo = m ? m[1] : "репозиторий программы";
  const k = sys.deploy_key;
  const server = !k
    ? `<p class="muted small">Ключ сервера появится после обновления программы: служба на сервере создаст его сама.</p>`
    : k.via === "ssh" && k.ok !== false
      ? `<div class="set-notice ok">Сервер получает обновления по своему ключу.</div>`
      : `<p class="muted small">Ключ сервера создан. Чтобы сервер получал обновления из закрытого репозитория, его подключают
          на GitHub: репозиторий <b>${esc(repo)}</b> → Settings → Deploy keys → Add deploy key (без права записи).
          Пока репозиторий открыт, это не нужно.</p>`;
  const state = g.set
    ? `<div class="set-notice ok">Ключ сохранён (…${esc(g.tail)})${g.source === "env" ? " — задан в .env на сервере" : ""}.
        Сервер скачивает обновления с ним.</div>`
    : "";
  return `<h2>Доступ к закрытому репозиторию</h2>
    <p class="muted small">Если репозиторий программы на GitHub закрыт, сервер скачивает обновления по своему ключу —
      служба создаёт его сама. Ключ даёт только чтение: изменить программу на GitHub с ним нельзя.</p>
    ${server}
    ${k ? `<details class="small"><summary>Ключ сервера</summary><p class="muted">Отпечаток: <code class="key-text">${esc(k.fingerprint)}</code>.
      Открытая часть (её можно показывать):</p><pre class="sys-log key-text">${esc(k.public)}</pre></details>` : ""}
    <details class="small" ${g.set ? "open" : ""}><summary>Ключ доступа GitHub вместо ключа сервера</summary>
    <p class="muted">Нужен ключ только на чтение одного репозитория: github.com → Settings → Developer settings →
      Personal access tokens → Fine-grained tokens → Generate new token. В нём: Repository access — Only select
      repositories → <b>${esc(repo)}</b>; Permissions → Contents: Read-only. Когда срок ключа истечёт, проверка
      обновлений скажет об этом — создайте новый и сохраните здесь.</p>
    ${state}
    <div class="gh-token">
      <input type="password" id="ghToken" placeholder="github_pat_…" autocomplete="off" autocapitalize="none"
        spellcheck="false" aria-label="Ключ доступа GitHub" ${!sys.control ? "disabled" : ""}>
      <button type="button" id="ghSave" ${!sys.control ? "disabled" : ""}>${g.set ? "Заменить ключ" : "Сохранить ключ"}</button>
      ${g.set && g.source === "site" ? '<button type="button" class="btn" id="ghDel">Удалить ключ</button>' : ""}
    </div>
    <p class="muted">Ключ хранится только на вашем сервере и обратно на страницу не выводится.</p></details>`;
}

async function saveGithubToken() {
  const inp = $("ghToken");
  const token = (inp.value || "").trim();
  if (!token) { notice("Вставьте ключ в поле — он начинается с github_pat_.", "warn"); inp.focus(); return; }
  $("ghSave").disabled = true;
  try {
    const r = await api("/api/system/github-token", { method: "POST", body: { token } });
    inp.value = "";
    notice(`Ключ сохранён и проверен: GitHub открывает ${esc(r.repo)} по нему.${r.warning ? `<br>${esc(r.warning)}` : ""}`, r.warning ? "warn" : "ok");
    SET.check = null;
    await renderSystem(false);
    checkVersion(true);
  } catch (e) {
    notice(esc(e.message), "bad");
    if ($("ghSave")) $("ghSave").disabled = false;
  }
}

async function deleteGithubToken() {
  if (!(await ask({ title: "Удалить ключ доступа?", html: "<p>Если репозиторий закрыт, сервер не сможет скачивать обновления, пока вы не сохраните новый ключ.</p>", ok: "Удалить", danger: true }))) return;
  try {
    await api("/api/system/github-token", { method: "DELETE" });
    notice("Ключ удалён.", "ok");
    SET.check = null;
    await renderSystem(false);
  } catch (e) { notice(esc(e.message), "bad"); }
}

async function loadFullBackups() {
  const box = $("fullBackups");
  if (!box) return;
  try {
    const r = await api("/api/system/backups");
    const size = (b) => (b >= 1e9 ? `${(b / 1e9).toFixed(1)} ГБ` : `${Math.max(1, Math.round(b / 1e6))} МБ`);
    box.innerHTML = (r.items.length ? `<ul class="backup-list">${r.items.map((x) => `<li>${esc(new Date(x.at * 1000).toLocaleString("ru-RU"))}, ${size(x.size)}
        ${x.readable ? `· <a href="/api/system/backups/${encodeURIComponent(x.name)}">скачать</a>` : "· <span class=\"muted\">нет доступа на чтение</span>"}</li>`).join("")}</ul>`
      : `<p>${r.visible ? "Копий пока нет — первая появится этой ночью или по кнопке ниже." : "Папка копий появится после обновления программы и первой копии."}</p>`)
      + (r.log ? `<details><summary>Журнал копий</summary><pre class="sys-log">${esc(r.log)}</pre></details>` : "");
  } catch (e) { box.textContent = e.message; }
}

async function backupNow() {
  try {
    await api("/api/system/backup", { method: "POST" });
    notice("Делаю резервную копию — обычно меньше минуты. Список обновится сам.", "warn");
    startPolling();
    setTimeout(loadFullBackups, 15000);
    setTimeout(loadFullBackups, 45000);
  } catch (e) { notice(esc(e.message), "bad"); }
}

async function checkVersion(force, again = 0) {
  try { SET.check = await api(`/api/system/check${force ? "?force=1" : ""}`); }
  catch (e) { SET.check = { error: e.message }; }
  // репозиторий закрыт: проверяет служба на сервере — спросим ещё раз, когда она закончит
  if (SET.check && SET.check.checking && again < 10) setTimeout(() => checkVersion(false, again + 1), 6000);
  $("updDot").hidden = !(SET.check && SET.check.behind > 0);
  if (SET.tab === "system" && view === "settings") renderSystem(false);
}

async function requestAction(action) {
  const TXT = {
    update: ["Обновить программу?", "Она скачает новую проверенную версию, пересоберётся и перезапустится (1–5 минут). Идущие заседания прервутся.", "Обновить"],
    restart: ["Перезапустить программу?", "Идущие заседания прервутся.", "Перезапустить"],
    rollback: ["Вернуть прошлую версию?", "Программа вернётся к версии, стоявшей до последнего обновления, пересоберётся и перезапустится (1–5 минут). Настройки, отчёты и архив не меняются. Идущие заседания прервутся.", "Вернуть"],
  }[action];
  if (!(await ask({ title: TXT[0], html: `<p>${esc(TXT[1])}</p>`, ok: TXT[2] }))) return;
  try {
    await api(`/api/system/${action}`, { method: "POST" });
    SET.restarting = true;
    notice(action === "update" ? "Обновление запущено. Страница обновится сама, когда программа перезапустится."
      : action === "rollback" ? "Возвращаю прошлую версию. Страница обновится сама, когда программа перезапустится." : "Перезапуск…", "warn");
    startPolling();
    renderSystem(false);
  } catch (e) { notice(esc(e.message), "bad"); }
}

function startPolling() {
  if (SET.poll) clearInterval(SET.poll);
  let sawDown = false;
  const t0 = Date.now();
  SET.poll = setInterval(async () => {
    try {
      const sys = await api("/api/system");
      const st = sys.status || {};
      if (sys.pending && st.state !== "running" && Date.now() - t0 > 60000) {
        notice("Заявка ждёт больше минуты — похоже, служба на сервере не включена. Выполните на сервере один раз: "
          + "<code>sudo bash /opt/ai-council/ai-council/deploy/web-control.sh install</code> — заявка выполнится сразу после этого.", "warn");
      }
      if (sawDown || (SET.restarting && st.state === "done")) {
        clearInterval(SET.poll); SET.poll = null;
        if (st.state === "failed") { SET.restarting = false; notice("Операция завершилась с ошибкой — подробности в журнале ниже.", "bad"); renderSystem(false); return; }
        // после обновления, перезапуска или возврата версии — на главный экран, а не обратно в «Настройки»
        try { if (sawDown || SET.restarting) sessionStorage.setItem("afterRestart", st.action || "restart"); } catch { /* приватный режим */ }
        try { history.replaceState(null, "", location.pathname + location.search); } catch { /* останемся где были */ }
        location.reload();
        return;
      }
      if (st.state === "failed") { clearInterval(SET.poll); SET.poll = null; SET.restarting = false;
        notice("Операция завершилась с ошибкой — подробности в журнале ниже.", "bad"); }
      if (SET.tab === "system" && view === "settings") renderSystem(false);
    } catch {
      sawDown = true;  // веб-интерфейс перезапускается
      if (SET.tab === "system" && view === "settings") $("sysBox").innerHTML = '<div class="set-notice warn">Программа перезапускается… страница обновится сама.</div>';
    }
  }, 3000);
}

async function loadFailed() {
  try {
    const r = await api("/api/diagnostics/failed");
    const box = $("failedList");
    if (!box) return;
    const st = { error: "ошибка", crash: "сбой программы", cancelled: "остановлено" };
    box.innerHTML = r.items.length ? `<b>Прерванные заседания</b><ul class="backups">${r.items.map((f) => `<li>
      ${esc(f.saved_at.replace("T", " ").slice(0, 16))}, ${esc(st[f.status] || f.status)}: ${esc(f.question.slice(0, 80))}
      <div class="muted">${esc(f.error.slice(0, 160))}</div>
      <a href="/api/sessions/${encodeURIComponent(f.id)}/diagnostics">журнал</a></li>`).join("")}</ul>` : "";
  } catch { /* не важно */ }
}

async function showBackups() {
  try {
    const r = await api("/api/settings/backups");
    if (!r.items.length) { $("backups").innerHTML = '<span class="muted small">Копий пока нет.</span>'; return; }
    const label = (n) => { const m = n.match(/config-(\d{4})(\d{2})(\d{2})-(\d{2})(\d{2})(\d{2})/); return m ? `${m[3]}.${m[2]}.${m[1]} ${m[4]}:${m[5]}:${m[6]}` : n; };
    $("backups").innerHTML = `<ul class="backups">${r.items.slice(0, 20).map((n) => `<li>${esc(label(n))}
      <button type="button" class="link" data-restore="${esc(n)}" ${SET.writable ? "" : "disabled"}>Вернуть</button></li>`).join("")}</ul>`;
    for (const b of $("backups").querySelectorAll("[data-restore]")) {
      b.addEventListener("click", async () => {
        if (!(await ask({ title: "Вернуть настройки?", html: `<p>Настройки от ${esc(label(b.dataset.restore))} заменят текущие. Копия текущих тоже сохранится.</p>`, ok: "Вернуть" }))) return;
        try { await api(`/api/settings/restore/${encodeURIComponent(b.dataset.restore)}`, { method: "POST" });
          notice("Настройки возвращены.", "ok"); await openSettings("system");
        } catch (e) { notice(esc(e.message), "bad"); }
      });
    }
  } catch (e) { $("backups").innerHTML = `<div class="error">${esc(e.message)}</div>`; }
}

/* ------------------------------------------------------------ вкладки и вход */

$("setTabs").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-tab]");
  if (!b) return;
  go(`#/settings/${b.dataset.tab}`);
  settingsRoute(b.dataset.tab);
});
$("setBack").addEventListener("click", () => { go("#/settings"); settingsRoute(""); });
window.addEventListener("resize", () => { if (view === "settings" && SET.data) $("setTitle").textContent =
  !SET.query && !$("settings").classList.contains("at-list") && window.matchMedia("(max-width: 899px)").matches ? SET_TAB_NAME[SET.tab] : "Настройки"; });
let setSearchTimer = null;
if ($("setSearch")) $("setSearch").addEventListener("input", () => {
  clearTimeout(setSearchTimer);
  setSearchTimer = setTimeout(() => {
    const q = $("setSearch").value.trim();
    SET.query = q.length >= 2 ? q : "";
    renderSettings();
  }, 250);
});
$("settingsBtn").addEventListener("click", () => {
  if (view === "settings") { go("#/settings"); settingsRoute(""); return; }
  openSettings();
});
window.addEventListener("beforeunload", (e) => {
  if (view === "settings" && SET.data && JSON.stringify(SET.data) !== SET.orig) { e.preventDefault(); e.returnValue = ""; }
});
// раз в сессию — тихо проверить, нет ли новой версии (точка на кнопке «Настройки»)
setTimeout(async () => {
  try {
    const sys = await api("/api/system");
    if (sys.version) await checkVersion(false);
  } catch { /* без проверки */ }
}, 4000);

// пик памяти последних сборок отчётов — по нему подбирать предел reports_memory_mb
async function loadReportPeaks() {
  let r;
  try { r = await api("/api/reports/memory"); } catch { return; }
  const el = document.getElementById("reportPeaks");
  if (!el || !r || !r.count) return;
  el.textContent = `Сборка отчётов: пик памяти за последние ${r.count} — до ${r.max_mb} МБ (обычно ${r.median_mb} МБ)` +
    (r.killed ? `; остановлено по пределу: ${r.killed}` : "") + ". Предел стоит держать выше пика с запасом.";
}
