import asyncio
import json
from pathlib import Path
import shutil
import subprocess
import sys

from aiohttp import web
from pypdf import PdfWriter

from plugins.paper_research_workflow import plugin as papers
from tcode_agent.runtime.pdf_validation import PDF_VALIDATOR_RESOURCE


def test_copied_pdf_is_validated_before_replacing_an_existing_file(tmp_path):
    source = tmp_path / "browser-download.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.write(source)
    original = source.read_bytes()
    current_dir = tmp_path / "results"
    workflow = papers.PaperResearchWorkflowPlugin()
    candidate = {"title": "Local fixture"}

    output, error, validation = workflow._apply_pdf_download_validation(
        candidate, str(source), current_dir=current_dir,
    )
    assert not error and validation["ok"] and candidate["pdf_copied_to_current_dir"]
    destination = Path(output)
    assert destination.read_bytes() == original

    source.write_text("<html><body>Access denied</body></html>")
    output, error, validation = workflow._apply_pdf_download_validation(
        candidate, str(source), current_dir=current_dir,
    )
    assert not output and error and "html_markers_detected" in validation["errors"]
    assert candidate["pdf_invalid_download_path"] == str(source)
    assert destination.read_bytes() == original
    assert list(current_dir.iterdir()) == [destination]


def test_direct_download_and_detached_skill_share_pdf_validation(tmp_path):
    pdf = tmp_path / "sample.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.write(pdf)
    valid = pdf.read_bytes()
    invalid = b"<!DOCTYPE html><html>Sign in required</html>"
    output_dir = tmp_path / "downloads"
    workflow = papers.PaperResearchWorkflowPlugin()

    async def download():
        async def payload(request):
            return web.Response(body=valid if request.path == "/pdf" else invalid)

        app = web.Application()
        app.router.add_get("/{content}", payload)
        runner = web.AppRunner(app)
        await runner.setup()
        try:
            site = web.TCPSite(runner, host="127.0.0.1", port=0)
            await site.start()
            url = f"http://127.0.0.1:{runner.addresses[0][1]}"
            results = []
            for route in ("/pdf", "/html", "/pdf"):
                results.append(await workflow._download_resolved_pdf_locally(
                    {"title": "Fixture"}, pdf_url=url + route, task_dir=output_dir,
                ))
            return results
        finally:
            await runner.cleanup()

    first, malformed, second = asyncio.run(download())
    assert first["ok"] and second["ok"]
    assert first["filename"] != second["filename"]
    assert first["file_size"] == len(valid)
    assert not malformed["ok"] and malformed["output_path"] == ""
    assert len(list(output_dir.iterdir())) == 2
    assert all(path.read_bytes() == valid for path in output_dir.iterdir())

    bad_pdf = tmp_path / "blocked.pdf"
    bad_pdf.write_bytes(invalid)
    script = tmp_path / "validate_downloaded_pdf.py"
    shutil.copy2(Path(__file__).resolve().parents[2] / PDF_VALIDATOR_RESOURCE, script)
    for document, expected_code in ((pdf, 0), (bad_pdf, 1)):
        response = subprocess.run(
            [sys.executable, "-I", "-S", str(script), str(document)],
            capture_output=True, text=True, timeout=10,
        )
        assert response.returncode == expected_code, response.stderr
        assert json.loads(response.stdout) == papers._validate_downloaded_pdf_path(document)
