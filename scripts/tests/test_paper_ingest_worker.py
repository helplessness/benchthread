import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from plugins.paper_research_workflow import plugin as papers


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
    stream.set_data(b"BT /F1 12 Tf 20 100 Td (Local document fixture) Tj ET")
    page[NameObject("/Contents")] = stream
    writer.write(source)

    async def ingest():
        context = papers.ToolContext("fixture-chat", "fixture-message", "paper_library_manager", None,
                                     extra={"workdir": str(tmp_path)})
        context.messages = [SimpleNamespace(role="user", content="请将这份 PDF 入库。")]
        arguments = {
            "pdf_path": source.name,
            "confirmed_by_user": True,
            "table_payload": '{"schema_version": 2, "tables": []}',
        }
        return await paper_tool.execute(arguments, context), await paper_tool.execute(arguments, context)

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
