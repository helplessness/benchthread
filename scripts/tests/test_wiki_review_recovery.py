"""Source recovery and reconciliation must work outside any particular paper."""
import asyncio
from copy import deepcopy
from dataclasses import replace
import importlib

import pytest

from scripts.tests.test_wiki_delegation import decide, run, store  # noqa: F401 (pytest fixture)
from tcode_agent.evidence.store import EvidenceStore, build_evidence_record
from tcode_agent.server import wiki_review as review
from tcode_agent.server.paper_wiki_loader import paper_wiki_module

wiki = paper_wiki_module()
reader = importlib.import_module(wiki.__name__ + ".table_reading")
sources = wiki.review_sources
provenance = wiki.provenance
m = reader.m


def fact_record(quote, *, doc="d", chunk="notes", label="Observation"):
    return build_evidence_record(
        evidence_id="fact:" + chunk, source_type="paper", kind="paper_fact",
        content=label + ": " + quote + "\nEvidence excerpt: unrelated material.",
        metadata={"paper_doc_id": doc, "paper_fact": {"value": quote, "label": label},
                  "paper_anchor": {"doc_id": doc, "chunk_id": chunk, "excerpt": "unrelated material."}},
        defer_embedding=True)


def chunk_record(text, *, doc="d", chunk="notes", **fields):
    return build_evidence_record(
        evidence_id="paper:" + chunk, source_type="paper", kind="paper_chunk", content=text,
        metadata={"paper_doc_id": doc, "paper_chunk": {
            "text": text, "doc_id": doc, "chunk_id": chunk, "page": 2, **fields}},
        defer_embedding=True)


def passage(store, *rows, transform=None):
    claims = []
    for i, (quote, source) in enumerate(rows):
        key = f"p-{i}"
        rec = fact_record(quote, chunk=key)
        for record in [rec, chunk_record(source, chunk=key)]:
            EvidenceStore.add(transform(record, i) if transform else record, workdir=str(store.workdir))
        claims.append({"origin": "paper_library", "claim_id": key, "statement": "Observation: " + quote,
                       "support_status": "supported",
                       "scope": {"source_doc_id": "d", "source_fact_id": key, "fact_label": "Observation"},
                       "evidence_ids": [rec.evidence_id],
                       "evidence_links": [{"evidence_id": rec.evidence_id, "relation": "supports"}]})
    page = {"title": "Reading notes", "page_type": "paper", "canonical_key": "paper:d",
            "claims": claims, "source_doc_ids": ["d"]}
    return store.stage_proposal(operations=[{"type": "upsert_page", "page": page}],
                                trigger_kind="paper_ingest", trigger_doc_ids=["d"], created_by="owner")


def test_linked_excerpt_cannot_prove_itself_or_cross_a_document():
    quote = "The first reader recorded five points."
    owner = fact_record(quote)
    claim = {"statement": "Observation: " + quote, "scope": {}}
    source = chunk_record("Background. " * 170 + "The ﬁrst reader recorded ﬁve points.")
    text, found, anchor = sources.resolve(claim, owner, {source.evidence_id: source})
    assert found == quote and quote in text and anchor["source_version"] == source.source_version
    assert sources.resolve(claim, owner, {})[2]["issue"]
    for other in (chunk_record(quote, doc="other"), replace(source, status="retracted"),
                  replace(source, source_path="other.pdf"), chunk_record(quote + " " + quote)):
        assert sources.resolve(claim, owner, {source.evidence_id: other})[2]["issue"]
    claim["scope"]["review_source"] = {k: anchor[k] for k in ("source_ref", "source_version", "chunk_id")}
    claim["evidence_ids"] = [owner.evidence_id]
    assert not sources.recheck(claim, {owner.evidence_id: owner}, {source.evidence_id: source})
    assert sources.recheck(claim, {owner.evidence_id: owner}, {source.evidence_id: chunk_record(quote)})
    assert provenance.citation_text("µm²") == "μm²" != provenance.citation_text("μm2")
    assert provenance.citation_text("kW") != provenance.citation_text("KW")


def test_page_offsets_are_checked_before_showing_a_span():
    a, b = "alpha and", "beta"
    offsets = [{"page": 5, "start_char": 100, "end_char": 100+len(a)},
               {"page": 6, "start_char": 0, "end_char": len(b)}]
    chunk = {"text": a + "\n\n" + b, "page": 5, "page_span": [5, 6], "source_offsets": offsets}
    scope = {"source_quote": "and beta"}
    location = provenance.locate_chunk(scope, chunk)
    assert location["precision"] == "span" and location["page_span"] == [5, 6]
    assert provenance.locate_chunk({"source_quote": "beta"}, chunk)["page"] == 6
    for bad in ([None], offsets[::-1], [{**offsets[0], "start_char": -1}, offsets[1]],
                [offsets[0], {**offsets[1], "page": 7}]):
        assert provenance.locate_chunk(scope, {**chunk, "source_offsets": bad})["issue"] == "page_ambiguous"


def test_delegation_restores_bibliography_without_dropping_substantive_passages(store):
    ref = "(2019) A catalogue of paper sizes."
    raw = "See Vol. 7, 100–121. 18 Stone, B., Reed, A. (2019) A catalogue of paper sizes."
    original = "The ﬁrst reader recorded the page size."
    draft = passage(store, (ref, raw), (original, "A. " + original))
    done = asyncio.run(run(store, draft))
    res = done["result"]
    assert done["status"] == "completed", done
    assert (res["published"], res["ignored"], res["held"]) == (1, 1, 0)
    held = store.get_proposal(res["remaining_proposal_id"])
    key, = held["disposition"]["ignored"]
    assert decide(store, held, "restore", change_id=key)["ignored"] == []
    restored = store.get_proposal(held["proposal_id"])
    again = asyncio.run(run(store, restored, action="retry_held", count=1,
                            version=restored["disposition"]["version"]))
    assert again["result"]["ignored"] == 1 and again["result"]["published"] == again["result"]["held"] == 0
    assert store.get_proposal(held["proposal_id"])["disposition"]["ignored"] == [key]
    result = store.claim_evidence("p-1")
    rec, = result["evidence"]
    assert result["claim"]["scope"]["review_source"]["source_ref"] == "paper:p-1"
    assert rec["wiki_quote"] in rec["wiki_excerpt"] and "first reader" in rec["wiki_excerpt"]
    assert "wiki_excerpt" not in store.claim_evidence("p-1", expand_source=False)["evidence"][0]
    assert not sources.noise("Other text. " + ref, ref)
    assert not sources.noise("This finding matters. © 2023 Press", "This finding matters. © 2023 Press")


@pytest.mark.parametrize("rewrite,expected", [
    ("The archive was open during the summer.", 1),
    ("The archive was open during the winter.", 0),
    ("The archive was open during the summer. More words here.", 0),
])
def test_completion_is_copied_not_generated_and_receives_new_vote(store, monkeypatch, rewrite, expected):
    fragment = "The archive was open during"
    source = "The archive was open during the summer. More words here."
    p = passage(store, (fragment, source))
    seen = []

    async def judge(store, batch):
        row, = batch
        seen.append(row["statement"])
        return [{"id": row["id"], "risk": "medium" if len(seen) == 1 else "low",
                 "reason": "原句", "completion": rewrite}], {"model": "local", "tokens": 1}

    monkeypatch.setattr(review, "judge", judge)
    job = asyncio.run(run(store, p))
    assert job["status"] == "completed", job
    assert len(seen) == expected + 1 and job["result"]["published"] == expected, job
    if expected:
        claim = store.claim_evidence("p-0")["claim"]
        assert claim["statement"] == "Observation: " + rewrite
        assert claim["scope"]["reviewed_edit"]["original"] == seen[0]


def test_ordered_series_requires_unique_subjects_and_same_count():
    quote = "The widths of Red, Green and Blue were 12, 5.7 and 9 mm respectively."
    scope = {"source_quote": quote, "entity_name": "Green", "measurement": {"raw_value": "5.7"},
             "metrics": [{"value": 5.7, "metric": "widths", "unit": "mm"}]}
    assert m.parallel_reading(scope)
    assert not m.verify(scope, {"text": quote}, {"quote_match": True})
    assert not m.parallel_reading({**scope, "entity_name": "Red"})
    for other in (quote.replace("Green", "Red"), quote.replace("5.7 and ", ""),
                  quote.replace("respectively", ""), quote.replace("9 mm", "9 cm"),
                  quote.replace("5.7", "−5.7")):
        assert not m.parallel_reading({**scope, "source_quote": other})
    assert m.parallel_reading({**scope, "source_quote": "Red、Green、Blue 分别为 12、5.7、9 mm。"})
    assert not m.mentions("A-3", "A-31")
    assert m.mentions("A-3", "A‑3")


def readings():
    row = "| Red† | (3 ± 0.1) × 10−3 |"
    chunk = chunk_record("| Sample | Voltage (V) |\n" + row, table_id="tab1",
                         caption="Readings at 20 °C. Values at 25 °C in parentheses.",
                         table_alignment_status="aligned", footnotes=["† indoor reading."])
    first = {"source_quote": row, "entity_name": "Red†", "entity_type": "material",
             "provenance": [{"row_index": 1, "column_index": 2}],
             "entity": {"canonical_key": "a", "title": "Red"},
             "metrics": [{"metric": "Voltage", "value": 3, "unit": "×10−3 V"}],
             "measurement": {"raw_value": "3", "error": "0.1"}, "conditions": "20 °C"}
    second = {**first, "metrics": [{"metric": "Voltage", "value": 0.003, "unit": "V"}],
              "measurement": {"raw_value": "0.003", "error": "0.0001"}}
    choices = [{"key": "a", "title": "Red", "id": "alternative", "claim": {"scope": x}} for x in (first, second)]
    return choices, chunk, {"a": {"page_type": "material", "title": "Red"}}


def test_equivalent_scales_require_same_uncertainty_owner_and_cell():
    options, chunk, pages = readings()
    assert reader.equivalent_choice(options, chunk, pages) == "current"
    for change in ({"conditions": "25 °C"}, {"measurement": {"raw_value": "0.003", "error": "0.1"}},
                   {"entity_name": "Blue"}, {"provenance": [{"row_index": 2, "column_index": 2}]}):
        other = deepcopy(options)
        other[1]["claim"]["scope"].update(change)
        assert not reader.equivalent_choice(other, chunk, pages)
    assert not reader.equivalent_choice(options, chunk, {**pages, "b": pages["a"]})
    for other in ("not 20 °C", "20 °C; without a cover", "below 20 °C", "≤ 20 °C", "低于 20 °C"):
        trial = deepcopy(options)
        trial[1]["claim"]["scope"]["conditions"] = other
        assert not reader.equivalent_choice(trial, chunk, pages)
    options[0]["key"] = "pending"
    assert not reader.equivalent_choice(options, chunk, pages)
    options[0]["claim"]["scope"]["attribution_pending"] = True
    assert reader.equivalent_choice(options, chunk, pages) == "alternative"
    options[1]["claim"]["scope"]["attribution_pending"] = True
    assert not reader.equivalent_choice(options, chunk, pages)


@pytest.mark.parametrize("same", [True, False])
def test_overlapping_chunks_do_not_duplicate_an_unchanged_passage(store, same):
    import hashlib

    quote = "The archive contains an annotated map of the island."
    path = store.workdir / "archive.pdf"
    path.write_bytes(b"%PDF-1.5\n% fixture\n%%EOF")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    def transform(rec, i):
        meta = {**rec.metadata, "asset_sha256": {str(path): digest}}
        if "paper_chunk" in meta:
            meta["paper_chunk"]["source_offsets"] = [{"page": 2, "unit_id": "u1" if same else f"u{i}",
                                                        "start_char": 0, "end_char": len(quote)}]
        return replace(rec, source_path=str(path), metadata=meta)

    draft = passage(store, (quote, quote), (quote, quote), transform=transform)
    done = asyncio.run(run(store, draft))
    assert done["status"] == "completed", done
    result = done["result"]
    assert (result["published"], result["held"], result.get("already_present", 0)) == (2-int(same), 0, int(same))
    if same:
        held = store.get_proposal(result["remaining_proposal_id"])
        assert len(held["disposition"]["accepted"]) == 1


def test_stale_link_downgrades_support_even_when_fact_is_unchanged(store):
    quote = "The archive contains five maps."
    p = passage(store, (quote, quote))
    assert asyncio.run(run(store, p))["result"]["published"] == 1
    original = store.claim_evidence("p-0")["claim"]
    assert original["evidence_state"] == "complete"
    assert original["source_anchors"] == [{"page": 2, "precision": "page"}]
    assert sources.recheck(original, {}, {})
    EvidenceStore.upsert(chunk_record("New edition. " + quote, chunk="p-0"), workdir=str(store.workdir))
    current = store.claim_evidence("p-0")
    assert current["claim"]["effective_support_status"] == "stale"
    assert current["claim"]["evidence_state"] == "changed"
    assert "wiki_excerpt" not in current["evidence"][0]


def test_sync_only_takes_primary_chunks_of_staged_facts(store):
    from types import SimpleNamespace

    calls = []

    def ensure(doc, *, fact_ids, chunk_ids):
        calls.append((doc, fact_ids, chunk_ids))
        return {"fact_evidence_ids": {k: "fact:" + k for k in fact_ids},
                "chunk_evidence_ids": {k: "paper:" + k for k in chunk_ids}}

    compiler = wiki.PaperWikiCompiler(wiki_store=store, library_store=SimpleNamespace(
        ensure_evidence_for_references=ensure))
    claims = [{"scope": {"source_fact_id": name, "anchor_ids": ["hit", "ignored"]}}
              for name in ("one", "two")]
    compiler._ensure_operation_evidence(doc_id="d", operations=[{"page": {"claims": claims}}],
                                        anchors={"hit": "deep", "ignored": "unrelated"})
    assert calls == [("d", ["one", "two"], ["deep"])]
    assert all(c["evidence_ids"] == ["fact:" + c["scope"]["source_fact_id"]] for c in claims)


def test_exact_page_span_preserves_original_image_indices(monkeypatch):
    from tcode_agent.evidence import presentation

    images = [{"index": n, "name": f"page_{n}.png", "kind": "page"} for n in range(4, 9)]
    images += [{"index": 9, "name": "page_6_fig_2.png", "kind": "figure"}]
    monkeypatch.setattr(presentation, "evidence_image_manifest", lambda _: images)
    anchor = {"page": 5, "page_span": [5, 6], "precision": "span"}
    for precision, ids in (("span", [5, 6, 9]), ("page", [5])):
        item = presentation.present_evidence_record({"wiki_anchor": {**anchor, "precision": precision}})
        assert [i["index"] for i in item["images"]] == ids


def test_automatic_inflection_and_assignment_require_unique_canonical_title(store, monkeypatch):
    quote = "The widths of Red, Green and Blue were 12, 5.7 and 9 mm respectively."
    source = chunk_record(quote)
    EvidenceStore.add(source, workdir=str(store.workdir))
    store.save_entity_type("material", "材料", actor="owner")
    store.review_entity_type("material", "approved", actor="owner", expected_status="pending")
    store.save_entity_extraction("material", {
        "enabled": True, "description": "独立样品", "standalone": True, "fields": [],
    }, actor="owner")
    for title in ("Red", "Green", "Blue"):
        store.save_page({"title": title, "canonical_key": "material:" + title, "page_type": "material",
                         "source_doc_ids": ["d"]}, actor="owner")
    scope = {
        "source_doc_id": "d", "source_chunk_id": "notes", "schema": m.SCHEMA, "source_quote": quote,
        "measurement": {"raw_value": "5.7", "id": "m01", "entity": "Green"},
        "entity_name": "Green", "entity_type": "provisional", "attribution_pending": True,
        "entity": {"title": "Green", "canonical_key": ""}, "conditions": "",
        "metrics": [{"metric": "width", "value": 5.7, "unit": "mm"}],
    }
    scope["verification_issue"] = m.verify(scope, source.metadata["paper_chunk"], {"quote_match": True})
    assert scope["verification_issue"]
    claim = {"claim_id": "sample-width", "statement": "Green width = 5.7 mm", "scope": scope,
             "origin": "configured_entity_extraction", "support_status": "partially_supported",
             "evidence_ids": [source.evidence_id],
             "evidence_links": [{"evidence_id": source.evidence_id, "relation": "context_only"}]}
    p = store.stage_proposal(
        operations=[{"type": "upsert_page", "page": {"page_type": "paper", "title": "Sizes",
                     "canonical_key": "paper:d", "source_doc_ids": ["d"], "claims": [claim]}}],
        created_by="owner", trigger_doc_ids=["d"], trigger_kind="paper_ingest")
    judge = review.judge
    voted = []

    async def answer(store, batch, *, attribution=False):
        if attribution:
            index = next(o["index"] for o in batch["choices"] if o["title"] == "Green")
            return {"index": index, "reason": "Ordered list", "corrections": []}
        voted.extend(batch)
        return await judge(store, batch)

    monkeypatch.setattr(review, "judge", answer)
    job = asyncio.run(run(store, p))
    assert job["status"] == "completed" and job["result"]["published"] == 1, job.get("result")
    assert len(voted) == 1 and voted[0]["scope"]["metrics"][0]["metric"] == "widths"
    saved = store.claim_evidence("sample-width")["claim"]["scope"]
    assert saved["entity"]["canonical_key"] == "material:Green" and saved["entity_type"] == "material"
    assert not saved["attribution_pending"] and not saved.get("verification_issue")
    assert saved["reviewed_edit"] and saved["measurement"]["raw_value"] == "5.7"


def test_main_and_parenthetical_reads_are_not_interchangeable():
    source_review = importlib.import_module(wiki.__name__ + ".source_review")
    row = "| Green | 12 (15) |"
    record = chunk_record("| Sample | Width (mm) |\n" + row, table_id="tab",
                          caption="Main values at 20 °C. Values in parentheses at 25 °C.",
                          table_alignment_status="aligned")
    chunk = record.metadata["paper_chunk"]

    def reading(n, temp):
        scope = {"source_doc_id": "d", "source_chunk_id": "notes", "source_quote": row,
                 "entity_name": "Green", "conditions": f"{temp} °C",
                 "measurement": {"raw_value": str(n)},
                 "metrics": [{"value": n, "metric": "Width", "unit": "mm"}]}
        anchor = provenance.locate_chunk(scope, chunk)
        assert not m.verify(scope, chunk, anchor)
        scope["provenance"] = [anchor]
        return {"statement": str(n), "claim_id": f"n-{n}", "scope": scope}

    first, second = reading(12, 20), reading(15, 25)
    index = source_review._Index()
    index.add("green", first)
    assert not index.match("green", second, singular=True)
    assert index.match("green", {**first, "claim_id": "other"}, singular=True)
    scope = first["scope"]
    scope["verification_issue"] = "check"
    rr = importlib.import_module(wiki.__name__ + ".reconciliation")
    with pytest.raises(wiki.WikiValidationError, match="另一项读数"):
        rr.review.check_correction(scope, rr.editable(second["scope"]), record, automatic=True)
