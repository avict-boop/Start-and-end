"""Экран решения (аудит 13.12, этап Г2): статус итога, допуск вариантов и что может изменить выбор.

Одна структура из сохранённого результата заседания — для сайта и отчётов, вживую и из архива:

- статус итога хранится отдельно от первого места и допуска:
  - «окончательный» — решение есть, условия у него подтверждены, голоса его различают;
  - «предварительный» — решение есть, но что-то его не подтверждает: условие не выяснено, ничья, финалистов
    напрямую никто не сравнил, у решения опровергнуты факты, председатель не ответил;
  - «подходящих нет» — установленные нарушения у всех (или председатель отклонил все с причинами);
  - «проверка не завершена» — голосов нет или председатель не ответил, а пригодность лидера не подтверждена;
- допуск: «допущен» (все условия выполнены), «на уточнении» (неизвестно или спорно), «исключён» (установлено «нет»);
  без обязательных условий допущены все;
- «что может изменить выбор» — конкретные проверки и их исход: что будет, если условие подтвердится или нет, если
  судья сравнит двух лидеров напрямую, если не учитывать решающий голос, при каком весе сменится лидер таблицы.

Функция только читает словарь результата и ничего не вызывает — её можно применять к старым заседаниям из архива.
"""
from __future__ import annotations

import logging
from typing import Any

from .conditions import STATUS_RU, issues

log = logging.getLogger("council.decision")

TITLE = {"final": "Окончательный результат", "preliminary": "Предварительный результат",
         "none_fit": "Подходящих нет", "unfinished": "Проверка не завершена", "list": "Список для обсуждения"}
ROW_RU = {"eligible": "допущен", "pending": "на уточнении", "excluded": "исключён", "open": "без условий",
          "info": "условия — для сведения"}
RULES_OFF = ("Правила выбора по обязательным условиям выключены в настройках: нарушения показаны для сведения и на "
             "выбор не влияли. С включёнными правилами вариант с установленным нарушением не мог бы стать решением.")
COUNCIL_MODES = ("debate", "quick", "evaluate")
SHOWN_ROWS = 12  # строк допуска на карточке «Отбора» по таблице; остальные — в таблице ранга отчёта и в Excel


def summarize(d: dict[str, Any]) -> dict[str, Any]:
    """Экран решения по словарю результата; пусто — режим без единственного решения (исследование, идеи, досье).

    Экран — надстройка над итогом: сбой в нём (например, на архиве старого формата) не должен ронять заседание,
    отчёт или открытие из архива, поэтому ошибка пишется в журнал, а экран просто не показывается.
    """
    mode = d.get("mode")
    try:
        if mode == "selection":
            return _selection(d)
        if mode == "creative":  # решения нет — список идей и его охват (аудит 13.12, №13)
            from .creative import coverage_screen
            return coverage_screen(d)
        if mode not in COUNCIL_MODES or not d.get("verdict"):
            return {}
        return _council(d)
    except Exception:  # noqa: BLE001
        log.exception("экран решения не построен (режим %s)", mode)
        return {}


def fact_failures(d: dict[str, Any]) -> dict[str, str]:
    """Метка → почему проверка фактов этого варианта не состоялась. У заседаний до 25.12 — из записанных сбоев
    проверяющей модели («factcheck: C: …»)."""
    if d.get("mode") not in COUNCIL_MODES:
        return {}
    failed = d.get("fact_failed")
    if failed is None:
        failed = {}
        for f in ((d.get("stats") or {}).get("факт-чек") or {}).get("failures") or []:
            stage, _, rest = str(f).partition(": ")
            label, _, why = rest.partition(": ")
            if stage == "factcheck" and label in (d.get("proposals") or {}):
                failed[label] = why[:300]
    done = d.get("fact_check") or {}
    return {k: v for k, v in failed.items() if k not in done}


# ------------------------------------------------------------------ совет: дебаты, быстрый ответ, выбор из вариантов


def _council(d: dict[str, Any]) -> dict[str, Any]:
    v = d.get("verdict") or {}
    tally = [r for r in d.get("tally") or [] if r.get("label")]
    order = [r["label"] for r in tally]
    props = d.get("proposals") or {}
    cond = d.get("conditions") or {}
    # правила выключены (настройка condition_rules): статусы — только для сведения, выбор — по голосам
    enforce = cond.get("enforced", True) is not False
    info_items = cond.get("items") or []
    info_opts = cond.get("options") or {}
    items = info_items if enforce else []
    opts = (cond.get("options") or {}) if items else {}
    # неназванные в неполном бюллетене (unranked) делят последнее место — с ними прямого сравнения не было
    ballots = {m: [x for x in (b or {}).get("ranking") or [] if x not in ((b or {}).get("unranked") or [])]
               for m, b in (d.get("ballots") or {}).items()}
    ballots = {m: r for m, r in ballots.items() if r}
    winner = v.get("winner") or ""
    rejected = v.get("acceptable", True) is False
    chair_down = bool(v.get("unfinished")) or str(v.get("why") or "").startswith(("Председатель не ответил",
                                                                                  "Ответ председателя не прошёл"))
    # председатель ответил, но ответ отклонён проверкой — это не «не ответил» (аудит, B-04)
    chair_say = ("Ответ председателя не прошёл проверку"
                 if str(v.get("unfinished") or "").startswith("ответ председателя")
                 or str(v.get("why") or "").startswith("Ответ председателя") else "Председатель не ответил")

    def name(lab: str) -> str:
        t = (props.get(lab) or {}).get("title") or ""
        return f"{lab} «{t}»" if t else f"вариант {lab}"

    def status(lab: str) -> str:
        if not items:
            return "open"
        st = (opts.get(lab) or {}).get("status")
        return "eligible" if st == "pass" else "excluded" if st == "fail" else "pending"

    def why(lab: str) -> list[str]:
        e = opts.get(lab)
        if e:
            return issues(e, items)
        return [f"{c['id']} «{c['text']}» — не проверено" for c in items] if items else []

    ok = [lab for lab in order if status(lab) != "excluded"]
    vote_lead = order[0] if order else ""
    ok_lead = ok[0] if ok else ""
    tied = [lab for lab in d.get("co_leaders") or [] if lab in ok]
    tied = tied if len(tied) > 1 else []

    # прямые сравнения первой пары: решение (или лучший допущенный) и следующий за ним допущенный
    a = winner if winner in ok else ok_lead
    b = next((lab for lab in ok if lab != a), "")
    pair = _pair(a, b, ballots) if a and b else None
    voters = len(ballots)
    models = _models(d, set(ballots))
    expected = _expected_voters(d, set(ballots))
    # кворум голосования — как в common.vote: из 3+ судей нужна половина (аудит CORE-01: 1 бюллетень из 5)
    short = voters < ((expected + 1) // 2 if expected >= 3 else expected)

    rows = []
    for i, r in enumerate(tally):
        lab = r["label"]
        st = status(lab)
        if not enforce and info_items:
            st = "info"
        rows.append({"label": lab, "title": (props.get(lab) or {}).get("title") or "", "place": i + 1,
                     "firsts": r.get("first_places"), "ballots": r.get("ballots"), "status": st,
                     "status_ru": ROW_RU[st], "issues": why(lab) if st != "eligible" and items else
                     issues(info_opts[lab], info_items) if st == "info" and lab in info_opts else [],
                     "winner": lab == winner and not rejected, "vote_leader": lab == vote_lead})

    reasons: list[str] = []
    changes: list[dict[str, str]] = []

    def change(kind: str, text: str) -> None:
        if text and all(c["text"] != text for c in changes):
            changes.append({"kind": kind, "text": text})

    def after(lab: str) -> str:
        """Кто станет решением, если lab выбывает: следующий по голосам из не исключённых."""
        nxt = next((x for x in ok if x != lab), "")
        return name(nxt) if nxt else "подходящих не останется"

    fc = d.get("fact_check") or {}
    unchecked = fact_failures(d)  # проверка была включена, но не состоялась
    refuted = [c.get("claim", "") for c in (fc.get(winner) or {}).get("claims", []) if c.get("status") == "refuted"]
    lead = ok_lead or vote_lead
    deviated = bool(lead and winner and lead != winner and winner not in tied and not chair_down and not rejected)
    dev_why = _deviation_text(v) if deviated else ""

    if not order or not ballots:
        st = "unfinished"
        reasons.append("Голосов нет — сравнить варианты не удалось.")
        change("action", "Повторить заседание: без голосов выбора нет.")
    elif rejected and (not chair_down or (items and not ok)):
        st = "none_fit"
        defects = [x for x in v.get("decisive_defects") or [] if x]
        if items and not ok:
            reasons.append("Обязательные условия нарушают все варианты — что именно, в таблице допуска.")
        else:
            reasons += defects[:4] or ["Председатель отклонил все варианты, не назвав причин."]
        for lab in order[:2]:
            bad = [x for x in why(lab) if " — нет" in x]
            if bad:
                change("condition", f"Если нарушение у {name(lab)} установлено ошибочно ({bad[0]}) — решением мог бы "
                                    f"стать он.")
        change("action", "Ослабить условие или добавить варианты — и повторить заседание.")
    elif chair_down and (tied or (items and status(winner) != "eligible")):
        if tied:
            st = "preliminary"
            reasons.append(f"{chair_say}, а по голосам {_join([name(x) for x in tied])} не различить.")
        else:
            st = "unfinished"
            reasons.append(f"{chair_say}, а соответствие лидера обязательным условиям не подтверждено.")
            if winner:
                change("condition", f"Лучший по голосам из не исключённых — {name(winner)}: "
                                    + ("; ".join(why(winner)) or "условия не проверены") + ".")
        change("action", "Повторить итог (можно с другим председателем).")
    else:
        st = "final"
        if chair_down:
            reasons.append(f"{chair_say} — показан лидер голосования без итогового разбора.")
            change("action", "Повторить итог (можно с другим председателем).")
        if items and status(winner) == "pending":
            reasons.append(f"У решения не подтверждено: {'; '.join(why(winner))}.")
        if tied and winner in tied:
            reasons.append(f"По голосам {_join([name(x) for x in tied])} не различить"
                           + ("; напрямую их не сравнил ни один судья" if pair and pair["n"] == 0 else "")
                           + ("." if chair_down else f"; из них председатель выбрал {winner}."))
        if pair and pair["n"] == 0 and not tied:
            reasons.append(f"Напрямую {a} и {b} не сравнил ни один судья — порядок первой пары не установлен.")
        if short:
            reasons.append(f"Проголосовали {voters} из {expected} судей — голосование неполное, это ещё не мнение совета.")
            change("action", "Повторить голосование, когда не ответившие модели будут доступны.")
        if refuted:
            reasons.append(f"У решения опровергнуто: {'; '.join(refuted[:2])}.")
        if unchecked and winner and winner not in fc:
            reasons.append(f"Проверка фактов включена, но не состоялась — факты {winner} не проверены"
                           + (f" ({unchecked[winner].rstrip('. ')})." if unchecked.get(winner) else "."))
            change("action", "Нажать «Доделать»: оплаченные ответы сохранятся, заново пройдут проверка фактов и итог.")
        if deviated:
            reasons.append(f"Председатель выбрал {winner} вопреки голосам ("
                           + (f"лидеры — {_join(tied)}" if tied else f"лидер — {lead}") + ")"
                           + (f": {dev_why}" if dev_why else "") + " — решение держится на его непроверенном возражении.")
        if reasons:
            st = "preliminary"

    # что может изменить выбор — для любого исхода с решением
    if st in ("final", "preliminary") and winner:
        for rid, e in ((opts.get(winner) or {}).get("items") or {}).items():
            if e.get("status") != "pass":
                text = next((c["text"] for c in items if c["id"] == rid), rid)
                change("condition", f"Подтвердить у {winner} «{text}» ({STATUS_RU.get(e['status'], e['status'])}): "
                                    f"подтвердится — {winner} остаётся решением; нет — {after(winner)}.")
        above = [lab for lab in order[:order.index(winner)] if status(lab) == "excluded"] if winner in order else []
        if len(above) == 1:
            bad = [x for x in why(above[0]) if " — нет" in x]
            change("condition", f"{name(above[0])} выше по голосам, но исключён ({bad[0] if bad else 'нарушение'}). "
                                f"Если нарушение установлено ошибочно — решением стал бы он.")
        elif above:
            change("condition", f"Выше по голосам, но исключены: {_join(above[:4])}"
                                + (f" и ещё {len(above) - 4}" if len(above) > 4 else "")
                                + f" (нарушения — в таблице допуска). Если нарушение у {above[0]} установлено "
                                  f"ошибочно — решением стал бы он.")
        if tied and (winner in tied or chair_down):
            change("pair", f"{_join(tied)} набрали поровну — решит одно прямое сравнение независимым судьёй.")
        elif pair:
            if pair["n"] == 0:
                change("pair", f"Напрямую {a} и {b} не сравнил ни один судья — одно независимое сравнение может "
                               f"поменять порядок.")
            elif pair["b"] > pair["a"]:
                change("pair", f"Один на один {b} выше {a} у {pair['b']} из {pair['n']} судей.")
            elif pair["a"] - pair["b"] <= 1:
                change("pair", f"{a} выше {b} у {pair['a']} из {pair['n']} судей — один голос меняет порядок.")
        for voter, alt in list((d.get("decisive") or {}).items())[:2]:
            if alt and alt not in (winner, vote_lead):
                change("votes", f"Без голоса {voter} лидером по голосам был бы {alt}.")
        if deviated:
            change("chair", f"Совет по голосам выбрал {_join([name(x) for x in tied]) if tied else name(lead)}, "
                            f"председатель — {winner}. Если его возражение не подтвердится — "
                            f"{_join(tied) if tied else lead}.")
        if refuted:
            change("facts", f"Опровергнуто у {winner}: {'; '.join(refuted[:3])}. Если это существенно — "
                            f"{after(winner)}.")
        elif fc and winner not in fc and not unchecked:
            change("facts", f"Факты {winner} не проверены (проверялись {', '.join(fc)}).")
    if st == "none_fit" and not changes:
        change("action", "Ослабить условие или добавить варианты — и повторить заседание.")
    if not enforce and info_items:
        changes.insert(0, {"kind": "rules", "text": RULES_OFF})
        wst = (info_opts.get(winner) or {}).get("status")
        if winner and not rejected and wst in ("fail", "conflict"):  # само нарушение — в причинах, на виду
            reasons.insert(0, f"У решения {winner} " + ("нарушено обязательное условие" if wst == "fail" else
                                                           "спорно обязательное условие")
                              + " (правила выключены — показано для сведения): "
                              + "; ".join(issues(info_opts[winner], info_items)[:2]) + ".")

    leader = ([winner] if st in ("final", "preliminary") and winner and not (chair_down and tied) else
              tied if st == "preliminary" else [])
    for r in rows:
        r["winner"] = r["label"] in leader
    head = (_join([name(x) for x in leader]) if leader else
            "Никто не прошёл обязательные условия" if st == "none_fit" and items and not ok else
            "Ни один вариант не подходит" if st == "none_fit" else "Решение не принято")
    covers = ["excluded_leader", "conditional"] + (["deviation"] if deviated else []) + (
        ["tie"] if tied and (winner in tied or chair_down) else []) + (["winner_facts"] if st in ("final", "preliminary") else [])
    return {"kind": "council", "status": st, "title": TITLE[st], "leader": leader, "head": head, "covers": covers,
            "reasons": reasons, "rows": rows, "changes": changes[:8], "conditions": bool(items),
            **({} if enforce else {"rules_off": bool(info_items)}),
            "evidence": {"voters": voters, "models": models, "pair": pair, "expected": expected,
                         "pair_labels": [a, b] if pair else []}}


DEV_KIND = {"fact": "опровергнутые факты у лидера", "risk": "серьёзный риск у лидера",
            "process": "лидер не отвечает на вопрос или нарушает требования запроса"}


def _deviation_text(v: dict[str, Any]) -> str:
    """Причина отступления председателя словами: «серьёзный риск у лидера — …» (без служебного префикса)."""
    raw = (v.get("deviation") or "").strip() or (v.get("why") or "").strip()
    kind, _, rest = raw.partition(":")
    if kind.strip().lower() in DEV_KIND:
        raw = DEV_KIND[kind.strip().lower()] + (f" — {rest.strip()}" if rest.strip() else "")
    raw = raw.rstrip(". ")
    return raw[:300] + ("…" if len(raw) > 300 else "")


def _pair(a: str, b: str, ballots: dict[str, list[str]]) -> dict[str, int]:
    """Сколько судей сравнили a и b в одном бюллетене и кого поставили выше."""
    n = wa = wb = 0
    for r in ballots.values():
        if a in r and b in r:
            n += 1
            if r.index(a) < r.index(b):
                wa += 1
            else:
                wb += 1
    return {"n": n, "a": wa, "b": wb}


def _models(d: dict[str, Any], voters: set[str]) -> int:
    """Сколько разных моделей голосовало (по стенограмме; нет её — сколько голосующих)."""
    seen = {e.get("member"): e.get("model") for e in d.get("transcript") or []
            if e.get("stage") == "vote" and e.get("member") in voters and e.get("model")}
    return len(set(seen.values())) if seen else len(voters)


def _expected_voters(d: dict[str, Any], voters: set[str]) -> int:
    """Сколько судей спрашивали: проголосовавшие и те, у кого голосование сорвалось (сбои «vote: …» в статистике)."""
    failed = {m for m, st in (d.get("stats") or {}).items()
              if any(str(f).startswith("vote:") for f in (st or {}).get("failures") or [])}
    return len(voters | failed)


def _join(xs: list[str]) -> str:
    xs = [x for x in xs if x]
    return xs[0] if len(xs) == 1 else ", ".join(xs[:-1]) + " и " + xs[-1] if xs else ""


# ------------------------------------------------------------------ табличный «Отбор»


def _n(n: int, one: str, few: str, many: str) -> str:
    n10, n100 = n % 10, n % 100
    w = one if n10 == 1 and n100 != 11 else few if 2 <= n10 <= 4 and not 12 <= n100 <= 14 else many
    return f"{n} {w}"


def coverage(sel: dict[str, Any]) -> dict[str, Any]:
    """Охват «Отбора» (этап Д1): сколько найдено, сколько дошло до сравнения, кто не рассмотрен и почему, какие
    направления поиска не выполнены. Только из сохранённого результата — работает и для старых заседаний (у них часть
    счётчиков просто отсутствует). complete — ничего не потеряно по пути: все направления выполнены, предел никого не
    отрезал, все «подходят» разобраны, таблица — без недошедших."""
    disc = sel.get("discovery") or {}
    plan = (disc.get("plan") or {}).get("counts") or {}
    cap = disc.get("cap") or {}
    comp = disc.get("completeness") or {}
    method = sel.get("method") or "table"
    pending = sel.get("pending") or []
    lines: list[str] = []
    gaps: list[str] = []
    cut = [p for p in pending if "за пределом" in str(p.get("reason") or "")]
    n_cut = int(cap.get("cut") or len(cut))
    total = int(sel.get("candidates") or 0) + (n_cut if method == "dossier" else 0)
    if sel.get("start") == "check":
        lines.append(f"Ваш список: {_n(total, 'строка', 'строки', 'строк')}.")
    elif total:
        share = comp.get("share")
        lines.append(f"Найдено кандидатов: {total}" + (f", полнота списка ≈ {round(share * 100)}% (оценка по повторным "
                                                       f"находкам)" if isinstance(share, (int, float)) else "") + ".")
    if plan.get("total"):
        t = f"Направления поиска: выполнено {plan.get('done', 0)} из {plan['total']}"
        if plan.get("required"):
            t += f" (обязательных {plan.get('required_done', 0)} из {plan['required']})"
        lines.append(t + ".")
        nd = plan.get("not_done") or []
        if nd:
            gaps.append(f"Не выполнены направления поиска: {'; '.join(nd[:3])}" + (" …" if len(nd) > 3 else "")
                        + " — в них могут найтись другие кандидаты.")
    if n_cut:
        lines.append(f"За пределом списка ({cap.get('limit') or '—'}) не проверялись: {n_cut}.")
        gaps.append(f"{_n(n_cut, 'найденный кандидат', 'найденных кандидата', 'найденных кандидатов')} не "
                    + ("проверялся (предел списка) — это может быть подходящий." if n_cut % 10 == 1 and n_cut % 100 != 11
                       else "проверялись (предел списка) — среди них может быть подходящий."))
        if cap.get("uncovered"):
            gaps.append(f"Без места в пределе остались обязательные поиски: {'; '.join(cap['uncovered'][:3])}.")
    if method == "dossier":
        st = sel.get("dossier_stats") or {}
        groups = sel.get("groups") or {}
        fit, maybe = len(groups.get("fit") or []), len(groups.get("maybe") or [])
        if st:
            got = int(st.get("searched", 0)) + int(st.get("memory", 0))
            t = f"Досье собрано: {got} из {st.get('total', got)}"
            if st.get("memory"):
                t += f", из них по памяти модели {st['memory']}"
            lines.append(t + ".")
            if st.get("total") and got < st["total"]:
                gaps.append(f"У {st['total'] - got} компаний досье не собрано — они «под вопросом» без данных.")
        rv = sel.get("review") or {}
        if rv.get("parts"):
            lines.append(f"«Подходят» ({rv.get('fit', fit)}) председатель разобрал {rv['parts']} частями с полными досье"
                         + (f"; не разобрано частей: {rv['failed_parts']}" if rv.get("failed_parts") else "") + ".")
            if rv.get("failed_parts"):
                gaps.append(f"Не разобрано частей списка «подходят»: {rv['failed_parts']} — их компании в выводе "
                            "председателя только коротко.")
        elif fit > 200:
            lines.append(f"В выводе председателя — 200 из {fit} «подходят».")
            gaps.append(f"{fit - 200} «подходят» не попали в вывод председателя (старое заседание без разбора частями).")
        if maybe:
            gaps.append(f"У {_n(maybe, 'компании', 'компаний', 'компаний')} «под вопросом» не подтверждены условия — "
                        f"подтверждение может добавить {'её' if maybe == 1 else 'их'} к «подходят».")
    else:
        ranked = len(sel.get("ranking") or [])
        excl = len(sel.get("excluded") or [])
        rest = len([p for p in pending if p not in cut])
        lines.append(f"Подробно сравнено (таблица): {ranked}" + (f"; исключено при отсеве: {excl}" if excl else "")
                     + (f"; не дошли до таблицы: {rest}" if rest else "") + ".")
        if rest:
            gaps.append(f"{_n(rest, 'кандидат', 'кандидата', 'кандидатов')} не дошли до таблицы (предел подробной "
                        "проверки) — они не сравнивались с победителем.")
    if lines:  # одна строка о необработанных — та же в отчёте, Excel, файле финалистов и боте (этап Ж)
        from .outcome import unprocessed
        lines.append(unprocessed(sel)["line"])
    complete = not gaps or (method == "dossier" and all("под вопросом" in g for g in gaps))
    return {"lines": lines, "gaps": gaps, "complete": complete, "found": total, "cut": n_cut, "plan": plan}


def _dossier(d: dict[str, Any]) -> dict[str, Any]:
    """«Отбор» по досье: решения нет (его принимают «Дебаты»), экран — список и его охват: что могло бы его изменить."""
    sel = d.get("selection") or {}
    groups = sel.get("groups") or {}
    fit, maybe, unfit = (len(groups.get(k) or []) for k in ("fit", "maybe", "unfit"))
    if not (fit or maybe or unfit):
        return {}
    cov = coverage(sel)
    changes = [{"kind": "coverage", "text": g} for g in cov["gaps"]]
    return {"kind": "dossier", "status": "list", "title": TITLE["list"], "leader": [],
            "head": f"Подходят {fit} · под вопросом {maybe} · не подходят {unfit}", "covers": [], "reasons": [],
            "rows": [], "changes": changes[:8], "conditions": False,
            "scope": "в вашем списке" if sel.get("start") == "check" else "среди найденных; лучших выберет обсуждение",
            "evidence": {"objects": fit + maybe + unfit}, "coverage": cov}


def _selection(d: dict[str, Any]) -> dict[str, Any]:
    sel = d.get("selection") or {}
    if sel.get("method") == "dossier":
        return _dossier(d)
    rank = list(sel.get("ranking") or [])
    elig = sel.get("eligibility") or {}
    # статус, причины и решение — из единой структуры итога (этап Ж): те же, что в Excel и отчёте
    from .outcome import rows as outcome_rows
    ranked = {r["id"]: r for r in outcome_rows(sel) if r.get("rank") is not None}
    code = {"eligible": "eligible", "conditional": "pending", "violates": "excluded", "ranked": "open"}

    names = {o.get("id"): o.get("name") or o.get("id") for o in sel.get("objects") or []}

    def nm(oid: str) -> str:
        return (ranked.get(oid) or {}).get("name") or names.get(oid) or oid

    def status(oid: str) -> str:
        return code.get((ranked.get(oid) or {}).get("status", ""), "open") if elig else "open"

    def why(oid: str) -> list[str]:
        return list((ranked.get(oid) or {}).get("issues") or [])

    ok = [r["object"] for r in rank if status(r["object"]) != "excluded"]
    win = next((i for i, r in ranked.items() if r.get("winner")), ok[0] if ok else "")
    reasons: list[str] = []
    changes: list[dict[str, str]] = []

    def change(kind: str, text: str) -> None:
        if text and all(c["text"] != text for c in changes):
            changes.append({"kind": kind, "text": text})

    if not rank:
        st = "unfinished"
        reasons.append("Таблица не заполнена — ранга нет.")
    elif not win:
        st = "none_fit"
        reasons.append("Обязательные условия нарушают все объекты таблицы.")
        for r in rank[:2]:
            w = why(r["object"])
            if w:
                change("condition", f"Если у {nm(r['object'])} нарушение установлено ошибочно ({w[0]}) — он первый "
                                    f"по баллам.")
    else:
        st = "final"
        if status(win) == "pending":
            reasons.append(f"У {nm(win)} не подтверждено: {'; '.join(why(win))}.")
            nxt = next((x for x in ok if x != win), "")
            for w in why(win):
                change("condition", f"Подтвердить у {nm(win)} «{w.split(':', 1)[0]}»: подтвердится — {nm(win)} "
                                    f"остаётся первым; нет — {nm(nxt) if nxt else 'подходящих не останется'}.")
        for r in rank:
            if r["object"] == win:
                break
            w = why(r["object"])
            change("condition", f"{nm(r['object'])} выше по баллам, но исключён ({w[0] if w else 'нарушение'}). "
                                f"Если нарушение установлено ошибочно — первым стал бы он.")
        top_moves = [x for x in sel.get("voi") or []
                     if (x.get("best") == 1 and x.get("object") != win) or (x.get("object") == win and x.get("worst", 1) > 1)]
        for x in top_moves[:3]:
            change("cell", f"{nm(x.get('object'))}: {x.get('text')}")
        if top_moves:
            reasons.append("Невыясненные ячейки таблицы могут поменять первое место.")
        for x in sel.get("sensitivity") or []:  # кто обгонит решение при другом весе (исключённые не в счёт)
            if x.get("a") == win and status(x.get("b", "")) != "excluded" and x.get("text"):
                change("weight", x["text"][:1].upper() + x["text"][1:] + ".")
        if reasons:
            st = "preliminary"
    rows = []
    counts = {k: 0 for k in ROW_RU}
    for r in rank:  # счёт допуска — по всем строкам ранга, на карточке — первые SHOWN_ROWS (этап Ж)
        counts[status(r["object"])] += 1
    for r in rank[:SHOWN_ROWS]:
        oid = r["object"]
        s = status(oid)
        rows.append({"label": oid, "title": nm(oid), "place": r.get("rank"), "score": r.get("score"), "status": s,
                     "status_ru": ROW_RU[s], "issues": why(oid) if s != "eligible" else [], "winner": oid == win,
                     "vote_leader": oid == (rank[0]["object"] if rank else "")})
    cov = coverage(sel)
    for g in cov["gaps"]:  # что не дошло до сравнения — тоже может изменить выбор
        change("coverage", g)
    if sel.get("condition_rules") is False and any(a.get("knockout") for a in sel.get("attributes") or []):
        changes.insert(0, {"kind": "rules", "text": "Правила допуска по обязательным условиям выключены в "
                           "настройках: лидер — по баллам таблицы. С включёнными правилами объект с нарушенным "
                           "условием не мог бы стать первым."})
    scope = ("в вашем списке" if sel.get("start") == "check" and cov["complete"] else
             "лучший среди проверенных — не все найденные сравнивались" if not cov["complete"] else
             "среди найденных и проверенных — полнота открытого рынка не гарантируется")
    head = nm(win) if win else ("Никто не прошёл обязательные условия" if rank else "Решение не принято")
    return {"kind": "selection", "status": st, "title": TITLE[st], "leader": [win] if win else [], "head": head,
            "covers": [],
            "reasons": reasons, "rows": rows, "counts": counts, "more": max(0, len(rank) - len(rows)),
            "changes": changes[:8], "conditions": bool(elig), "scope": scope,
            "evidence": {"objects": len(rank)}, "coverage": cov}
