import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from pypdf import PdfWriter

from plugins.paper_research_workflow.plugin import _validate_downloaded_pdf_path
from tcode_agent.runtime.pdf_validation import PDF_VALIDATOR_RESOURCE, paper_pdf_validator


@pytest.mark.parametrize("kind", ["valid", "html", "truncated", "empty", "missing", "wrong_suffix"])
def test_packaged_validator_matches_detached_skill(tmp_path, kind):
    document = tmp_path / ("fixture.txt" if kind == "wrong_suffix" else "fixture.pdf")
    if kind in {"valid", "wrong_suffix"}:
        writer = PdfWriter()
        writer.add_blank_page(width=200, height=200)
        writer.write(document)
    elif kind == "html":
        document.write_bytes(b"<!doctype html><html>Access denied</html>")
    elif kind == "truncated":
        document.write_bytes(b"%PDF-1.7\n")
    elif kind == "empty":
        document.touch()

    script = tmp_path / "validate_downloaded_pdf.py"
    shutil.copy2(Path(__file__).resolve().parents[2] / PDF_VALIDATOR_RESOURCE, script)
    standalone = subprocess.run(
        [sys.executable, "-I", "-S", str(script), str(document)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=10,
    )
    expected = json.loads(standalone.stdout)
    assert standalone.returncode == (0 if kind == "valid" else 1), standalone.stderr
    assert paper_pdf_validator()(document.resolve()) == expected
    assert _validate_downloaded_pdf_path(document) == expected
