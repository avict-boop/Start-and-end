"""Этап A аудита 10.12: сценарии аудита, где программа искажала данные, — теперь с правильным результатом."""

import asyncio
import json

from council import selection as S
from council.client import Completion
from council.config import CouncilConfig
from council.mock import MockClient
from council.session import Council


OLD = "Мощность компании Acme составляет 100 тысяч капсул в год."
NEW = "Мощность компании Acme составляет 200 тысяч капсул в год."
URL = "https://acme.example/factory"


def cfg(tmp_path, mode):
    return CouncilConfig.model_validate({"chair": "a", "mode": mode, "runs_dir": str(tmp_path),
        "members": [{"name": n, "model": f"m/{n}"} for n in "abcd"]})


class ReusedClaimIds(MockClient):
    async def complete(self, model, messages, **kw):
        comp = await super().complete(model, messages, **kw)
        meta = kw.get("meta") or {}
        stage = meta.get("stage")
        out = json.loads(comp.text)
        if stage in ("proposal", "revision"):
            statement = OLD if stage == "proposal" else NEW
            out["claims"] = [{"text": statement, "basis": "memory", "volatility": "changes_fast"}]
            out["summary"] = statement + " Это единственное численное утверждение этого варианта. Перед выбором контрагента необходимо учитывать достоверность и период данных."
            out.pop("edits", None)
        elif stage in ("arbitration", "recheck"):
            out = {"checked_claims": [{"claim_id": cid, "status": "confirmed" if stage == "arbitration" else "unclear",
                "note": "Only the OLD number was found" if stage == "arbitration" else "The new number could not be verified",
                "sources": [{"url": URL, "quote": OLD, "material_seen": "page", "relation": "supports"}]
                    if stage == "arbitration" else []} for cid in meta["claims"]]}
            comp.citations = [URL]
        elif stage == "verdict":
            ok = meta.get("evidence_ok") or []
            out["final_answer"] = NEW + " [E1]"
            out["known"] = [{"statement": NEW, "evidence_ids": ok[:1],
                "claim_ids": [(meta.get("claims_ok") or {})[ok[0]]]}] if ok else []
        elif stage == "semantic":
            # Even an auditor flag does not change the final status.
            out = {"items": [{"item_id": i, "status": "contradicted", "reason": "200 was not verified"}
                             for i in meta.get("items") or []]}
        comp.text = json.dumps(out, ensure_ascii=False)
        return comp


async def old_pages(urls, quotes=None, **kw):
    return {u: {"status": "ok", "code": 200, "text_len": 3000, "text": (OLD + " ") * 60,
                "quotes": {q: q == OLD for q in (quotes or {}).get(u, [])}} for u in urls}


def test_e01_revised_claim_does_not_inherit_old_confirmation(tmp_path):
    """Аудит 10.12, E01: «100 тыс.» подтверждено; после доработки «200 тыс.», новая проверка — «не выяснено».
    Подтверждение старого числа не должно доставаться новому."""
    c = Council(cfg(tmp_path, "research"), ReusedClaimIds(delay=0), seed=3, link_checker=old_pages)
    r = asyncio.run(c.run("Исследовать мощность производителя Acme", mode="research"))
    led = r.research["ledger"]
    assert any(e["stage"] == "recheck" for e in r.transcript)
    by_text = {}
    for x in led["claims"]:
        by_text.setdefault(x["text"], set()).add(x["status"])
    assert "confirmed" not in by_text.get(NEW, set()), led["claims"]
    assert len({x["id"] for x in led["claims"]}) == len(led["claims"])  # у разных утверждений — разные номера
    assert not any(k.statement == NEW for k in r.verdict.known)


def test_e02_negation_is_not_a_duplicate():
    from council import research as R
    yes = R._claim_key("Компания Acme производит капсулы на собственном заводе в Китае.")
    no = R._claim_key("Компания Acme не производит капсулы на собственном заводе в Китае.")
    more = R._claim_key("Компания Acme производит капсулы на своём собственном заводе в Китае.")
    assert not R._same_claim(yes, no)
    assert R._same_claim(yes, more)


def test_e03_only_supporting_sources_count_as_known():
    from council import research as R
    ledger = {"claims": [{"id": "A-C1", "status": "confirmed", "evidence": ["E1", "E2"], "support": ["E1"]}],
              "evidence": [{"id": "E1", "url": "https://a.example"}, {"id": "E2", "url": "https://b.example"}]}
    assert R.confirmed_ids(ledger) == {"E1"}
    ledger["evidence"][0]["link"] = "dead"
    assert R.confirmed_ids(ledger) == set()
    # старый реестр без support — как раньше, по evidence
    old = {"claims": [{"id": "A-C1", "status": "confirmed", "evidence": ["E1"]}], "evidence": [{"id": "E1"}]}
    assert R.confirmed_ids(old) == {"E1"}


def test_e04_downgrade_reaches_duplicates():
    from council import research as R
    ledger = {"claims": [
        {"id": "A-C1", "status": "unclear", "evidence": ["E1"], "support": [], "notes": ["цитата не найдена"]},
        {"id": "B-C1", "duplicate_of": "A-C1", "status": "confirmed", "evidence": ["E1"], "support": ["E1"],
         "quote_found": True}],
        "evidence": [{"id": "E1"}]}
    R.sync_duplicates(ledger)
    dup = ledger["claims"][1]
    assert dup["status"] == "unclear" and dup["support"] == [] and "quote_found" not in dup
    assert R.confirmed_ids(ledger) == set()


def test_e05_dossier_without_sources_is_not_fit(tmp_path):
    c = Council(cfg(tmp_path, "selection"), DossierNoSources(delay=0), seed=3, link_checker=no_network)
    r = asyncio.run(c.run("Проверить производителя", mode="selection"))
    sel = r.selection
    assert sel["method"] == "dossier"
    assert sel["groups"]["fit"] == []
    assert len(sel["groups"]["maybe"]) == 3
    st = sel["dossier_stats"]
    assert st["with_sources"] == 0 and st["opened"] == 0 and st["checked"] == 0
    assert all("нет источника" in o["reason"] for o in sel["objects"])


def test_e06_dossier_of_other_company_is_rejected(tmp_path):
    c = Council(cfg(tmp_path, "selection"), DossierWrongNames(delay=0), seed=3, link_checker=no_network)
    r = asyncio.run(c.run("Проверить производителя", mode="selection"))
    sel = r.selection
    assert sel["groups"]["fit"] == []
    assert sel["dossier_stats"]["mismatch"] == 3
    assert all((o["dossier"].get("name") or "") != "UNRELATED ENTITY" for o in sel["objects"])
    assert all("другой компании" in o["reason"] for o in sel["objects"])


def test_e07_different_zones_different_names_not_merged():
    a = {"id": "O1", "name": "Northern Capsules", "website": "https://nutraplant.com", "angles": ["a", "b"],
         "dossier": {"fit": "yes", "facts": "Claims own factory", "sources": ["https://nutraplant.com/factory"]}}
    b = {"id": "O2", "name": "Southern Trading", "website": "https://nutraplant.net", "angles": ["c"],
         "dossier": {"fit": "no", "facts": "Independent distributor", "sources": ["https://nutraplant.net/about"]}}
    out, n = S.merge_by_site([dict(a), dict(b)])
    assert n == 0 and len(out) == 2


def test_e07_merge_keeps_both_dossiers_and_flags_conflict():
    from council.modes.selection import dossier_group
    a = {"id": "O1", "name": "Nutraplant", "website": "https://nutraplant.com", "angles": ["a", "b"], "link": "ok",
         "dossier": {"fit": "yes", "facts": "Own factory", "sources": ["https://nutraplant.com/factory"]}}
    b = {"id": "O2", "name": "Nutraplant Ltd", "website": "https://nutraplant.net", "angles": ["c"],
         "dossier": {"fit": "no", "facts": "Distributor", "sources": ["https://nutraplant.net/about"]}}
    out, n = S.merge_by_site([a, b])
    assert n == 1 and len(out) == 1
    head = out[0]
    assert head["other_dossiers"][0]["facts"] == "Distributor"
    assert head["dossier_conflict"] is True
    assert dossier_group(head) == "maybe"


class DossierNoSources(MockClient):
    async def complete(self, model, messages, **kw):
        comp = await super().complete(model, messages, **kw)
        meta = kw.get("meta") or {}
        if meta.get("stage") == "frame":
            comp.text = json.dumps({"refined_question": "Проверить фабрики", "start": "check",
                "objects": ["Alpha Capsules", "Beta Capsules", "Gamma Capsules"],
                "attributes": [{"name": "Своя фабрика", "kind": "bool", "screen": True}]})
        if meta.get("stage") == "dossier":
            comp.text = json.dumps({"items": [{"n": i + 1, "fit": "yes", "facts": "Own factory claimed"}
                                               for i, _ in enumerate(meta["objects"])]})
        return comp


class DossierWrongNames(DossierNoSources):
    async def complete(self, model, messages, **kw):
        comp = await super().complete(model, messages, **kw)
        meta = kw.get("meta") or {}
        if meta.get("stage") == "dossier":
            comp.text = json.dumps({"items": [{"n": i + 1, "name": "UNRELATED ENTITY", "fit": "yes",
                "facts": "These facts describe a different company"} for i, _ in enumerate(meta["objects"])]})
        return comp


async def no_network(urls, **kw):
    raise AssertionError("источников нет — скачивать нечего")


# ---------------------------------------------------------------- A4: ввод и экспорт
def test_xlsx_formula_without_value_is_shown_with_warning():
    import io
    from openpyxl import Workbook
    from council.attachments import load_attachment
    wb = Workbook()
    wb.active.append(["Quantity", "Unit price", "Total"])
    wb.active.append([2, 10, "=A2*B2"])
    out = io.BytesIO()
    wb.save(out)
    att = load_attachment(out.getvalue(), "sales.xlsx")
    assert "=A2*B2" in att.text and "формул" in att.warning


def test_csv_truncation_is_marked():
    from council.attachments import documents_block, load_attachment
    att = load_attachment("\n".join(f"ROW_{n}" for n in range(3001)).encode(), "register.csv")
    assert att.truncated and "3001" in att.warning
    assert "truncated" in documents_block([att])


def test_followup_same_name_new_content_replaces_old():
    from council.attachments import documents_block, load_attachment, merge
    res = merge([load_attachment(b"price=100", "prices.txt")], [load_attachment(b"price=900", "prices.txt")])
    assert len(res) == 1 and "900" in documents_block(res)
    same = merge([load_attachment(b"x=1", "a.txt")], [load_attachment(b"x=1", "a.txt")])
    assert len(same) == 1


def test_export_never_writes_model_text_as_formula():
    import io
    from openpyxl import load_workbook
    from council.reports.xlsx import dossier_xlsx
    sel = {"groups": {"fit": ["O1"], "maybe": [], "unfit": []},
           "objects": [{"id": "O1", "name": "=HYPERLINK(\"http://x\",\"y\")", "website": "",
                        "dossier": {"fit": "yes", "facts": "=1+1", "sources": []}}]}
    wb = load_workbook(io.BytesIO(dossier_xlsx(sel)))
    assert all(c.data_type != "f" for ws in wb.worksheets for row in ws.iter_rows() for c in row)


def _core_cfg(**extra):
    return CouncilConfig.model_validate({"chair": "a", "chair_proposes": False, "json_retries": 1,
        "members": [{"name": n, "model": f"m/{n}"} for n in "abcde"], **extra})


def test_context_reaches_every_stage():
    sentinel = "PRIVATE_CONSTRAINT_734829"
    seen: dict[str, list[str]] = {}

    class Capture(MockClient):
        async def complete(self, model, messages, **kw):
            seen.setdefault((kw.get("meta") or {}).get("stage"), []).append(json.dumps(messages, ensure_ascii=False))
            return await super().complete(model, messages, **kw)

    asyncio.run(Council(_core_cfg(), Capture(delay=0)).run("Choose a supplier", criteria=["Cost", "Risk"],
                                                           context=sentinel))
    for stage in ("proposal", "critique", "revision", "vote", "verdict"):
        assert seen.get(stage) and all(sentinel in m for m in seen[stage]), stage


def test_image_description_not_shifted_to_other_file():
    from council.attachments import Attachment
    from council.schemas import ImageNotes
    council = Council(_core_cfg(), MockClient(delay=0), vision={"m/e": False})
    council.attachments = [Attachment(name="first.png", kind="image", file="first.png", size=5, image_b64="first"),
                           Attachment(name="second.png", kind="image", file="second.png", size=6, image_b64="second")]

    async def partial(*a, **k):
        return ImageNotes(images=[{"name": "second.png", "description": "SECOND IMAGE"}])

    council._ask = partial
    asyncio.run(council._describe_images(council.cfg.active_members, "q"))
    assert council.image_notes["second.png"] == "SECOND IMAGE"
    assert council.image_notes["first.png"] != "SECOND IMAGE"


# ---------------------------------------------------------------- A5: совет
def test_vote_without_quorum_is_flagged():
    from council.client import ProviderError

    class OneBallot(MockClient):
        async def complete(self, model, messages, **kw):
            meta = kw.get("meta") or {}
            if meta.get("stage") == "vote" and meta.get("member") != "b":
                raise ProviderError("vote outage")
            if meta.get("stage") == "verdict":
                prompt = json.dumps(messages, ensure_ascii=False)
                assert "NOT representative" in prompt
            return await super().complete(model, messages, **kw)

    events = []
    c = Council(_core_cfg(), OneBallot(delay=0), seed=1, on_event=lambda ev, **d: events.append({"type": ev, **d}))
    res = asyncio.run(c.run("Compare five approaches", mode="debate"))
    assert len(res.ballots) == 1
    assert any(e.get("type") == "warning" and "проголосовали 1" in e.get("text", "") for e in events)


def test_factcheck_confirmed_without_sources_is_unclear():
    class NoSources(MockClient):
        async def complete(self, model, messages, **kw):
            if (kw.get("meta") or {}).get("stage") == "factcheck":
                return Completion(text=json.dumps({"claims": [{"claim": "From memory", "status": "confirmed",
                                                                "sources": []}]}), model=model, citations=[])
            return await super().complete(model, messages, **kw)

    res = asyncio.run(Council(_core_cfg(fact_check={"enabled": True, "model": "m/checker"}), NoSources(delay=0)).run(
        "Check evidence", mode="quick"))
    assert res.fact_check
    assert all(c["status"] == "unclear" for f in res.fact_check.values() for c in f["claims"])


def test_scores_mapped_by_name_not_position():
    import pytest
    from council.schemas import CritiqueSet
    from council.voting import normalize_critique
    raw = CritiqueSet(reviews=[{"label": "A", "scores": {"Risk": 2, "Price": 9}}])
    with pytest.raises(ValueError):
        normalize_critique(raw, ["A"], ["Cost", "Risk"])
    # переведённые названия по порядку не сопоставляются: «Риск, Стоимость» стали бы «Cost, Risk» наоборот
    # (аудит 13.12, №12) — модель повторит ответ с точными названиями
    for scores in ({"Стоимость": 7, "Риск": 3}, {"Риск": 2, "Стоимость": 9}):
        with pytest.raises(ValueError, match="без перевода"):
            normalize_critique(CritiqueSet(reviews=[{"label": "A", "scores": scores}]), ["A"], ["Cost", "Risk"])
    loose = CritiqueSet(reviews=[{"label": "A", "scores": {"risk.": 3, " COST ": 7}}])
    assert normalize_critique(loose, ["A"], ["Cost", "Risk"]).reviews[0].scores == {"Cost": 7, "Risk": 3}


def test_cached_exact_answer_is_revalidated():
    from council.checkpoint import Journal
    from council.schemas import Proposal
    journal = Journal(None)
    first = Council(_core_cfg(), MockClient(delay=0), journal=journal)
    asyncio.run(first._ask(first.cfg.member("b"), "proposal", "same prompt", Proposal))
    second_client = MockClient(delay=0)
    second = Council(_core_cfg(), second_client, journal=journal)
    calls = []

    def strict(p):
        calls.append(1)
        return p

    asyncio.run(second._ask(second.cfg.member("b"), "proposal", "same prompt", Proposal, check=strict))
    assert calls


def test_e08_tonnes_and_kilograms_on_one_scale():
    a = S.Attribute(name="Мощность", kind="number", unit="кг/год")
    assert S._cell_value(a, {"value": "1", "unit": "т/год", "status": "confirmed"}) == 1000
    assert S._cell_value(a, {"value": "500", "unit": "кг/год", "status": "confirmed"}) == 500
    assert not S.values_agree({"value": "100 кг"}, {"value": "100 т"}, "number")
    assert S.values_agree({"value": "1 т"}, {"value": "1000 кг"}, "number")
