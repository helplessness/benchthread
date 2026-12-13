"""Temporary material-science example for extraction, HTTP and Electron tests."""
import asyncio
import importlib
from types import SimpleNamespace
from unittest.mock import patch

from tcode_agent.evidence.store import EvidenceStore, build_evidence_record
from tcode_agent.server.paper_wiki_loader import paper_wiki_module

DOC = "fixture-materials"
TABLE = ("| 对象 | 温度 | 电导率 (S/m) |\n"
         "| 样品 A | 300 K | 12 |\n"
         "| 样品 A | 350 K | 12 |\n"
         "| 样品 B | 300 K | 12 |\n"
         "| 样品 C | 310 K | 18 |\n"
         "| 样品 D | 300 K | 15 |")
CHUNK = {"kind": "table_chunk", "chunk_id": "material-table-1", "table_id": "table-1",
         "page": 2, "table_alignment_status": "aligned", "text": TABLE}


def seed_materials(store):
    module = paper_wiki_module()
    extraction = importlib.import_module(module.__name__ + ".entity_extraction")
    store.save_entity_type("material", "材料", actor="fixture")
    store.review_entity_type("material", "approved", actor="fixture", expected_status="pending")
    store.save_entity_extraction("material", {
        "enabled": True, "description": "提取文中各样品", "standalone": True, "fields": [],
    }, actor="fixture")
    for title, doc in [("薄膜样品", DOC), ("样品 A", "other-paper")]:
        store.save_page({"title": title, "canonical_key": "material:" + doc, "page_type": "material",
                         "source_doc_ids": [doc], "summary": "已有资料，保留这段文字。"}, actor="fixture")
    eid = "ev-materials"
    EvidenceStore.add(build_evidence_record(
        evidence_id=eid, content=TABLE, source_id=DOC, kind="paper_chunk", source_type="paper",
        title="薄膜电导率的温度依赖", metadata={"paper_doc_id": DOC, "paper_chunk": CHUNK},
        defer_embedding=True), workdir=str(store.workdir))
    library = SimpleNamespace(
        get_record=lambda *a, **kw: {"l2_chunks": [CHUNK], "metadata": {
            "title": "薄膜电导率的温度依赖", "table_count": 1,
        }},
        ensure_evidence_for_references=lambda *a, **kw: {"chunk_evidence_ids": {CHUNK["chunk_id"]: eid}},
    )

    async def entities(*args, **kwargs):
        return [{"type_id": "material", "name": "样品 D", "statement": "样品 D 列于表中。",
                 "source": "S1", "quote": TABLE.splitlines()[-1]}]

    async def measured(*args, **kwargs):
        rows = []
        for line in TABLE.splitlines()[1:]:
            label, condition, value = (v.strip() for v in line.strip("|").split("|"))
            rows.append({"type_id": "sample", "suggested_type": "材料", "entity": label,
                         "source": "S1", "metric": "电导率", "value": "99" if value == "18" else value,
                         "condition": condition, "unit": "S/m", "quote": line})
        return rows + [rows[0]]

    with patch.object(extraction, "_extract", entities), patch.object(extraction, "_extract_measurements", measured):
        compiler = module.PaperWikiCompiler(wiki_store=store, library_store=library)
        return asyncio.run(compiler.compile_ingested_document(DOC, created_by="fixture"))
