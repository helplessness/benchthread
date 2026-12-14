from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from plugins.paper_research_workflow.wiki import entity_extraction, measurements
from scripts.tests.wiki_materials_fixture import DOC, TABLE, seed_materials
from tcode_agent.server import wiki_api, wiki_review
from tcode_agent.server.paper_wiki_loader import paper_wiki_module


def changes(proposal):
    return [change for op in proposal["review_model"]["operations"] for change in op["claim_changes"]
            if change["after"]["scope"].get("schema") == measurements.SCHEMA]


@pytest.fixture
def example(tmp_path, monkeypatch):
    wiki = paper_wiki_module().PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path),
                                             vector_search_enabled=False)
    proposal = seed_materials(wiki)

    def resolve(req, workspace_id):
        if workspace_id != "fixture":
            raise HTTPException(403)
        return wiki, SimpleNamespace(user_id="fixture")
    monkeypatch.setattr(wiki_api, "_paper_wiki_store_for_request", resolve)
    app = FastAPI()
    app.include_router(wiki_api.router)
    client = TestClient(app)

    def action(p, mode, ids=(), **args):
        return client.post(f"/api/paper-wiki/proposals/{p['proposal_id']}/review",
                           json={"action": "measurements", "workspace_id": "fixture", "mode": mode,
                                 "hash": p["proposal_hash"], "change_ids": list(ids), **args})
    return wiki, proposal, action


def apply(store, p, ids):
    selection = {"operations": []}
    for op in p["review_model"]["operations"]:
        checked = [change["change_id"] for change in op["claim_changes"] if change["change_id"] in ids]
        if checked:
            selection["operations"].append({"operation_index": op["operation_index"], "include_operation": True,
                                            "accepted_claim_change_ids": checked})
    return store.approve_and_apply_proposal(p["proposal_id"], actor="fixture", expected_hash=p["proposal_hash"],
                                            selection=selection)


def test_unknown_type_does_not_discard_or_relabel(example):
    store, p, action = example
    rows = changes(p)
    assert len(rows) == 5
    scopes = [r["after"]["scope"] for r in rows]
    assert [s["conditions"] for s in scopes[:2]] == ["300 K", "350 K"]
    assert all(s["entity_type"] is None and s["suggested_type"] == "材料" for s in scopes[:4])
    assert scopes[4]["entity_type"] == "material" and not scopes[4]["attribution_pending"]
    assert scopes[3]["verification_issue"]
    assert not any(s.get("verification_issue") for s in [*scopes[:3], scopes[-1]])
    assert not any(s.get("protein_key") for s in scopes)
    assert scopes[0]["provenance"][0]["row_index"] == 1
    assert scopes[1]["provenance"][0]["column_index"] == 3
    assert action(p, "options", source_id="share").status_code == 403
    assert action(p, "options", workspace_id="another").status_code == 403
    assert action(p, "options", hash="stale").status_code == 409
    with pytest.raises(paper_wiki_module().WikiValidationError, match="核实"):
        apply(store, p, [rows[0]["change_id"]])
    with pytest.raises(paper_wiki_module().WikiValidationError, match="核实"):
        apply(store, p, [rows[3]["change_id"]])
    # Partial approval leaves every unresolved record pending even for a client
    # that omitted retain_unselected.
    result = apply(store, p, [rows[4]["change_id"]])
    assert len(changes(store.get_proposal(result["remaining_proposal_id"]))) == 4


def test_batch_existing_page_and_conflicts(example):
    store, p, action = example
    ids = [c["change_id"] for c in changes(p)]
    options = action(p, "options", q="薄膜").json()["options"]
    target = options[0]["target"]
    assert len(options) == 1 and options[0]["same_paper"]
    for title in ("薄膜样品", "样品 D"):
        assert action(p, "assign", ids[:2], target={"title": title, "page_type": "material"}).status_code == 409

    assert action(p, "assign", ids[:3], target=target).status_code == 400
    assert action(p, "assign", ids[:2], target={**target, "revision": 999}).status_code == 409
    assert action(p, "assign", ids[:2], target={**target, "page_id": "foreign"}).status_code == 409
    response = action(p, "assign", ids[:2], target=target)
    assert response.status_code == 200, response.text
    assert not store.get_page(target["page_id"])["claims"]
    child = store.get_proposal(response.json()["proposal_id"])
    assert action(p, "assign", ids[:2], target=target).status_code == 409
    assert child["validation"]["evidence_snapshot"] == p["validation"]["evidence_snapshot"]
    approved = [c["change_id"] for c in changes(child) if c["after"]["scope"].get("reviewed_edit")]
    assert len(approved) == 2
    apply(store, child, approved)
    page = store.get_page(target["page_id"])
    assert len(store.article_measurements(page)) == 2
    assert page["summary"] == "已有资料，保留这段文字。"
    assert all(c["scope"]["entity"]["title"] == "薄膜样品" for c in page["claims"])
    assert all(c["evidence_ids"] == ["ev-materials"] for c in page["claims"])


def test_correct_then_stage_new_entity(example):
    store, p, action = example
    item = changes(p)[3]
    target = {"page_type": "material", "title": "样品 C"}
    key = item["change_id"]
    assert action(p, "assign", [key], target=target).status_code == 400
    correction = dict(value="98", metric="电导率", condition="310 K", unit="S/m", error="", quote=TABLE.splitlines()[4])
    assert action(p, "verify", [key], correction=correction).status_code == 400
    for invalid in ({"condition": ""}, {"unit": ""}, {"condition": "310 °C"},
                    {"quote": TABLE.splitlines()[1], "value": "12", "condition": "300 K"}):
        assert action(p, "verify", [key], correction={**correction, "value": "18", **invalid}).status_code == 400
    response = action(p, "verify", [key], correction={**correction, "value": "18"})
    assert response.status_code == 200, response.text

    fixed = store.get_proposal(response.json()["proposal_id"])
    assert action(fixed, "assign", [key], target={**target, "page_type": "not-allowed"}).status_code == 400
    result = action(fixed, "assign", [key], target=target)
    assert result.status_code == 200, result.text
    child = store.get_proposal(result.json()["proposal_id"])
    entry = changes(child)[-1]
    assert entry["after"]["scope"]["metrics"][0]["value"] == 18
    assert entry["after"]["scope"]["entity_name"] == "样品 C"
    assert "verification_issue" not in entry["after"]["scope"]
    applied = apply(store, child, [entry["change_id"]])
    page = store.get_page(applied["applied_page_ids"][0])
    assert page["title"] == "样品 C"
    assert page["source_doc_ids"] == [DOC]
    assert page["claims"][0]["scope"]["provenance"][0]["row_index"] == 4


def test_agent_can_only_suggest_in_document(example, monkeypatch):
    store, p, action = example
    ids = [c["change_id"] for c in changes(p)][:2]
    assert not action(p, "options", q="样品 A").json()["options"][0]["same_paper"]

    async def fake(store, batch, *, attribution):
        assert attribution and len(batch["measurements"]) == 2
        names = [c["title"] for c in batch["choices"]]
        assert "样品 A" not in names
        return {"index": names.index("薄膜样品"), "reason": "待人工核对"}

    monkeypatch.setattr(wiki_review, "judge", fake)
    assert action(p, "suggest", ids).json()["option"]["title"] == "薄膜样品"
    assert store.get_proposal(p["proposal_id"])["status"] == "pending_review"

    async def fake_bad(*a, **kw):
        return {"index": 999, "reason": "ignored"}

    monkeypatch.setattr(wiki_review, "judge", fake_bad)
    # A repeated, unchanged request is served from the verification cache.
    assert action(p, "suggest", ids).json()["calls"] == 0
    assert action(p, "suggest", ids[:1]).status_code == 502


def test_domain_independent_paragraphs_and_deduplication():
    for text in ("样品 A，300 K，实测电导率 12 S/m。", "样品 B 的熔点为 125 °C。", "实测为 2.7 μΩ·cm。"):
        batches, _ = entity_extraction._measurement_batches({"l2_chunks": [{"text": text, "chunk_id": "x"}]})
        assert batches and batches[0][0] == "text"
    def key(metric="电导率", unit="S/m", name="A", value=12):
        return measurements.identity({"entity_name": name, "metrics": [{"metric": metric, "value": value, "unit": unit}]})
    assert len({key(), key("离子电导率"), key("电子电导率"), key("σ"), key("ρ"), key(name="B")}) == 6
    assert key(unit="MPa") != key(unit="mPa")
    assert key(value=12.0000000001) != key()
    assert float(measurements.parse_number("1.2 × 10⁻³")[0]) == 0.0012
    assert measurements.parse_number("2–5") is None
    assert measurements.parse_number("1e400") is None
    assert not list(measurements._observed("10 ± 2 S/m", "2"))
    assert not list(measurements._observed("312 S/m", "12"))


def test_no_enabled_types_still_extracts_zero_and_small_observations(tmp_path, monkeypatch):
    import asyncio

    quote = "样品 Q 的电导率实测为 1.2 × 10⁻¹² S/m。"
    chunk = {"chunk_id": "results-1", "kind": "paragraph", "text": quote}
    library = SimpleNamespace(
        get_record=lambda *a, **kw: {"l2_chunks": [chunk]},
        ensure_evidence_for_references=lambda *a, **kw: {"chunk_evidence_ids": {"results-1": "ev-1"}},
    )
    wiki = SimpleNamespace(workdir=tmp_path, list_entity_types=lambda: {"types": []})

    async def measured(workdir, rules, pieces, *, table_mode):
        assert rules == {} and pieces == {"S1": quote} and not table_mode
        return [{"type_id": "not_registered", "source": "S1", "entity": "样品 Q", "value": "1.2e-12",
                 "unit": "S/m", "metric": "电导率", "quote": quote}]

    monkeypatch.setattr(entity_extraction, "_extract_measurements", measured)
    ops, claims, warnings = asyncio.run(entity_extraction.extract_entity_operations(wiki, library, DOC))
    assert ops == [] and len(claims) == 1, warnings
    s = claims[0]["scope"]
    assert s["entity_type"] is None and s["suggested_type"] == "not_registered"
    assert s["attribution_pending"] and not s.get("verification_issue")
    assert s["measurement"]["raw_value"] == "1.2e-12" and "1.2e-12" in claims[0]["statement"]
    assert measurements.parse_number(0) == ("0", "")
    chunk["text"] = "实测电导率 12 S/m。"

    async def unnamed(*args, **kwargs):
        return [{"source": "S1", "metric": "电导率", "entity": "", "value": 12,
                 "unit": "S/m", "quote": chunk["text"]}]

    monkeypatch.setattr(entity_extraction, "_extract_measurements", unnamed)
    _, unnamed_claims, _ = asyncio.run(entity_extraction.extract_entity_operations(wiki, library, DOC))
    assert len(unnamed_claims) == 1 and unnamed_claims[0]["scope"]["attribution_pending"]
    assert unnamed_claims[0]["statement"] == "未注明对象 电导率 = 12 S/m"
    chunk["text"] = "无定量观测。"
    assert asyncio.run(entity_extraction.extract_entity_operations(wiki, library, DOC)) == ([], [], [])


def test_observation_checks_do_not_accept_partial_or_swapped_values():
    def issue(quote, value=12, unit="MPa", error="", condition="", source=None):
        scope = {"source_quote": quote, "metrics": [{"metric": "强度", "value": value, "unit": unit}],
                 "measurement": {"error": error}, "conditions": condition}
        return measurements.verify(scope, {"text": source or quote}, {"quote_match": True})

    assert not issue("强度为 12 MPa。")
    assert issue("强度为 12 mPa。")
    assert "未确认" in issue("强度为 12 和 20 MPa。")
    assert "指标名" in issue("读数为 12 和 20 MPa。")
    assert "未找到对应单位" in issue("强度为 12 mPa。")
    assert issue("强度为 12 MPa。", source="强度为 12 mPa。")
    assert issue("强度为 12 MPa/s。")
    assert issue("强度为 12 ± 2 MPa。")
    assert issue("强度为 12 ± 2 MPa。", error="3")
    assert not issue("强度为 12 ± 2 MPa。", error="2")
    assert issue("强度为 13 MPa，另一组为 12 MPa。")
    assert issue("强度为 8 – 12 MPa。")
    assert issue("强度为 −12 MPa。")
    assert issue("在 350 K 下强度为 12 MPa。", condition="300 K")
    assert not issue("在 350 K 下强度为 12 MPa。", condition="350 K")
    assert issue("在 350 K 下强度为 12 MPa。", condition="350 °C")
    assert issue("在 -350 K 下强度为 12 MPa。", condition="350 K")
    assert measurements.unit_key("m·s") != measurements.unit_key("ms")
    assert measurements.unit_key("m²") != measurements.unit_key("m2")
    assert not measurements.QUANTITY.search("Examples from 2020 and 2021 were compared.")
    assert not measurements.parse_number("1e-9999999")
    assert measurements.parse_number("1.2 ± 0.1 × 10⁻³") == ("0.0012", "0.0001")


def test_publication_rechecks_legacy_measurements_without_issue_markers(example):
    from copy import deepcopy

    store, original, action = example
    draft = deepcopy(original["operations"][-1]["page"])
    row = next(c for c in draft["claims"] if c.get("scope", {}).get("schema") == measurements.SCHEMA)
    row["scope"]["measurement"]["raw_value"] = "150"
    row["scope"]["metrics"][0]["value"] = 150
    row["statement"] = "样品 D 电导率 = 150 S/m"
    assert "verification_issue" not in row["scope"]
    staged = store.stage_proposal(operations=[{"type": "upsert_page", "page": draft}],
                                  trigger_kind="paper_ingest", trigger_doc_ids=[DOC], created_by="fixture")
    with pytest.raises(paper_wiki_module().WikiValidationError, match="数值"):
        apply(store, staged, [changes(staged)[0]["change_id"]])


def test_legacy_structured_fields_and_multiple_metrics_are_safe():
    a = {"schema": measurements.SCHEMA, "measurement": {"participant": {"tag": "A"}},
         "conditions": [{"temperature": "300 K"}], "metrics": [{"metric": "a", "value": 1}]}
    b = {**a, "metrics": [*a["metrics"], {"metric": "b", "value": 1}]}
    c = {**a, "metrics": []}
    claims = [{"scope": s} for s in (a, b, c, a)]
    assert entity_extraction._dedupe_claims(claims) == claims[:3]


def test_manual_policy_never_invokes_agent(example, monkeypatch):
    store, p, action = example
    ids = [changes(p)[0]["change_id"]]
    wiki_review.write(store, wiki_review.POLICY, {"mode": "manual", "types": []})

    async def unexpected(*a, **kw):
        pytest.fail("manual mode may not invoke an agent")

    monkeypatch.setattr(wiki_review, "judge", unexpected)
    assert action(p, "suggest", ids).status_code == 403
    assert action(p, "options").status_code == 200
    assert action(p, "assign", ids, target={"title": "样品 A", "page_type": "material"}).status_code == 200


def test_unchanged_publication_not_proposed_again_after_manual_assignment(example, monkeypatch):
    from copy import deepcopy

    store, p, action = example
    batch = [c["change_id"] for c in changes(p)][:2]
    target = action(p, "options", q="薄膜").json()["options"][0]["target"]
    result = action(p, "assign", batch, target=target)
    assert result.status_code == 200
    assigned = store.get_proposal(result.json()["proposal_id"])
    a = [c["change_id"] for c in changes(assigned) if c["after"]["scope"]["entity_name"] == "样品 A"]
    assert len(a) == 2
    apply(store, assigned, a[:1])

    def stage():
        return store.stage_proposal(operations=deepcopy(p["operations"]), trigger_kind="paper_ingest",
                                    trigger_doc_ids=[DOC], created_by="fixture")

    repeat = stage()
    scopes = [c["after"]["scope"] for c in changes(repeat)]
    assert [s["conditions"] for s in scopes if s["entity_name"] == "样品 A"] == ["350 K"]
    assert any("已沿用 1 条" in warning for warning in repeat["validation"]["warnings"])
    # A changed source snapshot must prevent reuse even if the ID stayed the same.
    import importlib
    provenance = importlib.import_module(paper_wiki_module().__name__ + ".provenance")
    monkeypatch.setattr(provenance, "snapshot", lambda path, ids: {eid: "new" for eid in ids})
    assert len(changes(stage())) == 5


def test_conflicting_model_owners_for_same_observation_stay_pending(tmp_path, monkeypatch):
    import asyncio
    from scripts.tests.wiki_materials_fixture import CHUNK

    wiki = paper_wiki_module().PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path),
                                             vector_search_enabled=False)
    kinds = ("sample", "material")
    for kind in kinds:
        wiki.save_entity_type(kind, kind.title(), actor="fixture")
        wiki.review_entity_type(kind, "approved", actor="fixture", expected_status="pending")
        wiki.save_entity_extraction(kind, {"enabled": True, "description": "sample", "standalone": True,
                                           "fields": []}, actor="fixture")
    library = SimpleNamespace(
        get_record=lambda *a, **kw: {"l2_chunks": [CHUNK]},
        ensure_evidence_for_references=lambda *a, **kw: {"chunk_evidence_ids": {CHUNK["chunk_id"]: "e1"}},
    )
    quote = TABLE.splitlines()[1]

    async def entities(*a, **kw):
        return [{"type_id": t, "name": "样品 A", "statement": "样品 A 列于表中。",
                 "source": "S1", "quote": quote} for t in kinds]

    async def measured(*a, **kw):
        return [{"type_id": t, "source": "S1", "metric": "电导率", "entity": "样品 A", "value": "12",
                 "condition": "300 K", "unit": "S/m", "quote": quote} for t in kinds]

    monkeypatch.setattr(entity_extraction, "_extract", entities)
    monkeypatch.setattr(entity_extraction, "_extract_measurements", measured)
    ops, claims, _ = asyncio.run(entity_extraction.extract_entity_operations(wiki, library, DOC))
    assert len(ops) == 2
    assert len(claims) == 1 and claims[0]["scope"]["attribution_pending"]
    assert claims[0]["scope"]["entity_type"] is None
    assert not any(c["scope"].get("metrics") for op in ops for c in op["page"]["claims"])
