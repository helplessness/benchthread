import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from plugins.paper_research_workflow import plugin as papers
from plugins.paper_research_workflow.library import PaperLibraryStore
from plugins.paper_research_workflow.runtime.pdf.extract_pdf_tables import _cluster_horizontal_rule_regions
from tcode_agent.plugin_sdk import worker
from tcode_agent.plugins.contributions import SDKToolAdapter
from tcode_agent.plugins.isolation import IsolatedPluginWorker
from tcode_agent.tools.registry import ToolRegistry


def test_paper_catalogue_preserves_agent_scope_through_desktop_worker(tmp_path, monkeypatch):
    plugin = papers.PaperResearchWorkflowPlugin()
    root = Path(papers.__file__).parent
    manifest = json.loads((root / "plugin.json").read_text())
    monkeypatch.setattr(worker, "_load_entry", lambda *_: plugin)
    response = asyncio.run(worker._initialize(worker._WorkerState(bridge=None), {
        "plugin_root": str(root), "manifest": manifest, "workdir": str(tmp_path),
        "effective_trust": "trusted-worker", "granted_permissions": manifest["permissions"],
        "writable_root": str(tmp_path),
    }))
    remote = SimpleNamespace(_tools=response["tools"], _prompts=response["prompts"])
    tools = {
        d.name: SDKToolAdapter(d, source=manifest["name"], instance_id="test", plugin_version="0.1.0")
        for d in IsolatedPluginWorker.tool_definitions(remote)
    }
    ingest = tools["paper_library_ingest_pdf"]
    assert ingest.available_to_agent("paper_library_manager")
    assert ingest.available_to_agent("worker_paper_library_manager")
    assert not ingest.available_to_agent("manager")
    assert tools["paper_library_stats"].available_to_agent("manager")
    assert not any(tool.available_to_agent("build") for tool in tools.values())
    monkeypatch.setattr(ToolRegistry, "_custom_tools", tools)
    build = SimpleNamespace(name="build", permission={"*": "allow"})
    assert not ({t.id for t in ToolRegistry.all(build, discoverable=True)} & tools.keys())
    prompts = {p.name: p for p in IsolatedPluginWorker.prompt_contributions(remote)}
    hint = prompts["paper_library_handoff"]
    assert hint.agents == ["build"] and "paper_library_manager" in hint.text
    assert not hint.structured_output_safe and hint.renderer is None
    assert callable(prompts["paper_research_policy"].renderer)


@pytest.fixture
def paper_tool(monkeypatch):
    workflow = papers.PaperResearchWorkflowPlugin()
    workflow.library_config.render_page_images = False
    workflow.library_config.render_table_images = False
    workflow.library_config.render_figure_images = False
    tool = papers.PaperLibraryIngestPdfTool(workflow)
    monkeypatch.setattr(papers, "sandbox_enabled", lambda: False)
    monkeypatch.setattr(papers, "sandbox_session_enabled", lambda _: False)
    monkeypatch.setattr(tool, "_schedule_background_evidence_sync", lambda *_: None)
    monkeypatch.setattr(tool, "_schedule_background_wiki_compile", lambda *_: None)
    return tool


def test_pdf_metadata_title_wins_over_upload_filename(tmp_path):
    pdf = tmp_path / "upload.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.add_metadata({"/Title": "A controlled study of document layout"})
    writer.write(pdf)
    assert PaperLibraryStore._resolve_title(None, pdf, {}, pdf.name) == "A controlled study of document layout"


def test_front_matter_does_not_become_abstract_or_entities(tmp_path):
    from plugins.paper_research_workflow.library import _abstract_excerpt
    from plugins.paper_research_workflow.runtime.pdf.extract_pdf_tables import _table_caption
    title = "A sample paper on measurement"
    text = ("Science. J. (2023) 123-135\nA sample paper\non measurement\nJane DOE and Brian SMITH\n"
            "Department of Research, Example University\nThe ﬁrst results in our study were checked.\n"
            "Mean values were approx. 1.2 units.\nKey words: sample\nIntroduction\nContext")
    assert _abstract_excerpt(title, {"pages": [{"text": text}]}) == (
        "The first results in our study were checked. Mean values were approx. 1.2 units.")
    assert _abstract_excerpt(title, {"full_text": "刊名\n摘要：这是一段摘要。\n关键词：示例"}) == "这是一段摘要。"
    assert not _abstract_excerpt(title, {"full_text": "J. Science. 123-135"})
    assert _table_caption("Fig. 7 See Table 1\nTable 4 Measurements\nValues in seconds") == (
        "Table 4 Measurements Values in seconds")


def test_gene_fact_requires_a_supporting_mention_in_that_chunk(tmp_path):
    store = PaperLibraryStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    facts = store._extract_l2_facts(title="New study", text_payload={}, table_payload={}, text_chunks=[
        {"chunk_id": "a", "text": "PDF DNA BRCA1 K55A G1P WT99. The K55A gene expression."},
        {"chunk_id": "b", "text": "The BRCA1 gene and gene TP53. 另有EGFR基因。"},
    ], table_chunks=[], anchor_map={}, doc_id="example")
    genes = {f["value"]: f["anchor_ids"] for f in facts if f["fact_type"] == "gene_alias"}
    assert genes == {"BRCA1": ["b"], "TP53": ["b"], "EGFR": ["b"]}


def test_fact_excerpt_keeps_trigger_instead_of_unrelated_pdf_header(tmp_path):
    store = PaperLibraryStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    source = "Journal heading " * 30 + ". Sample records include the temperature. " + "Appendix " * 60 + "activity marker."
    facts = store._extract_l2_facts(title="Sample", text_payload={}, table_payload={},
        text_chunks=[{"chunk_id": "part-1", "text": source}], table_chunks=[], anchor_map={}, doc_id="example")
    by_label = {item["label"]: item for item in facts}
    assert by_label["Experimental condition"]["value"] == "Sample records include the temperature."
    assert "activity" in by_label["Kinetic context"]["value"]
    for item in (by_label["Experimental condition"], by_label["Kinetic context"]):
        assert item["anchor_ids"] == ["part-1"]
        assert item["value"] in source and len(item["value"]) <= 260


def test_layout_keeps_subscripts_and_repeated_error_pairs():
    from plugins.paper_research_workflow.runtime.pdf.extract_pdf_tables import _split_layout_header
    header, body, _ = _split_layout_header([
        ["", "V (m)", "V (m)"], ["", "1", "2"],
        ["Sample", "2 + 1 (5 + 2)", "3 + 1"], ["", "− −", "−"],
    ])
    assert header == ["", "V1 (m)", "V2 (m)"]
    assert body == [["Sample", "2 ± 1 (5 ± 2)", "3 ± 1"]]


def test_table_fallback_reads_rectangle_rules():
    page = SimpleNamespace(
        width=300, bbox=(0, 0, 300, 300), lines=[],
        horizontal_edges=[
            {"x0": 20, "x1": 260, "top": top, "bottom": top, "object_type": "rect_edge"}
            for top in (65, 155)
        ],
        crop=lambda _: SimpleNamespace(extract_text=lambda **_: "Table 1 Example"),
    )
    assert _cluster_horizontal_rule_regions(page) == [(19, 65, 261, 156)]


def test_source_ingest_entry_uses_the_worker_and_reuses_the_committed_record(tmp_path, monkeypatch, paper_tool):
    monkeypatch.setenv("TCODE_WORKDIR", str(tmp_path))
    source = tmp_path / "fixture.pdf"
    writer = PdfWriter()
    page = writer.add_blank_page(width=200, height=200)
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({
            NameObject("/F1"): DictionaryObject({
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }),
        }),
    })
    stream = DecodedStreamObject()
    stream.set_data(b"BT /F1 12 Tf 20 100 Td (Local document fixture DOI: 10.1000/example) Tj ET")
    page[NameObject("/Contents")] = stream
    writer.write(source)

    async def ingest():
        context = papers.ToolContext("fixture-chat", "fixture-message", "paper_library_manager", None,
                                     extra={"workdir": str(tmp_path)})
        context.messages = [SimpleNamespace(role="user", content="请将这份 PDF 入库。")]
        arguments = {
            "pdf_path": source.name,
            "confirmed_by_user": True,
            "table_payload": '{"schema_version": 4, "tables": []}',
        }
        lookup = papers.PaperLibraryLookupPdfTool(paper_tool.plugin)
        miss = await lookup.execute({"pdf_path": source.name}, context)
        assert not miss.error and "doi: NA" not in miss.output and "尚未解析" in miss.output
        first = await paper_tool.execute(arguments, context)
        hit = await lookup.execute({"pdf_path": source.name}, context)
        assert "- doi: 10.1000/example" in first.output and "- doi: 10.1000/example" in hit.output
        return first, await paper_tool.execute(arguments, context)

    first, reused = asyncio.run(ingest())
    assert not first.error, first.output
    assert not reused.error, reused.output
    assert first.metadata["worker"]["mode"] == "local_process"
    assert reused.metadata["reused"] is True
    assert first.metadata["doc_id"] == reused.metadata["doc_id"]
    root = paper_tool.plugin._workspace_root(str(tmp_path))
    assert not list((root / "library" / ".staging").glob("*"))
    assert not list((root / "paper_ingest_jobs").iterdir())


@pytest.mark.parametrize("matching_attempt", [False, True])
def test_worker_recovers_only_its_own_publication(tmp_path, monkeypatch, paper_tool, matching_attempt):
    store = paper_tool.plugin.library_store(str(tmp_path))
    attempt_id = ""

    class Child:
        returncode = None

        async def communicate(self):
            raise asyncio.TimeoutError

    async def start(command, **_):
        nonlocal attempt_id
        output = Path(command[-1])
        attempt_id = output.parent.name
        output.write_text('{"incomplete":')
        return Child()

    async def stop(child, **_):
        child.returncode = -15
        return True

    def record(*_, **__):
        return {"metadata": {"ingest_attempt_id": attempt_id if matching_attempt else "another-import"}}

    monkeypatch.setattr(papers, "start_local_process", start)
    monkeypatch.setattr(papers, "stop_local_process", stop)
    monkeypatch.setattr(paper_tool.plugin, "library_store", lambda _: store)
    monkeypatch.setattr(store, "lookup_pdf", lambda _: {"existing": True, "doc_id": "fixture"})
    monkeypatch.setattr(store, "get_record", record)
    source = tmp_path / "fixture.pdf"
    result = asyncio.run(paper_tool._execute_in_local_worker(
        papers.PaperLibraryIngestPdfParameters(pdf_path=str(source)),
        workdir=str(tmp_path), pdf_path=str(source), path_metadata={"workspace": str(tmp_path)},
        text_payload=None, table_payload=None,
    ))
    if matching_attempt:
        assert not result.error
        assert result.metadata["worker_timeout_recovered"] is True
    else:
        assert "timed out" in result.error
        assert result.metadata["ingest_transaction"]["published"] is False
    assert not list((paper_tool.plugin._workspace_root(str(tmp_path)) / "paper_ingest_jobs").iterdir())
