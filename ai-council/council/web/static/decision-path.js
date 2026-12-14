/* Путь к решению (этап К1, проба): под итогом «Дебатов» — что решили и почему, простым списком.
   Сверху — итог и его статус простыми словами; дальше варианты по местам голосования: сколько судей поставили
   первым, выполнены ли обязательные условия, главное замечание, что стало с вариантом и какие его мысли вошли
   в ответ. Строится только из того, что уже есть на экране заседания (вживую и из архива): у сервера ничего не
   запрашивает и ничего не пересчитывает. Основа ответа и статус — с экрана решения (council/decision.py); старые
   заседания без него — по записи итога. Победитель на клиенте не переназначается: если записанный итог нарушает
   установленное условие, блок пишет «Расхождение в данных». Текст моделей — только через textContent.
   Включается на устройстве: «Настройки → Программа → Путь к решению (проба)». */
(() => {
  "use strict";

  // ------------------------------------------------------------------ включение (на этом устройстве)
  const FLAG = "ideaMap";  // ключ прежней «Карты идей»: кто её включил, сразу видит новый вид
  const root = document.documentElement;
  function flagOn() { try { return localStorage.getItem(FLAG) === "on"; } catch { return false; } }
  function setFlag(on) {
    try { localStorage.setItem(FLAG, on ? "on" : "off"); } catch { /* приватный режим: до перезагрузки */ }
    root.dataset.decisionPath = on ? "on" : "off";
  }
  root.dataset.decisionPath = flagOn() ? "on" : "off";

  // ------------------------------------------------------------------ данные из состояния заседания
  const arr = (a) => (Array.isArray(a) ? a : []);
  const str = (v) => (typeof v === "string" ? v : "");
  const num = (v) => (typeof v === "number" && isFinite(v) ? v : null);
  const MODES = new Set(["debate"]);  // этап К1 — «Дебаты»; остальные режимы — следующими шагами
  const finished = (s) => !!(s && s.id && s.done && !s.error && !s.paused && s.verdict);
  const DECISIONS = ["included", "rejected", "deferred", "not_addressed"];
  const COND_RU = { fail: "нет", unknown: "неизвестно", conflict: "спорно" };
  const plural = (n, one, few, many) => {
    const m10 = n % 10, m100 = n % 100;
    return m10 === 1 && m100 !== 11 ? one : m10 >= 2 && m10 <= 4 && (m100 < 10 || m100 >= 20) ? few : many;
  };

  // главное замечание: нарушение условия — первым; дальше то, что повторили другие рецензенты (общие основы слов),
  // затем замечание самого строгого рецензента (ниже средний балл варианту)
  const STOP = new Set(["этот", "этого", "этой", "этим", "также", "может", "можно", "нужно", "более", "менее", "очень",
    "только", "через", "между", "после", "перед", "когда", "чтобы", "если", "который", "которая", "которые", "будет",
    "есть", "нет", "вариант", "варианта", "варианте", "решение", "решения", "для", "без", "при", "что", "как", "это",
    "все", "всё", "так", "его", "она", "они", "или", "the", "and", "that", "with", "this", "from"]);
  const stems = (t) => new Set((t.toLowerCase().match(/[\p{L}\p{N}]{4,}/gu) || [])
    .filter((w) => !STOP.has(w)).map((w) => w.slice(0, 5)));
  const VIOL = /^\s*VIOLATES\s+(R\d+)\s*[:—–-]?\s*([\s\S]*)$/i;

  function mainObjection(list, title) {
    if (!list.length) return null;
    const own = stems(title);  // слова из названия варианта есть почти в каждом замечании — сходства не дают
    const st = list.map((o) => new Set([...stems(o.text)].filter((w) => !own.has(w))));
    const scored = list.map((o, i) => {
      const echo = new Set();
      list.forEach((p, j) => {
        if (p.reviewer === o.reviewer) return;
        let common = 0;
        for (const w of st[i]) if (st[j].has(w)) common += 1;
        const union = st[i].size + st[j].size - common;
        if (common >= 2 && common / union >= 0.3) echo.add(p.reviewer);
      });
      return { o, i, echo: echo.size };
    });
    scored.sort((a, b) => (b.o.violates ? 1 : 0) - (a.o.violates ? 1 : 0) || b.echo - a.echo
      || (a.o.score ?? 99) - (b.o.score ?? 99) || a.i - b.i);
    return { ...scored[0].o, echo: scored[0].echo };
  }

  function adapt(s) {
    if (!finished(s) || !MODES.has(s.mode)) return null;
    const v = s.verdict || {};
    const props = s.proposals || {};
    const all = Object.keys(props).filter((l) => l && l !== "?" && props[l]);
    if (!all.length) return null;
    const valid = (l) => typeof l === "string" && all.includes(l);
    const titleOf = (l) => str((props[l] || {}).title).trim() || `Вариант ${l}`;

    // порядок — места голосования; без голосов — по меткам
    const tally = arr(s.tally).filter((r) => r && valid(r.label));
    const order = [...tally.map((r) => r.label), ...all.filter((l) => !tally.some((r) => r.label === l)).sort()];
    const trow = Object.fromEntries(tally.map((r, i) => [r.label, { ...r, place: i + 1 }]));

    // обязательные условия по вариантам (этап Г1)
    const condItems = arr((s.conditions || {}).items);
    const copts = (s.conditions || {}).options || {};
    const hasCond = condItems.length > 0;
    // правила выбора по условиям выключены в настройках — нарушение показывается, но вариант не отбрасывает
    const ruled = (s.conditions || {}).enforced !== false;
    const condText = Object.fromEntries(condItems.map((c) => [str(c && c.id), str(c && c.text)]));
    const cond = (l) => {
      if (!hasCond) return { state: "none", text: "" };
      const e = copts[l] || {};
      const state = ["pass", "fail", "unknown", "conflict"].includes(e.status) ? e.status : "missing";
      const bad = Object.entries(e.items || {}).filter(([, x]) => x && x.status !== "pass" && COND_RU[x.status])
        .sort(([, a], [, b]) => (b.status === "fail") - (a.status === "fail"))
        .map(([id, x]) => {
          const q = arr(x.quotes)[0];
          return `«${condText[id] || id}» — ${COND_RU[x.status]}${q ? `: «${str(q)}»` : ""}`;
        });
      return { state, text: bad.slice(0, 2).join("; ") + (bad.length > 2 ? ` и ещё ${bad.length - 2}` : "") };
    };

    // замечания рецензентов: точное совпадение метки; средний балл рецензента варианту — для выбора главного
    const objections = Object.fromEntries(all.map((l) => [l, []]));
    let objTotal = 0;
    for (const [rv, cs] of Object.entries(s.critiques || {}).sort(([a], [b]) => a.localeCompare(b))) {
      for (const r of arr(cs && cs.reviews)) {
        if (!valid(r && r.label)) continue;
        const sc = Object.values((r && r.scores) || {}).map(num).filter((x) => x !== null);
        const score = sc.length ? sc.reduce((a, b) => a + b, 0) / sc.length : null;
        for (const w of arr(r.weaknesses)) {
          const raw = str(w).trim();
          if (!raw) continue;
          const m = raw.match(VIOL);
          const text = m ? `нарушает ${m[1].toUpperCase()}${condText[m[1].toUpperCase()] ? ` «${condText[m[1].toUpperCase()]}»` : ""}`
            + (m[2].trim() ? `: ${m[2].trim()}` : "") : raw;
          objections[r.label].push({ reviewer: rv, text, violates: !!m, score });
          objTotal += 1;
        }
      }
    }

    // мысли из других вариантов и решение председателя по каждой (этап Д3)
    const seen = new Map();
    for (const i of arr(s.ideas)) if (str(i && i.id)) seen.set(i.id, (seen.get(i.id) || 0) + 1);
    const ideas = arr(s.ideas).map((i) => {
      const id = str(i && i.id);
      const label = valid(i && i.label) ? i.label : null;
      const text = str(i && i.idea).trim();
      return {
        id, label, text, reason: str(i && i.reason).trim(),
        decision: DECISIONS.includes(i && i.decision) ? i.decision : "not_addressed",
        // к варианту — только однозначное: есть метка, свой номер и текст; иначе «источник не установлен»
        attach: !!(label && id && seen.get(id) === 1 && text),
      };
    });

    // итог: с экрана решения; старые заседания — по записи итога
    const d = s.decision && s.decision.kind === "council" && s.decision.status ? s.decision : null;
    let status;
    let leaders = [];
    const chairDown = !!v.unfinished || /^(Председатель не ответил|Ответ председателя не прошёл)/.test(str(v.why));
    const chairBad = /^ответ председателя/i.test(str(v.unfinished)) || /^Ответ председателя/.test(str(v.why));  // B-04
    if (d) {
      status = d.status;  // final | preliminary | none_fit | unfinished
      leaders = arr(d.leader).filter(valid);
    } else if (v.acceptable === false) status = "none_fit";
    else {
      status = chairDown ? "preliminary" : "final";
      if (valid(v.winner)) leaders = [v.winner];
    }
    let clash = [];
    if ((status === "final" || status === "preliminary") && (!leaders.length || (ruled && leaders.some((l) => cond(l).state === "fail")))) {
      clash = ruled ? leaders.filter((l) => cond(l).state === "fail") : [];
      status = "inconsistent";  // запись противоречит условиям или основы нет — победу не показываем
      leaders = [];
    }
    const tie = leaders.length > 1;
    const basis = leaders.length === 1 ? leaders[0] : null;
    const conditional = !!basis && ["unknown", "conflict", "missing"].includes(cond(basis).state);
    const inputs = basis || tie
      ? ideas.filter((x) => x.attach && x.decision === "included" && !leaders.includes(x.label)) : [];

    const head = status === "inconsistent" ? ["bad", "Расхождение в данных"]
      : status === "none_fit" ? ["bad", "Ни один вариант не подходит"]
      : status === "unfinished" ? ["bad", "Проверка не завершена"]
      : tie ? ["warn", "Ничья — выбор не сделан"]
      : conditional ? ["warn", "Условный выбор"]
      : status === "preliminary" ? ["warn", "Предварительный итог"] : ["ok", "Окончательный итог"];
    const answer = status === "inconsistent"
      ? (clash.length ? `Выбран ${clash.join(" и ")}, но он нарушает обязательное условие — см. протокол`
        : "Основа ответа не указана — см. протокол")
      : basis ? titleOf(basis)
      : tie ? leaders.map((l) => `${l} «${titleOf(l)}»`).join(" и ") + " — поровну"
      : status === "none_fit" ? "Ни один вариант не подходит"
      : str(d && d.head) || "См. протокол заседания";

    // почему такой статус — словами экрана решения; у старых заседаний — из записи итога
    let reasons = d ? arr(d.reasons).map(str).filter(Boolean) : [];
    if (!d && status === "preliminary" && chairDown) reasons = [`${chairBad ? "Ответ председателя не прошёл проверку" : "Председатель не ответил"} — показан лидер голосования без итогового разбора.`];
    if (!d && status === "none_fit") reasons = arr(v.decisive_defects).map(str).filter(Boolean).slice(0, 3);
    if (conditional && !reasons.length) reasons = [`У основы ответа не подтверждено: ${cond(basis).text || "обязательные условия"}.`];
    const changes = d ? arr(d.changes).map((c) => str(c && c.text)).filter(Boolean) : [];

    const basisPlace = basis && trow[basis] ? trow[basis].place : null;
    const coLead = arr(s.coLeaders).filter(valid);
    const rows = order.map((l) => {
      const t = trow[l] || null;
      const c = cond(l);
      const own = ideas.filter((x) => x.attach && x.label === l);
      let role;
      if (status === "inconsistent" && clash.includes(l)) role = ["bad", "Председатель выбрал его, но вариант нарушает обязательное условие"];
      else if (tie && leaders.includes(l)) role = ["warn", "Делит первое место — выбор не сделан"];
      else if (l === basis) role = conditional ? ["warn", "Выбран условно — основа ответа"]
        : status === "preliminary" ? ["warn", "Выбран предварительно — основа ответа"] : ["ok", "Выбран — основа ответа"];
      else if (c.state === "fail" && ruled) role = ["bad", "Отброшен: нарушает обязательное условие"];
      else if (status === "none_fit") role = ["bad", "Не рекомендован"];
      else if (basisPlace && t && t.place < basisPlace) {
        role = ["warn", `Выше по голосам, но председатель выбрал ${basis}`];
      } else role = ["plain", t && (basis || tie) ? "Проиграл по голосам" : "Не выбран"];
      const votes = t && num(t.ballots) ? `первым поставили ${num(t.first_places) ?? 0} из ${t.ballots} ${plural(t.ballots, "судьи", "судей", "судей")}`
        + (coLead.length > 1 && coLead.includes(l) ? ` · поровну с ${coLead.filter((x) => x !== l).join(", ")}` : "")
        : "";
      return {
        label: l, title: titleOf(l), author: s.authors && s.authors[l] != null ? str(s.authors[l]) : "",
        place: t ? t.place : null, votes, cond: c, role,
        deviation: role[1].startsWith("Выше по голосам") ? str(v.deviation).trim() : "",
        revised: !!(s.revised || {})[l],
        keptFrom: valid((s.kept || {})[l]) && s.kept[l] !== l ? s.kept[l] : null,
        main: mainObjection(objections[l], titleOf(l)), objections: objections[l],
        ideasIn: own.filter((x) => x.decision === "included" && (basis || tie) && !leaders.includes(l)),
        ideasOut: own.filter((x) => x.decision !== "included"),
      };
    });

    const voters = Object.keys(s.ballots || {}).length;
    const steps = [`${all.length} ${plural(all.length, "вариант", "варианта", "вариантов")}`,
      objTotal ? `${objTotal} ${plural(objTotal, "замечание", "замечания", "замечаний")}` : "",
      Object.values(s.revised || {}).filter(Boolean).length ? `доработано ${Object.values(s.revised || {}).filter(Boolean).length}` : "",
      voters ? `голосовали ${voters} ${plural(voters, "судья", "судьи", "судей")}` : "",
      chairDown ? (chairBad ? "ответ председателя не прошёл проверку" : "председатель не ответил") : "итог председателя"].filter(Boolean);
    return {
      session: s.id, status, head, answer, basis, leaders, tie, conditional, reasons, changes, steps, rows,
      inputs: inputs.map((x) => ({ label: x.label, title: titleOf(x.label), text: x.text, reason: x.reason })),
      unattached: ideas.filter((x) => !x.attach).length, hasCond,
    };
  }

  // ------------------------------------------------------------------ отрисовка
  const el = (tag, cls, text) => {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined) n.textContent = text;
    return n;
  };
  const btn = (cls, text, act, label) => {
    const b = el("button", cls, text);
    b.type = "button";
    if (label) b.setAttribute("aria-label", label);
    b.addEventListener("click", act);
    return b;
  };
  const lbl = (l) => el("span", "lbl", l);
  const fate = (x) => (x.decision === "not_addressed" ? `По мысли «${x.text}» председатель не ответил`
    : `Мысль «${x.text}» ${x.decision === "deferred" ? "отложена" : "не взята"}${x.reason ? `: ${x.reason}` : ""}`);
  const COND_LINE = { pass: ["ok", "✓", "Обязательные условия выполнены"], fail: ["bad", "✗", "Нарушает"],
    unknown: ["warn", "?", "Не подтверждено"], conflict: ["warn", "?", "Спорно"], missing: ["warn", "?", "Условия не проверялись"] };

  let cur = null;  // {s, sig, g, box, body, actions, open, focus}

  function dispose() {
    if (!cur) return;
    cur.body.replaceChildren();
    cur = null;
  }

  function update(s, actions = {}) {
    const box = document.getElementById("pathSec");
    const body = document.getElementById("pathBody");
    if (!box || !body) return false;
    const g = adapt(s);
    if (!g) { dispose(); return false; }
    const sig = JSON.stringify(g);
    if (cur && cur.s === s && cur.sig === sig) return true;
    const open = cur && cur.s === s ? cur.open : {};
    dispose();
    cur = { s, sig, g, box, body, actions, open, focus: "" };
    paint(cur);
    return true;
  }

  function paint(st) {
    const { g, actions } = st;
    const live = () => cur === st && (!actions.active || actions.active());
    const go = (fn) => () => { if (live()) fn(); };
    const toggle = (key) => go(() => { st.open[key] = !st.open[key]; st.focus = key; paint(st); });
    const wrap = el("div", "dp");

    wrap.append(el("p", "dp-steps", `Путь: ${g.steps.join(" → ")}`));

    // итог
    const top = el("div", "dp-top");
    top.dataset.tone = g.head[0];
    top.append(el("span", `badge ${g.head[0]}`, g.head[1]));
    const ans = btn("dp-answer", g.answer, go(() => actions.answer && actions.answer()), `${g.head[1]}: ${g.answer}. Перейти к полному ответу`);
    top.append(ans);
    if (g.reasons.length) {
      const ul = el("ul", "dp-reasons");
      for (const r of g.reasons.slice(0, 3)) ul.append(el("li", "", r));
      top.append(ul);
    }
    if (g.inputs.length) {
      top.append(el("div", "dp-h", "В ответ взято из других вариантов"));
      const ul = el("ul", "dp-inputs");
      for (const x of g.inputs) {
        const li = el("li", "dp-arrow");
        li.append(el("span", "dp-from", "← из"), lbl(x.label), el("span", "dp-quote", `«${x.text}»`));
        if (x.reason) li.append(el("small", "dp-why", x.reason));
        ul.append(li);
      }
      top.append(ul);
    }
    if (g.changes.length) {
      top.append(el("div", "dp-h", "Что может изменить выбор"));
      const ul = el("ul", "dp-changes");
      const all = !!st.open.changes;
      for (const c of all ? g.changes : g.changes.slice(0, 2)) ul.append(el("li", "", c));
      top.append(ul);
      if (g.changes.length > 2) {
        const more = btn("dp-more", all ? "Свернуть" : `Ещё ${g.changes.length - 2}`, toggle("changes"));
        more.dataset.k = "changes";
        more.setAttribute("aria-expanded", String(all));
        top.append(more);
      }
    }
    top.append(btn("dp-link", "Полный ответ ↓", go(() => actions.answer && actions.answer())));
    wrap.append(top);

    // варианты по местам
    wrap.append(el("h3", "dp-list-h", g.rows.some((r) => r.place) ? "Варианты по местам голосования" : "Варианты"));
    const ol = el("ol", "dp-rows");
    // сразу видны первые три и все, кто связан с итогом; остальные — по кнопке
    const keyRow = (r, i) => i < 3 || r.label === g.basis || g.leaders.includes(r.label) || r.ideasIn.length || r.role[0] !== "plain";
    const rest = g.rows.filter((r, i) => !keyRow(r, i)).length;
    const showAll = !!st.open.rest || rest < 2;
    for (const r of g.rows.filter((x, i) => showAll || keyRow(x, i))) {
      const li = el("li", "dp-row");
      li.dataset.tone = r.role[0];
      if (r.label === g.basis) li.dataset.basis = "1";
      const top = el("div", "dp-rhead");
      const place = el("span", "dp-place", r.place ? String(r.place) : "—");
      place.setAttribute("aria-label", r.place ? `${r.place}-е место` : "без места");
      const title = btn("dp-title", undefined, go(() => actions.proposal && actions.proposal(r.label)),
        `Вариант ${r.label}: ${r.title}. Открыть вариант`);
      title.append(lbl(r.label), el("span", "", r.title));
      top.append(place, title);
      li.append(top);
      const main = el("div", "dp-main");
      const meta = [r.author ? `предложил ${r.author}` : "", r.votes,
        r.keptFrom ? `исходная версия варианта ${r.keptFrom} — автор потом сменил подход` : "",
        r.revised ? "доработан после критики" : ""].filter(Boolean);
      if (meta.length) main.append(el("div", "dp-meta", meta.join(" · ")));
      if (r.cond.state !== "none") {
        const [tone, mark, word] = COND_LINE[r.cond.state];
        const c = el("div", `dp-cond ${tone}`);
        c.append(el("b", "", mark), el("span", "", r.cond.state === "pass" ? word : `${word}${r.cond.text ? `: ${r.cond.text}` : ""}`));
        main.append(c);
      }
      const role = el("div", `dp-role ${r.role[0]}`, r.role[1]);
      main.append(role);
      if (r.deviation) main.append(el("div", "dp-why", `Почему: ${r.deviation}`));
      for (const x of r.ideasIn) {
        const a = el("div", "dp-arrow out");
        a.append(el("span", "dp-from", "→ в ответ взята его мысль:"), el("span", "dp-quote", `«${x.text}»`));
        main.append(a);
      }
      for (const x of r.ideasOut.slice(0, 2)) {
        main.append(el("div", "dp-fate", fate(x)));
      }
      if (r.ideasOut.length > 2) main.append(el("div", "dp-fate", `…и ещё ${r.ideasOut.length - 2} — в полном ответе`));

      if (r.main) {
        const o = r.main;
        const head = `Главное замечание${r.revised ? " (к первой версии)" : ""}`
          + (o.echo ? ` · похожее у ещё ${o.echo} ${plural(o.echo, "рецензента", "рецензентов", "рецензентов")}` : "");
        const ob = btn("dp-obj", undefined, go(() => actions.review && actions.review(o.reviewer, r.label)),
          `${head}, рецензент ${o.reviewer}: ${o.text}. Открыть рецензию`);
        ob.append(el("small", "", `${head} — ${o.reviewer}`), el("span", "dp-clip", o.text));
        main.append(ob);
        if (r.objections.length > 1) {
          const key = `o${r.label}`;
          const open = !!st.open[key];
          const more = btn("dp-more", open ? "Свернуть замечания" : `Все замечания (${r.objections.length})`, toggle(key));
          more.dataset.k = key;
          more.setAttribute("aria-expanded", String(open));
          main.append(more);
          if (open) {
            const list = el("ul", "dp-objs");
            for (const x of r.objections) {
              const it = el("li");
              const b = btn("dp-obj-item", undefined, go(() => actions.review && actions.review(x.reviewer, r.label)),
                `Замечание ${x.reviewer}: ${x.text}. Открыть рецензию`);
              b.append(el("b", "", `${x.reviewer}: `), el("span", "", x.text));
              it.append(b);
              list.append(it);
            }
            main.append(list);
          }
        }
      }
      li.append(main);
      ol.append(li);
    }
    wrap.append(ol);
    if (rest >= 2) {
      const more = btn("dp-more", showAll ? "Свернуть" : `Показать остальные варианты (${rest})`, toggle("rest"));
      more.dataset.k = "rest";
      more.setAttribute("aria-expanded", String(showAll));
      wrap.append(more);
    }
    if (g.unattached) {
      wrap.append(el("p", "dp-note", `Ещё ${g.unattached} ${plural(g.unattached, "мысль", "мысли", "мыслей")} без указания варианта — в полном ответе`));
    }
    st.body.replaceChildren(wrap);
    // перерисовка заменяет кнопки — возвращаем фокус на ту, что нажали
    const k = st.focus;
    st.focus = "";
    if (k) [...st.body.querySelectorAll("[data-k]")].find((x) => x.dataset.k === k)?.focus();
  }

  window.DecisionPath = Object.freeze({ adapt, update, dispose, flagOn, setFlag });
})();
