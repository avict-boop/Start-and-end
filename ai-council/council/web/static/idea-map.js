/* Карта идей (этап К1, проба): итог «Дебатов» картой — какие были варианты, что им возразили и как появился вывод.
   Строится только из того, что уже есть на экране заседания (состояние после событий): ничего не запрашивает у
   сервера и ничего не пересчитывает. Кто основа итога и какой у него статус — с экрана решения (council/decision.py);
   старые заседания без него — по записи итога. Победителя на клиенте не переназначает: если запись противоречит
   обязательным условиям, карта пишет «Расхождение в данных» и не рисует победную стрелку.
   Включается на устройстве: «Настройки → Программа → Карта идей (проба)»; выключена — экран как раньше.
   Оформление — по руководству «Карта идей»; картинки — локальные, выбираются по словам из названия варианта.
   Текст моделей вставляется только через textContent. */
(() => {
  "use strict";

  // ------------------------------------------------------------------ включение (на этом устройстве)
  const FLAG = "ideaMap";
  const root = document.documentElement;
  function flagOn() { try { return localStorage.getItem(FLAG) === "on"; } catch { return false; } }
  function setFlag(on) {
    try { localStorage.setItem(FLAG, on ? "on" : "off"); } catch { /* приватный режим: до перезагрузки */ }
    root.dataset.ideaMap = on ? "on" : "off";
  }
  root.dataset.ideaMap = flagOn() ? "on" : "off";

  // ------------------------------------------------------------------ картинки: 15 рисунков 112×96, без скриптов
  const ART = {
    book: "<svg xmlns=\"http://www.w3.org/2000/svg\" viewBox=\"0 0 112 96\" aria-hidden=\"true\" fill=\"none\" stroke-linecap=\"round\" stroke-linejoin=\"round\" stroke-width=\"2.85\" stroke=\"#131d32\"><path fill=\"#128171\" d=\"M19 28 74 13l24 60-57 17Q34 91 31 83Z\"/><path fill=\"#fffdf4\" d=\"M34 78 87 63l8 8-54 16C34 90 28 81 34 78Z\"/><path fill=\"#6bd9b2\" d=\"M14 24Q12 18 20 17L73 5l18 58-55 16q-6 1-6 7Z\"/><path fill=\"none\" d=\"M24 16 42 77m-4 6 49-14\"/><path fill=\"#fffdf4\" d=\"m36 30 32-8 4 14-32 9Z\"/><path d=\"m45 36 19-5m-15 22 18-5\" fill=\"none\"/><g transform=\"rotate(34 85 55)\"><rect x=\"79\" y=\"18\" width=\"12\" height=\"54\" rx=\"2\" fill=\"#ffba31\"/><path d=\"m79 72 6 15 6-15Z\" fill=\"#ffefd8\"/><path d=\"M79 27h12m-6 6v37\"/><path d=\"m83 82 2 5 2-5Z\" fill=\"#131d32\"/><path d=\"M79 27v-6q0-3 3-3h6q3 0 3 3v6Z\" fill=\"#ff7555\"/></g></svg>",
    calendar: "<svg xmlns=\"http://www.w3.org/2000/svg\" viewBox=\"0 0 112 96\" aria-hidden=\"true\" fill=\"none\" stroke-linecap=\"round\" stroke-linejoin=\"round\" stroke-width=\"2.85\" stroke=\"#131d32\"><g transform=\"rotate(-10 58 50)\"><path fill=\"#d6492c\" d=\"m32 18 53 3 17 59H40Z\"/><path fill=\"#fffdf4\" d=\"M27 23h62L74 84H12Z\"/><path fill=\"#ff906d\" d=\"M27 21h63l-4 17H23Z\"/><path d=\"M14 72h63l-3 12H12Z\" fill=\"#ff906d\"/><path fill=\"none\" d=\"M38 28q-2-21 8-18 6 1 4 11m14 7q-2-21 8-18 6 1 4 11\" stroke-width=\"4\"/><path d=\"M28 48h5m7 0h5m7 0h5m8 0h5M25 59h5m6 0h5m8 0h5m7 0h5\" stroke-width=\"4\"/><path fill=\"none\" d=\"M57 45c15-14 25 6 6 9-10 1-12-8-2-13\" stroke=\"#fb543a\" stroke-width=\"3\"/></g></svg>",
    chat: "<svg xmlns=\"http://www.w3.org/2000/svg\" viewBox=\"0 0 112 96\" aria-hidden=\"true\" fill=\"none\" stroke-linecap=\"round\" stroke-linejoin=\"round\" stroke-width=\"2.85\" stroke=\"#131d32\"><path fill=\"#455eda\" d=\"M51 18Q16 15 12 40t15 28l-5 13 19-11q30 1 35-24T51 18Z\"/><path fill=\"#7e9afe\" d=\"M49 12Q13 10 10 34 7 55 26 62L21 76l19-12q31 1 35-24 2-23-26-28Z\"/><path d=\"M25 34q15-4 33-2m-33 12q12-3 19-1\" fill=\"none\"/><path d=\"M70 44q29-3 31 17 1 11-10 17l4 10-15-7q-26 2-32-13T70 44Z\" fill=\"#ffbf36\"/><path d=\"M70 40q29-3 31 17 1 11-10 17l4 9-15-6q-26 2-32-13T70 40Z\" fill=\"#ffe06f\"/><path d=\"M62 59h1m10 0h1m10-1h1\" stroke-width=\"4.6\"/></svg>",
    mail: "<svg xmlns=\"http://www.w3.org/2000/svg\" viewBox=\"0 0 112 96\" aria-hidden=\"true\" fill=\"none\" stroke-linecap=\"round\" stroke-linejoin=\"round\" stroke-width=\"2.85\" stroke=\"#131d32\"><g transform=\"rotate(11 55 48)\"><rect x=\"18\" y=\"20\" width=\"77\" height=\"56\" rx=\"6\" fill=\"#e68a25\"/><rect x=\"15\" y=\"16\" width=\"76\" height=\"55\" rx=\"6\" fill=\"#ffcb54\"/><path d=\"m16 69 29-29m45 29L60 40\" fill=\"none\"/><path d=\"M16 23q-1-7 5-7h64q6 0 6 7L58 49q-5 4-10 0Z\" fill=\"#fffdf4\"/><circle cx=\"88\" cy=\"21\" r=\"13\" fill=\"#ff6547\"/><path d=\"m86 17 3-2v12m-3 0h6\" stroke=\"#fff\"/><path d=\"M8 43h14M3 53h12\" stroke-width=\"3.5\"/></g></svg>",
    chart: "<svg xmlns=\"http://www.w3.org/2000/svg\" viewBox=\"0 0 112 96\" aria-hidden=\"true\" fill=\"none\" stroke-linecap=\"round\" stroke-linejoin=\"round\" stroke-width=\"2.85\" stroke=\"#131d32\"><g transform=\"rotate(-6 56 45)\"><rect x=\"14\" y=\"12\" width=\"84\" height=\"65\" rx=\"7\" fill=\"#455eda\"/><rect x=\"11\" y=\"8\" width=\"83\" height=\"65\" rx=\"7\" fill=\"#fffdf4\"/><path fill=\"#7e9afe\" d=\"M22 60V46h12v14Zm22 0V35h12v25Zm23 0V22h12v38Z\"/><path d=\"M21 35Q50 28 68 9m-9 0h10v10\" fill=\"none\" stroke=\"#fa6233\" stroke-width=\"4\"/></g></svg>",
    box: "<svg xmlns=\"http://www.w3.org/2000/svg\" viewBox=\"0 0 112 96\" aria-hidden=\"true\" fill=\"none\" stroke-linecap=\"round\" stroke-linejoin=\"round\" stroke-width=\"2.85\" stroke=\"#131d32\"><path d=\"M16 24 61 8l37 20-39 18Z\" fill=\"#fffdf4\"/><path d=\"m16 24 43 22v39L16 62Z\" fill=\"#ffcb54\"/><path d=\"M59 46 98 28v39L59 85Z\" fill=\"#e68a25\"/><path d=\"M31 18 73 39v13l10-5V34L42 14Z\" fill=\"#ffe280\"/><path d=\"m25 53 21 11m-21-3 12 6\" fill=\"none\"/></svg>",
    tag: "<svg xmlns=\"http://www.w3.org/2000/svg\" viewBox=\"0 0 112 96\" aria-hidden=\"true\" fill=\"none\" stroke-linecap=\"round\" stroke-linejoin=\"round\" stroke-width=\"2.85\" stroke=\"#131d32\"><g transform=\"rotate(-15 55 50)\"><path d=\"M14 42 66 18h26l9 29-65 34Z\" fill=\"#128171\"/><path d=\"M10 37 63 13h28l7 29-65 34Z\" fill=\"#6bd9b2\"/><circle cx=\"79\" cy=\"25\" r=\"5\" fill=\"#fffdf4\"/><path d=\"M80 24q15-22 23-8 6 11-6 15\" fill=\"none\"/><path d=\"m43 61 6-34\" stroke-width=\"4\"/><g fill=\"#fffdf4\"><circle cx=\"35\" cy=\"41\" r=\"5\"/><circle cx=\"58\" cy=\"45\" r=\"5\"/></g></g></svg>",
    bulb: "<svg xmlns=\"http://www.w3.org/2000/svg\" viewBox=\"0 0 112 96\" aria-hidden=\"true\" fill=\"none\" stroke-linecap=\"round\" stroke-linejoin=\"round\" stroke-width=\"2.85\" stroke=\"#131d32\"><path d=\"M42 63Q16 46 33 23q18-21 41-4t-5 45l-4 7H46Z\" fill=\"#ffcb54\"/><path fill=\"#fffdf4\" d=\"M46 67h19v12H46z\"/><path d=\"M49 79q6 10 13 0M45 74h21M54 67l-6-28q5 8 13 0l-3 28M39 33q3-9 10-10M13 34l6 2M23 10l7 6m58 1 6-6M87 40h11\" fill=\"none\"/></svg>",
    lens: "<svg xmlns=\"http://www.w3.org/2000/svg\" viewBox=\"0 0 112 96\" aria-hidden=\"true\" fill=\"none\" stroke-linecap=\"round\" stroke-linejoin=\"round\" stroke-width=\"2.85\" stroke=\"#131d32\"><g transform=\"rotate(-8 55 50)\"><path d=\"M66 58 98 80q-4 11-12 10L59 61Z\" fill=\"#455eda\"/><circle cx=\"47\" cy=\"38\" r=\"31\" fill=\"#7e9afe\"/><circle cx=\"47\" cy=\"38\" r=\"23\" fill=\"#fffdf4\"/><path d=\"M30 35q4-10 12-11M72 63l-6 8\" fill=\"none\"/></g></svg>",
    beaker: "<svg xmlns=\"http://www.w3.org/2000/svg\" viewBox=\"0 0 112 96\" aria-hidden=\"true\" fill=\"none\" stroke-linecap=\"round\" stroke-linejoin=\"round\" stroke-width=\"2.85\" stroke=\"#131d32\"><path fill=\"#fffdf4\" d=\"M40 11h32v10h-5v19l24 32q5 11-6 11H26q-10-1-4-12l23-31V21h-5Z\"/><path fill=\"#ff906d\" d=\"M35 53q8-6 20 1 8 7 22-1l14 19q5 11-6 11H26q-10-1-4-12Z\"/><path d=\"M44 21h23m-13 9h12m-7 8h7M26 37l-8-3M85 25l6-6\" fill=\"none\"/><g fill=\"#fffdf4\"><circle cx=\"41\" cy=\"68\" r=\"4\"/><circle cx=\"68\" cy=\"70\" r=\"3\"/></g></svg>",
    train: "<svg xmlns=\"http://www.w3.org/2000/svg\" viewBox=\"0 0 112 96\" aria-hidden=\"true\" fill=\"none\" stroke-linecap=\"round\" stroke-linejoin=\"round\" stroke-width=\"2.85\" stroke=\"#131d32\"><g transform=\"rotate(6 54 48)\"><path d=\"m30 70-9 12m53-12 8 12M27 77h49\" fill=\"none\" stroke-width=\"4\"/><rect x=\"25\" y=\"10\" width=\"65\" height=\"61\" rx=\"13\" fill=\"#128171\"/><rect x=\"20\" y=\"10\" width=\"62\" height=\"61\" rx=\"13\" fill=\"#6bd9b2\"/><rect x=\"28\" y=\"21\" width=\"46\" height=\"24\" rx=\"5\" fill=\"#fffdf4\"/><path d=\"M51 22v22m-9-29h17\"/><g fill=\"#ffe171\"><circle cx=\"35\" cy=\"57\" r=\"5\"/><circle cx=\"66\" cy=\"57\" r=\"5\"/></g></g></svg>",
    car: "<svg xmlns=\"http://www.w3.org/2000/svg\" viewBox=\"0 0 112 96\" aria-hidden=\"true\" fill=\"none\" stroke-linecap=\"round\" stroke-linejoin=\"round\" stroke-width=\"2.85\" stroke=\"#131d32\"><path d=\"m10 57 6-14 15-5 13-19h31l13 20 11 4 4 21-93 3Z\" fill=\"#ff906d\"/><path d=\"m39 37 8-13h23l9 13Z\" fill=\"#fffdf4\"/><path d=\"M58 24v13M43 47h6M4 51h13M7 60h8\"/><g fill=\"#131d32\"><circle cx=\"28\" cy=\"65\" r=\"12\"/><circle cx=\"84\" cy=\"65\" r=\"12\"/></g><g fill=\"#fffdf4\"><circle cx=\"28\" cy=\"65\" r=\"5\"/><circle cx=\"84\" cy=\"65\" r=\"5\"/></g></svg>",
    coin: "<svg xmlns=\"http://www.w3.org/2000/svg\" viewBox=\"0 0 112 96\" aria-hidden=\"true\" fill=\"none\" stroke-linecap=\"round\" stroke-linejoin=\"round\" stroke-width=\"2.85\" stroke=\"#131d32\"><g transform=\"rotate(-11 55 47)\"><ellipse cx=\"60\" cy=\"48\" rx=\"34\" ry=\"36\" fill=\"#e68a25\"/><circle cx=\"52\" cy=\"47\" r=\"36\" fill=\"#ffcb54\"/><circle cx=\"52\" cy=\"47\" r=\"27\" fill=\"none\"/><path d=\"m50 30 6 12 12 1-10 10 3 10-11-5-10 5 2-12-9-8 12-1Z\" fill=\"#fffdf4\"/><path d=\"m81 25 5-2m-2 12 6-2m-2 11h5m-5 11h5\" fill=\"none\"/></g></svg>",
    hall: "<svg xmlns=\"http://www.w3.org/2000/svg\" viewBox=\"0 0 112 96\" aria-hidden=\"true\" fill=\"none\" stroke-linecap=\"round\" stroke-linejoin=\"round\" stroke-width=\"2.85\" stroke=\"#131d32\"><path d=\"M14 34 56 9l42 25-4 7H17Z\" fill=\"#5cd2e6\"/><path d=\"M23 42h12v30H23zm27 0h12v30H50zm27 0h12v30H77Z\" fill=\"#fffdf4\"/><path d=\"M15 72h82v9H15Z\" fill=\"#267ea0\"/><circle cx=\"56\" cy=\"26\" r=\"6\" fill=\"#fffdf4\"/></svg>",
    flag: "<svg xmlns=\"http://www.w3.org/2000/svg\" viewBox=\"0 0 112 96\" aria-hidden=\"true\" fill=\"none\" stroke-linecap=\"round\" stroke-linejoin=\"round\" stroke-width=\"2.85\" stroke=\"#131d32\"><path d=\"M33 85 45 12\" stroke=\"#131d32\" stroke-width=\"7\"/><path d=\"M44 15Q58 3 78 14 87 19 97 14l-8 37Q76 55 65 49T38 51Z\" fill=\"#ffcb54\"/><path d=\"m55 31 6 6 15-14\" stroke=\"#131d32\" stroke-width=\"4\" fill=\"none\"/><path d=\"M19 84q15-9 37 1\" fill=\"#fffdf4\"/></svg>"
  };
  const artUrl = (name) => "data:image/svg+xml;charset=utf-8," + encodeURIComponent(ART[name] || ART.bulb);

  // слово в названии (или в начале описания) варианта → рисунок; нет совпадения — нейтральная лампочка
  const W = (s) => new RegExp("(?:^|[^\\p{L}\\p{N}])(?:" + s + ")", "giu");
  const ART_WORDS = {
    book: W("журнал|запис|документ|регламент|инструкц|книг|учебн|обучен|курс|знани|вики|wiki|справочн|протокол|библиотек|стандарт|правил|чек-?лист|checklist|manual|guide|docs"),
    calendar: W("календар|расписан|срок|дедлайн|недел|месяц|квартал|поэтапн|день|дня|дней|ежедневн|график работ|deadline|schedule|calendar|week"),
    chat: W("обсужд|встреч|совещ|созвон|разговор|общени|диалог|чат|переговор|консульт|обратн[а-я]* связ|отзыв|команд|собрани|мнени|интервью|опрос|meeting|discuss|chat|call"),
    mail: W("письм|почт|переписк|рассылк|e-?mail|уведомлен|сообщени|мессенджер|newsletter|mail"),
    chart: W("рост|аналитик|метрик|показател|статистик|отч[её]т|динамик|прогноз|продаж|маркетинг|kpi|дашборд|данны[хеймя]|рейтинг|growth|analytics|sales|data|metric"),
    box: W("склад|доставк|логистик|упаков|товар|поставк|посылк|коробк|хранени|запас|заказ|производств|завод|фабрик|контрактн|delivery|logistic|warehouse|supply"),
    tag: W("цен(?:а|ы|у|е|ой|ам|ами|ах|ообразован)|скидк|акци[яиюей]|тариф|прайс|бренд|маркиров|этикет|подписк|премиум|discount|pric|brand"),
    lens: W("провер|исследов|анализ|аудит|поиск|изучени|контрол|диагност|мониторинг|оценк|review|research|audit|search|check"),
    beaker: W("эксперимент|опыт|пилот|гипотез|лаборатор|прототип|тестиров|a\\/b|mvp|испытани|experiment|pilot|prototype"),
    train: W("поезд|железн|ржд|электричк|вокзал|рельс|train|rail"),
    car: W("автомоб|машин(?!н)|такси|водител|каршеринг|парковк|авто(?!ном|мат)|car|taxi|driv"),
    coin: W("деньг|денеж|бюджет|инвест|финанс|затрат|эконом|стоимост|доход|прибыл|кредит|налог|оплат|зарплат|бесплатн|дешев|money|budget|cost|invest|cheap|free"),
    hall: W("здани|офис|помещени|банк|государств|учреждени|музе|университет|суд|министерств|ведомств|администрац|office|bank|government"),
    bulb: W("иде[яиюей]|инновац|креатив|творч|мозгов|idea|innovat|creative"),
  };

  function pickArt(nodes) {
    const used = new Set();
    const out = {};
    const scored = nodes.map((n) => {
      const t = n.title.toLowerCase();
      const b = n.summary.slice(0, 400).toLowerCase();
      const sc = Object.entries(ART_WORDS)
        .map(([k, re]) => [k, 3 * (t.match(re) || []).length + (b.match(re) || []).length])
        .filter(([, v]) => v > 0).sort((a, b2) => b2[1] - a[1]);
      return { label: n.label, sc };
    });
    // сначала варианты с самым явным совпадением: им достаются свои рисунки, повторяется только лампочка
    for (const x of [...scored].sort((a, b) => ((b.sc[0] || [0, 0])[1]) - ((a.sc[0] || [0, 0])[1]))) {
      const hit = x.sc.find(([k]) => !used.has(k));
      out[x.label] = hit ? hit[0] : "bulb";
      if (hit && hit[0] !== "bulb") used.add(hit[0]);
    }
    return out;
  }

  // ------------------------------------------------------------------ данные карты из состояния заседания
  const arr = (a) => (Array.isArray(a) ? a : []);
  const str = (v) => (typeof v === "string" ? v : "");
  const MODES = new Set(["debate"]);  // этап К1 — «Дебаты»; остальные режимы — следующими шагами
  const finished = (s) => !!(s && s.id && s.done && !s.error && !s.paused && s.verdict);
  const DECISIONS = ["included", "rejected", "deferred", "not_addressed"];

  function adapt(s) {
    if (!finished(s) || !MODES.has(s.mode)) return null;
    const v = s.verdict || {};
    const props = s.proposals || {};
    const labels = Object.keys(props).filter((l) => l && l !== "?" && props[l]).sort();
    if (!labels.length) return null;
    const valid = (l) => typeof l === "string" && labels.includes(l);

    // обязательные условия по вариантам (этап Г1): да / нет / неизвестно / спорно; не проверено — «missing»
    const condItems = arr((s.conditions || {}).items);
    const copts = (s.conditions || {}).options || {};
    const hasCond = condItems.length > 0;
    const cond = (l) => {
      if (!hasCond) return "none";
      const st = (copts[l] || {}).status;
      return ["pass", "fail", "unknown", "conflict"].includes(st) ? st : "missing";
    };

    // возражения: точное совпадение метки в рецензиях
    const objections = Object.fromEntries(labels.map((l) => [l, []]));
    for (const [rv, cs] of Object.entries(s.critiques || {}).sort(([a], [b]) => a.localeCompare(b))) {
      for (const r of arr(cs && cs.reviews)) {
        if (!valid(r && r.label)) continue;
        for (const w of arr(r.weaknesses)) if (str(w).trim()) objections[r.label].push({ reviewer: rv, text: str(w).trim() });
      }
    }

    // мысли из других вариантов и решение председателя по каждой (этап Д3): включена, отклонена, отложена, не рассмотрена
    const seen = new Map();
    for (const i of arr(s.ideas)) if (str(i && i.id)) seen.set(i.id, (seen.get(i.id) || 0) + 1);
    const ideas = arr(s.ideas).map((i, n) => {
      const id = str(i && i.id);
      const text = str(i && i.idea).trim();
      const label = valid(i && i.label) ? i.label : null;
      return {
        key: id || `#${n + 1}`, id, label, text, reason: str(i && i.reason).trim(),
        decision: DECISIONS.includes(i && i.decision) ? i.decision : "unknown",
        // привязываем только однозначное: есть метка, свой номер и текст — иначе «источник не установлен»
        attach: !!(label && id && seen.get(id) === 1 && text),
      };
    });

    // итог: с экрана решения; старые заседания — по записи итога
    const d = s.decision && s.decision.kind === "council" && s.decision.status ? s.decision : null;
    let status;
    let leaders = [];
    if (d) {
      status = d.status;  // final | preliminary | none_fit | unfinished
      leaders = arr(d.leader).filter(valid);
    } else if (v.acceptable === false) status = "none_fit";
    else {
      status = v.unfinished || str(v.why).startsWith("Председатель не ответил") ? "preliminary" : "final";
      if (valid(v.winner)) leaders = [v.winner];
    }
    let clash = "";
    if ((status === "final" || status === "preliminary") && (!leaders.length || leaders.some((l) => cond(l) === "fail"))) {
      const bad = leaders.filter((l) => cond(l) === "fail");
      clash = bad.length ? `Выбор ${bad.join(" и ")} нарушает условие — см. протокол` : "Основа ответа не указана — см. протокол";
      status = "inconsistent";  // запись противоречит условиям или основы нет — стрелки победы не рисуем
      leaders = [];
    }
    const tie = leaders.length > 1;
    const basis = leaders.length === 1 ? leaders[0] : null;
    const conditional = !!basis && ["unknown", "conflict", "missing"].includes(cond(basis));
    const inclusions = basis || tie ? ideas.filter((x) => x.attach && x.decision === "included" && !leaders.includes(x.label)) : [];
    const head = status === "inconsistent" ? "Расхождение в данных"
      : status === "none_fit" ? "Ни один вариант не подходит"
      : status === "unfinished" ? "Проверка не завершена"
      : tie ? "Ничья — выбор не сделан"
      : conditional ? "Условный выбор"
      : status === "preliminary" ? "Предварительный итог" : "Итог совета";
    const titleOf = (l) => str((props[l] || {}).title).trim() || `Вариант ${l}`;
    const answer = clash || (basis ? titleOf(basis)
      : tie ? `${leaders.join(" и ")} — поровну по голосам`
      : (d && str(d.head)) || "Открыть протокол");

    const nodes = labels.map((l, i) => {
      const own = ideas.filter((x) => x.attach && x.label === l);
      return {
        label: l, tone: i % 6, title: titleOf(l), summary: str((props[l] || {}).summary),
        revised: !!(s.revised || {})[l],
        keptFrom: valid((s.kept || {})[l]) && s.kept[l] !== l ? s.kept[l] : null,
        cond: cond(l), objections: objections[l], ideas: own,
        edge: l === basis ? "base" : tie && leaders.includes(l) ? "tie" : inclusions.some((x) => x.label === l) ? "idea" : "",
      };
    });
    return {
      session: s.id, question: str(s.question), nodes, ideas, status, head, answer, basis, leaders, tie, conditional,
      inclusions, unattached: ideas.filter((x) => !x.attach), critiqued: Object.keys(s.critiques || {}).length > 0,
      hasCond, explanation: str(v.why),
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
  // замечание: обрезка — на внутренней строке, иначе третья строка видна в отступе кнопки
  const issue = (text, act, label) => {
    const b = btn("im-issue", undefined, act, label);
    b.append(el("span", "im-clip", text));
    return b;
  };
  const plural = (n, one, few, many) => {
    const m10 = n % 10, m100 = n % 100;
    return m10 === 1 && m100 !== 11 ? one : m10 >= 2 && m10 <= 4 && (m100 < 10 || m100 >= 20) ? few : many;
  };
  function art(name, cls = "im-art") {
    const i = el("img", cls);
    i.alt = "";
    i.width = 112; i.height = 96;
    i.decoding = "async";
    i.src = artUrl(name);
    return i;
  }

  const COND_TAG = { fail: ["bad", "нарушает условие"], unknown: ["warn", "условие не подтверждено"],
    missing: ["warn", "условие не проверено"], conflict: ["warn", "условие спорно"] };
  const FATE = { rejected: "отклонена", deferred: "отложена", not_addressed: "не рассмотрена", unknown: "нет данных", included: "учтена" };
  const VIEWS = [["all", "Все идеи"], ["objections", "Возражения"], ["path", "Путь к итогу"]];

  let cur = null;  // {s, sig, box, body, land, raf, ro, view, onToggle}

  function dispose() {
    if (!cur) return;
    cancelAnimationFrame(cur.raf);
    if (cur.ro) cur.ro.disconnect();
    cur.box.removeEventListener("toggle", cur.onToggle);
    cur.body.replaceChildren();
    cur = null;
  }

  function update(s, actions = {}) {
    const box = document.getElementById("ideaMapSec");
    const body = document.getElementById("ideaMapBody");
    if (!box || !body) return false;
    const g = adapt(s);
    if (!g) { dispose(); return false; }
    const sig = JSON.stringify(g);
    if (cur && cur.s === s && cur.sig === sig) return true;
    const keepView = cur && cur.s === s ? cur.view : 0;
    dispose();
    const st = { s, sig, g, box, body, actions, view: keepView, raf: 0, ro: null, open: {} };
    st.active = () => cur === st && (!actions.active || actions.active());
    st.onToggle = () => schedule(st);
    st.art = pickArt(g.nodes);
    cur = st;

    const sheet = el("div", "im-sheet");
    const bar = el("div", "im-views");
    bar.setAttribute("role", "group");
    bar.setAttribute("aria-label", "Вид карты");
    st.tabs = VIEWS.map(([, name], i) => {
      const b = btn("", name, () => { if (st.active()) { st.view = i; paint(st); } });
      b.setAttribute("aria-pressed", "false");
      bar.append(b);
      return b;
    });
    st.count = el("p", "im-count");
    st.count.setAttribute("aria-live", "polite");
    st.land = el("div", "im-land");
    sheet.append(bar, st.count, st.land);
    st.sheet = sheet;
    body.replaceChildren(sheet);
    paint(st);
    box.addEventListener("toggle", st.onToggle);
    st.ro = new ResizeObserver(() => schedule(st));
    st.ro.observe(st.land);
    if (document.fonts && document.fonts.ready) document.fonts.ready.then(() => schedule(st));
    return true;
  }

  function paint(st) {
    const { g, actions } = st;
    const view = VIEWS[st.view][0];
    st.sheet.dataset.view = view;
    st.tabs.forEach((b, i) => b.setAttribute("aria-pressed", String(i === st.view)));
    const go = (fn) => () => { if (st.active()) fn(); };

    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("class", "im-cords");
    svg.setAttribute("aria-hidden", "true");
    svg.setAttribute("focusable", "false");
    const q = el("h3", "im-question", actions.title ? actions.title(g.question) : g.question.slice(0, 140));
    const branches = el("div", "im-branches");
    const visible = view === "path" ? g.nodes.filter((n) => n.edge) : g.nodes;
    const objTotal = g.nodes.reduce((a, n) => a + n.objections.length, 0);
    const critics = new Set(g.nodes.flatMap((n) => n.objections.map((o) => o.reviewer))).size;

    if (view === "all") {
      st.count.textContent = [`${g.nodes.length} ${plural(g.nodes.length, "вариант", "варианта", "вариантов")}`,
        objTotal ? `замечаний — ${objTotal}` : "замечаний нет",
        g.inclusions.length ? `учтено мыслей из других — ${g.inclusions.length}` : ""].filter(Boolean).join(" · ");
    } else if (view === "objections") {
      st.count.textContent = !g.critiqued ? "Рецензий в записи нет — критика на этом заседании не проводилась или не сохранилась"
        : `Замечаний — ${objTotal} от ${critics} ${plural(critics, "рецензента", "рецензентов", "рецензентов")}`;
    } else {
      st.count.textContent = `Видно ${visible.length} из ${g.nodes.length}`
        + (!g.basis && !g.tie ? " · путь к итогу не установлен" : !g.inclusions.length ? " · мысли из других вариантов не учтены или не размечены" : "");
    }

    for (const n of visible) {
      const b = el("div", "im-branch");
      b.dataset.label = n.label;
      b.dataset.tone = String(n.tone);
      if (n.edge) b.dataset.edge = n.edge;
      b.style.setProperty("--im-mist", `var(--im-b${n.tone})`);
      b.style.setProperty("--im-tone", `var(--im-t${n.tone})`);
      const node = btn("im-node", undefined, go(() => actions.proposal && actions.proposal(n.label)),
        `Вариант ${n.label}: ${n.title}. Открыть вариант`);
      node.title = n.title;
      const title = el("span", "im-title");
      title.append(el("span", "im-letter", n.label), el("span", "im-name", n.title));
      node.append(art(st.art[n.label]), title);
      b.append(node);

      const tags = [];
      if (n.keptFrom) tags.push(["plain", `исходная версия ${n.keptFrom}`]);
      if (n.revised) tags.push(["plain", "доработан"]);
      if (COND_TAG[n.cond]) tags.push(COND_TAG[n.cond]);
      if (tags.length) {
        const t = el("span", "im-tags");
        for (const [k, text] of tags) t.append(el("span", `im-tag ${k}`, text));
        b.append(t);
      }

      if (view !== "path") {
        const obs = n.objections;
        if (obs.length) {
          const first = obs[0];
          const pre = n.revised ? "к первой версии: " : "";
          b.append(issue(first.text, go(() => actions.review && actions.review(first.reviewer, n.label)),
            `Замечание ${first.reviewer} к варианту ${n.label}, ${pre}${first.text}. Открыть рецензию`));
          if (view === "objections") {
            if (n.revised) b.append(el("span", "im-note", "Замечания — к первой версии; вариант потом доработан"));
            if (obs.length > 1) {
              const open = !!st.open[n.label];
              const more = btn("im-more", open ? "Свернуть" : `Ещё ${obs.length - 1}`, go(() => { st.open[n.label] = !open; st.focus = `m${n.label}`; paint(st); }));
              more.dataset.k = `m${n.label}`;
              more.setAttribute("aria-expanded", String(open));
              b.append(more);
              if (open) {
                const list = el("div", "im-list");
                for (const o of obs.slice(1)) {
                  list.append(issue(o.text, go(() => actions.review && actions.review(o.reviewer, n.label)),
                    `Замечание ${o.reviewer} к варианту ${n.label}: ${o.text}. Открыть рецензию`));
                }
                b.append(list);
              }
            }
          }
        } else if (view === "objections") b.append(el("span", "im-note", g.critiqued ? "Замечаний нет" : "—"));
      }

      if (n.edge === "base") b.append(el("span", "im-note im-key", g.conditional ? "Основа ответа · условный выбор" : "Основа ответа"));
      else if (n.edge === "tie") b.append(el("span", "im-note im-key", "Делит первое место"));
      else if (n.edge === "idea") b.append(el("span", "im-note im-key", "Учтено по записи председателя"));

      if (view === "path") {
        for (const x of n.ideas.filter((i) => i.decision === "included")) {
          const box = el("span", "im-idea");
          box.append(el("b", "", x.text));
          if (x.reason) box.append(el("small", "", x.reason));
          b.append(box);
        }
      } else if (!n.edge && n.ideas.length) {
        // судьба мыслей ветви: крестик — только при явном отклонении (руководство, раздел 11)
        const by = {};
        for (const x of n.ideas) by[x.decision] = (by[x.decision] || 0) + 1;
        const parts = Object.entries(by).filter(([k]) => k !== "included").map(([k, c]) => `${FATE[k]}${c > 1 ? ` ×${c}` : ""}`);
        if (parts.length) {
          const open = !!st.open[`f${n.label}`];
          const fate = btn(`im-fate${by.rejected ? " no" : ""}`, (by.rejected ? "✕ " : "") + `мысль ${parts.join(", ")}`,
            go(() => { st.open[`f${n.label}`] = !open; st.focus = `f${n.label}`; paint(st); }));
          fate.dataset.k = `f${n.label}`;
          fate.setAttribute("aria-expanded", String(open));
          b.append(fate);
          if (open) {
            const list = el("div", "im-list");
            for (const x of n.ideas) {
              const it = el("span", "im-idea");
              it.append(el("b", "", x.text), el("small", "", [FATE[x.decision], x.reason].filter(Boolean).join(" — ")));
              list.append(it);
            }
            b.append(list);
          }
        }
      }
      branches.append(b);
    }
    if (!visible.length) branches.append(el("p", "im-empty", "Путь к итогу по записи не установлен — откройте полный ответ."));

    const res = btn("im-result", undefined, go(() => actions.answer && actions.answer()),
      `${g.head}: ${g.answer}. Перейти к полному ответу`);
    const neutral = !g.basis;
    if (neutral) res.dataset.state = g.tie ? "tie" : "neutral";
    else res.append(art("flag", "im-flag"));
    const rt = el("span", "im-rtext");
    rt.append(el("small", "im-label", g.head), el("span", "im-answer", g.answer));
    res.append(rt);
    const foot = el("div", "im-foot");
    if (g.unattached.length) foot.append(el("span", "", `Источник не установлен: ${g.unattached.length} ${plural(g.unattached.length, "мысль", "мысли", "мыслей")} — в полном ответе`));
    if (view === "path" && st.view !== 0) foot.append(btn("im-link", "Показать все ветви", go(() => { st.view = 0; st.focus = "tab"; paint(st); })));
    st.land.replaceChildren(svg, q, branches, res, foot);
    // перерисовка заменяет кнопки — возвращаем фокус туда, где он был
    const k = st.focus;
    st.focus = "";
    if (k === "tab") st.tabs[st.view].focus();
    else if (k) [...st.land.querySelectorAll("[data-k]")].find((x) => x.dataset.k === k)?.focus();
    schedule(st);
  }

  function schedule(st) {
    if (cur !== st) return;
    cancelAnimationFrame(st.raf);
    st.raf = requestAnimationFrame(() => { if (cur === st && st.active() && st.box.open && !st.box.hidden) draw(st); });
  }

  // ------------------------------------------------------------------ линии: HTML разложен, SVG только связывает
  const curve = (x1, y1, x2, y2) => {
    const m = y1 + (y2 - y1) * 0.49;
    return `M${x1},${y1} C${x1},${m} ${x2},${m} ${x2},${y2}`;
  };
  const tail = (d) => d.replace(/^M[^C]+/, "");

  function draw(st) {
    const land = st.land;
    const branches = land.querySelector(".im-branches");
    const nodes = [...branches.querySelectorAll(".im-branch")];
    const W = land.clientWidth;
    if (!W) return;
    // в ряд: до 4 на широком поле, 2 — на телефоне, 1 — на очень узком; ряды поровну
    const cols = W > 710 ? 4 : W >= 290 ? 2 : 1;
    const rowsN = Math.max(1, Math.ceil(nodes.length / cols));
    const per = Math.max(1, Math.ceil(nodes.length / rowsN));
    branches.style.setProperty("--im-per", String(per));
    land.dataset.rows = rowsN > 1 ? "many" : "one";
    // ветви со стрелкой к итогу — в нижнем ряду (ближе к итогу), в одном ряду — посередине; порядок Tab = порядок на экране
    const edges = nodes.filter((n) => n.dataset.edge);
    const rest = nodes.filter((n) => !n.dataset.edge);
    const lastN = nodes.length - per * (rowsN - 1);
    let order;
    if (rowsN === 1) {
      const h = Math.ceil(rest.length / 2);
      order = [...rest.slice(0, h), ...edges, ...rest.slice(h)];
    } else {
      const inLast = edges.slice(-lastN);
      const early = edges.slice(0, Math.max(0, edges.length - lastN));
      const fill = rest.slice(rest.length - (lastN - inLast.length));
      const top = rest.slice(0, rest.length - fill.length).concat(early);
      const h = Math.ceil(fill.length / 2);
      order = [...top, ...fill.slice(0, h), ...inLast, ...fill.slice(h)];
    }
    if (order.some((n, i) => n !== nodes[i])) {
      const focus = branches.contains(document.activeElement) ? document.activeElement : null;
      branches.replaceChildren(...order);
      if (focus) focus.focus({ preventScroll: true });
    }

    const base = land.getBoundingClientRect();
    const H = land.clientHeight;
    const rel = (e) => {
      const r = e.getBoundingClientRect();
      return { l: r.left - base.left, r: r.right - base.left, t: r.top - base.top, b: r.bottom - base.top,
        x: r.left - base.left + r.width / 2, w: r.width };
    };
    const q = rel(land.querySelector(".im-question"));
    const res = rel(land.querySelector(".im-result"));
    const items = order.map((n) => ({ n, box: rel(n), art: rel(n.querySelector(".im-art")), tone: n.dataset.tone, edge: n.dataset.edge || "" }));
    const rows = [];
    for (const it of items) {
      const row = rows.find((r) => Math.abs(r.t - it.box.t) < 4);
      if (row) row.items.push(it); else rows.push({ t: it.box.t, items: [it] });
    }
    rows.sort((a, b) => a.t - b.t);
    const rowIdx = (it) => rows.findIndex((r) => r.items.includes(it));
    const ns = "http://www.w3.org/2000/svg";
    const frag = document.createDocumentFragment();
    const heavy = W > 700 ? 5 : 3.5;
    const path = (d, tone, width, dashed) => {
      const p = document.createElementNS(ns, "path");
      p.setAttribute("d", d);
      p.setAttribute("stroke", `var(--im-t${tone})`);
      p.setAttribute("stroke-width", String(width));
      if (dashed) p.setAttribute("stroke-dasharray", "2 7");
      frag.append(p);
    };
    const pad = rows.length > 1 ? 7 : 4;
    const sx = q.x, sy = q.b + 10;
    if (rows.length) {
      const first = rows[0].t;
      for (const it of items) {
        const tx = it.art.x, ty = it.art.t + 2;
        const side = tx < W / 2 ? pad : W - pad;
        if (rowIdx(it) === 0) path(curve(sx, sy, tx, ty), it.tone, heavy * 0.78);
        else path(curve(sx, sy, side, first - 14) + ` V${ty - 24} ` + tail(curve(side, ty - 24, tx, ty)), it.tone, 2.6);
      }
    }
    const ins = items.filter((it) => it.edge).sort((a, b) => a.box.x - b.box.x);
    const ey = res.t - 4;
    ins.forEach((it, k) => {
      const ex = res.x + ((k + 1) / (ins.length + 1) - 0.5) * res.w * 0.56;
      const w = it.edge === "base" ? heavy : 2.6;
      const dashed = it.edge === "tie";
      const fy = it.box.b + 6;
      if (rowIdx(it) === rows.length - 1) path(curve(it.box.x, fy, ex, ey), it.tone, w, dashed);
      else {
        const side = it.box.x < W / 2 ? pad : W - pad;
        path(curve(it.box.x, fy, side, fy + 18) + ` V${ey - 30} ` + tail(curve(side, ey - 30, ex, ey)), it.tone, w, dashed);
      }
      path(`M${ex - 4.5},${ey - 6} L${ex},${ey} L${ex + 4.5},${ey - 6}`, it.tone, 2.8);
    });
    const svg = land.querySelector(".im-cords");
    svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
    svg.replaceChildren(frag);
  }

  window.IdeaMap = Object.freeze({ adapt, update, dispose, pickArt, flagOn, setFlag });
})();
