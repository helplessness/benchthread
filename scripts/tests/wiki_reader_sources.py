"""Small, offline document for exercising the source drawer and PDF viewer."""

import json
import hashlib
from pathlib import Path

from tcode_agent.evidence.store import EvidenceStore, build_evidence_record

ROW = "| Alpha | 24 | 36 |"
QUOTE = "This is a unique example from the second page."
REPEATED = "This exact sentence occurs twice."


def source_pdf(path: Path):
    from reportlab.pdfgen.canvas import Canvas

    doc = Canvas(str(path), pagesize=(520, 690))
    doc.drawString(48, 600, "The reference is on page two.")
    doc.showPage()
    doc.setFont("Helvetica-Bold", 20)
    doc.drawString(48, 636, "Reading notes")
    doc.setFont("Helvetica", 12)
    doc.drawString(48, 596, QUOTE)
    for i, line in enumerate(["Name     Before     After", "Alpha       24          36", "Beta         48          16"]):
        doc.drawString(48, 562 - i * 22, line)
    doc.drawString(48, 438, REPEATED)
    doc.drawString(48, 416, REPEATED)
    doc.save()


def extraction_example(directory: Path):
    """Create a matched pair in a fresh directory, independent of any user paper."""
    directory.mkdir(parents=True, exist_ok=False)
    pdf = directory / "reading.pdf"
    source_pdf(pdf)
    template = Path(__file__).resolve().parents[2] / "docs/wiki/examples/reading-extraction.json"
    payload = json.loads(template.read_text(encoding="utf-8"))
    payload["source"]["sha256"] = hashlib.sha256(pdf.read_bytes()).hexdigest()
    result = directory / "reading.json"
    result.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return pdf, result


def seed_sources(store):
    root = store.library_root
    folder = root / "docs" / "paper-example"
    folder.mkdir(parents=True, exist_ok=True)
    pdf = folder / "sample.pdf"
    source_pdf(pdf)
    (root / "registry.json").write_text(json.dumps({"documents": [{"doc_id": "paper-example"}]}))
    (folder / "record.json").write_text(json.dumps({
        "pdf_path": str(pdf), "doc_id": "paper-example", "metadata": {"title": "Reading notes"},
    }))
    evidence = build_evidence_record(
        evidence_id="test-table", kind="paper_chunk", source_type="paper", source_id="paper-example",
        title="Reading notes", workdir=str(store.workdir), defer_embedding=True,
        content="**表 1**　对照数据\n\n| 名称 | 前 | 后 |\n| --- | --- | --- |\n" + ROW +
                "\n| Beta | 48 | 16 |\n\n- 例子\n- 核对记录\n\n![blocked](https://example.invalid/blocked.png)"
                "\n\n<input onfocus=alert(1)>",
        citations=[{"doc_id": "paper-example", "chunk_id": "table-1", "page": 2, "table_id": "table_1_page_2"}],
    )
    EvidenceStore.upsert(evidence, workdir=str(store.workdir))
    store.save_page({
        "title": "预览示例", "page_type": "mutation", "source_doc_ids": ["paper-example"],
        "summary": "预览示例可以查看来源。", "canonical_key": "mutation:preview",
        "claims": [{
            "claim_id": "measurement-0123456789abcdef", "statement": "示例数据，见表 1。",
            "evidence_ids": [evidence.evidence_id], "scope": {
                "schema": "tcode.measurement/v1", "source_doc_id": "paper-example", "source_chunk_id": "table-1",
                "source_quote": ROW, "entity": {"title": "Alpha"}, "entity_section": "实验数据",
                "measurement": {"id": "0123456789ab", "notes": "示例条件"},
                "assay": {"id": "not-for-readers", "reaction": "示例条件", "method": "测试"},
                "metrics": [{"metric": "读数", "value": 24, "unit": "s"}],
                "provenance": [{"page": 2, "locator": "表格 table_1_page_2", "quote": ROW}],
            },
        }],
    }, actor="fixture")


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="生成离线 Wiki 导入示例")
    parser.add_argument("directory", type=Path, help="新目录，不覆盖已有文件")
    print(*extraction_example(parser.parse_args().directory), sep="\n")
