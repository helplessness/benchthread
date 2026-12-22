"""Offline Desktop acceptance sample. Refuse to touch a normal user profile."""
import json
import sys
from pathlib import Path

from plugins.paper_research_workflow.library import PaperLibraryStore
from plugins.paper_research_workflow.wiki import PaperWikiStore
from tcode_agent.evidence import EvidenceStore, build_evidence_record
from .wiki_reader_sources import ROW, source_pdf


def seed(directory: Path):
    folder = directory / ".tcode/plugins/paper_research_workflow/library"
    if (folder / "registry.json").exists():
        raise ValueError("Need an empty fixture")
    library = PaperLibraryStore(library_root=folder, workdir=str(directory))
    wiki = PaperWikiStore(library_root=folder, workdir=str(directory), vector_search_enabled=False)
    sample = directory / "sample.pdf"
    source_pdf(sample)
    table = {"table_id": "table_1_page_2", "page": 2, "header": ["Name", "Before", "After"],
             "rows": [["Alpha", "24", "36"], ["Beta", "48", "16"]], "column_alignment": {"status": "aligned"},
             "page_height": 690, "page_width": 520, "bbox": [44, 110, 280, 184],
             "markdown": "| Name | Before | After |\n| --- | --- | --- |\n" + ROW + "\n| Beta | 48 | 16 |"}
    result = library.ingest_pdf(str(sample), title="Reading notes",
                                table_payload_override={"schema_version": 4, "tables": [table], "table_count": 1})
    doc = result["doc_id"]
    library.rebuild_evidence(doc)
    library.update_post_commit_stage(doc, "evidence_brain", "completed")
    key = f"{doc}:table:table_1_page_2"
    eid = "paper:" + key
    assert EvidenceStore.get(eid, workdir=str(directory))
    wiki.save_page({"title": "阅读记录", "page_type": "reading", "source_doc_ids": [doc],
        "claims": [{"statement": "Alpha 的初始读数为 24。", "claim_id": "reading-alpha",
            "support_status": "supported", "origin": "paper_library", "evidence_ids": [eid],
            "scope": {"source_chunk_id": key, "source_doc_id": doc, "source_quote": ROW,
                      "metrics": [{"metric": "Before", "value": 24, "unit": ""}]}},
        ]}, actor="fixture", origin="compiler")
    texts = ["抽样记录：第 " + str(i) + " 组的档案已归类。" for i in range(1, 7)]
    texts[0] += "\n" + "样本记录完整，归档编号已复核。\n"*40 + "归档末记。"
    EvidenceStore.upsert_many([
        build_evidence_record(evidence_id=f"note:{i}", title="示例资料 " + str(i),
                              content=content, defer_embedding=True)
        for i, content in enumerate(texts, 1)
    ], workdir=str(directory), embed=False)
    return wiki, library, doc, eid


def verification_fixture(wiki, doc, eid):
    """Legacy readings for Desktop tests, same evidence, different subjects."""
    wiki.save_entity_type("material", "材料", actor="fixture")
    wiki.review_entity_type("material", "approved", actor="fixture", expected_status="pending")
    wiki.save_entity_extraction("material", {"enabled": True, "description": "收集材料资料",
                                            "standalone": True, "fields": []}, actor="fixture")
    wiki.save_page({"title":"Alpha","page_type":"material","canonical_key":"material:alpha",
                    "summary":"原有笔记不参与 Agent 核对。","source_doc_ids":[doc]}, actor="fixture",origin="compiler")
    def reading(n, field, number):
        return {"statement":"Alpha " + field + " = " + str(number), "claim_id":f"sample-{n}",
                "origin":"configured_entity_extraction", "evidence_ids":[eid],
                "evidence_links":[{"evidence_id":eid,"relation":"context_only"}],"support_status":"partially_supported",
                "scope":{"source_chunk_id":eid.removeprefix("paper:"), "source_doc_id":doc, "source_quote":ROW,
                         "schema":"tcode.measurement/v1", "entity_name":"Alpha", "entity_type":"material",
                         "entity":{"title":"Alpha","canonical_key":""}, "attribution_pending":True,
                         "metrics":[{"metric":field,"value":number,"unit":""}], "measurement":{}}}
    wiki.save_page({"title":"对照读数","page_type":"paper","source_doc_ids":[doc],
                    "claims":[reading(1,"Before",24),reading(2,"After",36)]},actor="fixture",origin="compiler")


def ambiguous_reading(wiki):
    """A separate, indirect label: the cited row still names the material."""
    page = wiki.get_page(wiki.list_pages(page_type="paper")["pages"][0]["page_id"])
    item = page["claims"][0]
    item["scope"].update(entity_name="样品组", entity={"title":"样品组","canonical_key":""})
    wiki.save_page(page, expected_revision=page["revision"], actor="fixture", origin="compiler")


def pending_on_second_page(wiki):
    """An existing article has one change, past the first 15 suggestions."""
    hit = next(p for p in wiki.list_pages(page_type="reading")["pages"] if p["title"] == "阅读记录")
    page = wiki.get_page(hit["page_id"])
    ops = [{"type": "upsert_page", "page": {"page_type": "reading", "title": f"阅读材料 {n}",
            "claims": [{"statement": f"档案 {n} 有一条新记录。"}]}} for n in range(1, 17)]
    ops.append({"type": "upsert_page", "page": {
        "page_id": page["page_id"], "page_type": page["page_type"], "title": page["title"],
        "claims": [*page["claims"], {"statement": "单独定位的变更。" + "核对同一条档案中的来源和记录。"*28,
                                     "claim_id": "e2e-deep-link"}],
    }})
    wiki.stage_proposal(operations=ops, trigger_kind="manual", trigger_doc_ids=[], created_by="fixture",
                        require_evidence=False)
    doc = page["source_doc_ids"][0]
    wiki.stage_proposal(
        operations=[{"type": "upsert_page", "page": {
            "page_type": "paper", "title": "仅书目信息示例", "source_doc_ids": [doc], "claims": [],
        }}], trigger_kind="paper_ingest", trigger_doc_ids=[doc], created_by="fixture", require_evidence=False,
    )


def source_review_fixture(wiki):
    from copy import deepcopy
    from plugins.paper_research_workflow.wiki.background import attach_background

    owner = "fixture"
    page = wiki.save_page({"page_type": "method", "title": "目录索引", "summary": "正式内容保持不变",
                           "aliases": ["资料目录"]}, actor=owner)
    items = {"operations": [{"type": "upsert_page", "page": deepcopy(page)}]}
    attach_background(items, [{"key": page["canonical_key"], "entries": [
        {"statement": "索引可帮助读者定位目标条目。"}, {"statement": "索引可以按主题组织。"}]}])
    wiki.stage_proposal(**items, trigger_kind="entity_background", trigger_doc_ids=[], created_by=owner,
                        require_evidence=False)

    def op(title, key, text):
        eid = "review:" + key
        EvidenceStore.add(build_evidence_record(evidence_id=eid, content=title + "：" + text, defer_embedding=True),
                          workdir=str(wiki.workdir))
        return {"type": "upsert_page", "page": {
            "page_type": "method", "title": title, "canonical_key": "method:" + key,
            "claims": [{"statement": text, "claim_id": "ref-" + key, "origin": "paper_library",
                        "scope": {"entity_type": "method"}, "evidence_ids": [eid],
                        "evidence_links": [{"relation": "supports", "evidence_id": eid}]}]}}

    batches = [op("资料目录", "catalog", "资料目录可用于检索条目。"), op("索引检索", "lookup", "按首字母检索已有条目。")]
    appendix = op("档案附录", "appendix-1", "资料第 1 份已编入索引。")
    for volume in range(2, 13):
        entry = op("档案附录", "appendix-" + str(volume), f"资料第 {volume} 份已编入索引。")
        appendix["page"]["claims"].extend(entry["page"]["claims"])
    wiki.stage_proposal(operations=[appendix], trigger_kind="paper_ingest", trigger_doc_ids=["appendix"],
                        created_by=owner)
    checklist = op("馆藏清单", "entry-1", "馆藏第 1 卷使用纸本目录。")
    for volume in range(2, 14):
        extra = op("馆藏清单", "entry-" + str(volume), f"馆藏第 {volume} 卷使用纸本目录。")
        checklist["page"]["claims"].extend(extra["page"]["claims"])
    wiki.stage_proposal(operations=[checklist], trigger_kind="paper_ingest", trigger_doc_ids=["inventory"],
                        created_by=owner)
    for i, entry in enumerate(batches):
        wiki.stage_proposal(operations=[entry], trigger_kind="paper_ingest", trigger_doc_ids=["review-example"],
                            source_mode="entity" if i else "full", created_by=owner)
    a = op("版本对比", "choice", "初次登记为手写档案。")
    b = deepcopy(a)
    b["page"]["claims"][0]["statement"] = "补充登记为手写档案。"
    for row in (a, b):
        wiki.stage_proposal(operations=[row], trigger_kind="paper_ingest", trigger_doc_ids=["review-change"],
                            created_by=owner)


if __name__ == "__main__":
    root = Path(sys.argv[1]).resolve()
    marker = root / "test-instance.json"
    dest = Path(sys.argv[2]).resolve()
    if not (root.name.startswith("tcode-isolated-") and marker.is_file()
            and json.loads(marker.read_text())["isolated"] is True
            and dest.is_relative_to(root / "runtime/workdirs") and dest.is_dir()):
        raise ValueError("Only isolated Desktop workspaces are accepted")
    from .desktop_evidence_fixture import synthetic_evidence
    with synthetic_evidence(dest):
        if sys.argv[3:] in (["--running"], ["--failed"]):
            wiki = PaperWikiStore(library_root=dest / ".tcode/plugins/paper_research_workflow/library",
                                  workdir=str(dest), vector_search_enabled=False)
            job_id = "wiki-job-e2e"
            failed = sys.argv[3] == "--failed"
            if not failed:
                wiki.create_job(job_id=job_id, job_type="compile_document", payload={"doc_id": "e2e-document"})
            wiki.update_job(job_id, status="failed" if failed else "running", progress=.42,
                            message="任务中断" if failed else "校对资料中")
        elif sys.argv[3:] == ["--source-review"]:
            source_review_fixture(PaperWikiStore(library_root=dest / ".tcode/plugins/paper_research_workflow/library",
                                                workdir=str(dest), vector_search_enabled=False))
        elif sys.argv[3:] == ["--pending"]:
            pending_on_second_page(PaperWikiStore(
                library_root=dest / ".tcode/plugins/paper_research_workflow/library",
                workdir=str(dest), vector_search_enabled=False,
            ))
        elif sys.argv[3:] == ["--later-proposals"]:
            wiki = PaperWikiStore(library_root=dest / ".tcode/plugins/paper_research_workflow/library",
                                  workdir=str(dest), vector_search_enabled=False)
            for n in range(101):
                wiki.stage_proposal(operations=[{"type": "upsert_page", "page": {
                    "page_type": "reading", "title": f"后续提案 {n}", "claims": [{"statement": f"记录 {n}。"}],
                }}], trigger_kind="manual", trigger_doc_ids=[], created_by="fixture", require_evidence=False)
        elif sys.argv[3:] == ["--indirect"]:
            wiki = PaperWikiStore(library_root=dest / ".tcode/plugins/paper_research_workflow/library",
                                  workdir=str(dest), vector_search_enabled=False)
            ambiguous_reading(wiki)
        elif sys.argv[3:] == ["--missing"]:
            wiki = PaperWikiStore(library_root=dest / ".tcode/plugins/paper_research_workflow/library",
                                  workdir=str(dest), vector_search_enabled=False)
            cid, = wiki.claim_evidence("reading-alpha")["requested_evidence_ids"]
            if not cid.endswith(":table:table_1_page_2"):
                raise ValueError("Not a test citation")
            EvidenceStore.delete_many([cid], workdir=str(dest))
        else:
            wiki, _, doc, eid = seed(dest)
            verification_fixture(wiki, doc, eid)
