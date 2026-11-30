"""Seed synthetic source pages in a NEW topic-wiki-e2e-* desktop workspace only."""
import sys
from pathlib import Path

from tcode_agent.evidence.store import EvidenceStore, build_evidence_record
from tcode_agent.research import ResearchTopicStore
from tcode_agent.server.paper_wiki_loader import paper_wiki_module


def seed(root):
    root = root.resolve(strict=True)
    if not root.name.startswith("topic-wiki-e2e-") or root.parents[2].name != "workdirs":
        raise ValueError("Expected a newly created desktop E2E workspace")
    lib = root / ".tcode/plugins/paper_research_workflow/library"
    store = paper_wiki_module().PaperWikiStore(library_root=lib, workdir=str(root))
    if store.stats()["page_count"]:
        raise ValueError("Refusing to modify existing Wiki pages")
    owner = dict(tenant_id=root.parent.parent.name,user_id=root.parent.name,
                 workspace_id=root.name,workdir=str(root))
    other,_ = ResearchTopicStore.ensure_project(title="历史课题：展馆照明", **owner)
    ResearchTopicStore.set_project_status(other.research_id, status="archived", **owner)
    project,_ = ResearchTopicStore.ensure_project(title="展馆客流观察：时段与计数口径", **owner)
    for n,(title,excerpt) in enumerate([
        ("清晨观察","工作日早场，在东门逐人计数，首小时入馆 42 人；未记录停留时间。"),
        ("周末观察","周末午场，在所有入口逐人计数，首小时入馆 96 人；未记录停留时间。"),
        ("展厅问卷","仅访问已入馆者，记录满意度；没有记录访客人数、停留时长或观察时段。"),
    ],1):
        doc=f"museum-{n}"
        path=root / f"{doc}.txt"
        with path.open("x",encoding="utf-8") as f:
            f.write(f"{title}（模拟文献）\n{excerpt}\n")
        record=build_evidence_record(content=excerpt,kind="paper_observation",title=title,
            source_type="paper",source_id=doc,source_path=str(path),locator="第 2 行",
            citations=[{"doc_id":doc}],artifact_refs={"doc_id":doc},workdir=str(root),defer_embedding=True)
        EvidenceStore.add(record,workdir=str(root))
        store.save_page({"page_type":"paper","title":title,"canonical_key":"paper:"+doc,
            "status":"canonical","source_doc_ids":[doc],"evidence_ids":[record.evidence_id],
            "claims":[{"statement":excerpt,"evidence_ids":[record.evidence_id]}]},actor="fixture",origin="compiler")
    return project.research_id


if __name__ == "__main__":
    print(seed(Path(sys.argv[1])))
