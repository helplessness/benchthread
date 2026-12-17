from io import BytesIO
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pypdf import PdfReader

from scripts.tests.wiki_reader_sources import QUOTE, REPEATED, ROW, source_pdf
from tcode_agent.server import paper_library_api as api
from tcode_agent.server.paper_pdf_preview import _regions, highlighted_pdf


def _line(text, y=100):
    return [{"text": char, "x0": i * 6, "x1": i * 6 + 6, "y0": y, "y1": y + 9, "upright": True}
            for i, char in enumerate(text)]


def test_pdf_matches_only_verbatim_text():
    assert _regions(_line("Test 1.5+−0.1"), "Test 1.5 ± 0.1")
    assert not _regions(_line("Test 1.5−0.1"), "Test 1.5 ± 0.1")
    assert not _regions(_line("Value 145.01"), "Value 145.0")
    assert not _regions(_line("Value 145.0") + _line("Value 145.0", 85), "Value 145.0")
    assert not _regions(_line("First line") + _line("Next line", 85), "| First line | Next line |")
    assert not _regions(_line("H2O"), "H2O")
    assert not _regions(_line("abc-defgh"), "abcdefgh")


def test_pdf_discretionary_hyphen_does_not_hide_ambiguity():
    chars = _line("This is the hyphen-") + _line("ated text.", 88)
    assert len(_regions(chars, "hyphenated text.")) == 2
    assert len(_regions(chars, "hyphen-ated text.")) == 2
    assert not _regions(chars + _line("hyphenated text.", 76), "hyphenated text.")


def test_pdf_table_preserves_cell_boundaries_and_decimal_values():
    assert _regions(_line("Example 12 3"), "| Example | 12 | 3 |")
    assert not _regions(_line("Example 12 3"), "| Example | 1 | 23 |")
    assert not _regions(_line("Example 12 3.5"), "| Example | 12 | 3 |")
    assert not _regions(_line("Example123"), "| Example | 12 | 3 |")
    # Some printed tables use column positioning instead of whitespace.
    assert _regions([c for c in _line("Example 12 3") if c["text"] != " "], "| Example | 12 | 3 |")


def test_cell_highlight_requires_matching_unique_whole_row_and_valid_column():
    row = _line("Alpha 24 36")
    assert _regions(row, ROW, 2) == [(36, 100, 48, 109)]
    assert _regions(row, ROW, 3) == [(54, 100, 66, 109)]
    assert _regions(row, "| Alpha | | 24 | 36 |", 3) == [(36, 100, 48, 109)]
    assert not _regions(row, "| Alpha | | 24 | 36 |", 2)
    assert not _regions(row, ROW, 4)
    assert not _regions(row, "Alpha 24 36", 2)
    assert not _regions(row, "| Alpha | 24 | 39 |", 2)
    assert not _regions(row + _line("Alpha 24 36", 89), ROW, 2)
    assert not _regions(_line("Alpha 24") + _line("36", 87), ROW, 2)


@pytest.fixture
def pdf(tmp_path):
    pytest.importorskip("reportlab")
    pytest.importorskip("pdfplumber")
    path = tmp_path / "sample.pdf"
    source_pdf(path)
    return path


@pytest.mark.parametrize("quote", [ROW, QUOTE])
def test_preview_preserves_original_and_does_not_highlight_other_pages(pdf, quote):
    original = pdf.read_bytes()
    result = highlighted_pdf(pdf, 2, quote)
    assert result and result.startswith(original) and pdf.read_bytes() == original
    reader = PdfReader(BytesIO(result))
    assert len(reader.pages) == 2 and not reader.pages[0].annotations
    annotation, = reader.pages[1].annotations
    assert annotation.get_object()["/Subtype"] == "/Highlight"
    assert PdfReader(pdf).pages[1].annotations is None
    assert not highlighted_pdf(pdf, 1, quote)
    assert not highlighted_pdf(pdf, 2, REPEATED)
    assert not highlighted_pdf(pdf, 3, quote)


def test_library_preview_reports_totals_not_overlapping_views_or_preview_limits(tmp_path, monkeypatch):
    record = {
        "metadata": {"doi": "10.1000/example", "pmid": "", "identifiers": {"doi": ""}},
        "l1_passage_summaries": [{"text": "passage"}] * 130,
        "l2_facts": [{"value": "fact"}] * 235,
    }
    store = SimpleNamespace(
        get_record=lambda *a, **k: record,
        _load_registry=lambda: {"documents": [{"doc_id": "paper-test",
            "fact_counts": {"total_facts": 235, "first_view": 12, "second_view": 24}}]},
    )
    monkeypatch.setattr(api, "_store_for_request", lambda *args: (store, tmp_path, True))
    app = FastAPI()
    app.include_router(api.router)
    client = TestClient(app)
    listing, = client.get("/api/paper-library", params={"q": "10.1000/example"}).json()["items"]
    detail = client.get("/api/paper-library/paper-test").json()["document"]
    assert listing["fact_count"] == detail["fact_count"] == 235
    assert listing["passage_count"] == detail["passage_count"] == 130
    assert len(detail["passages"]) == 100 and len(detail["facts"]) == 200
    assert listing["identifiers"] == detail["metadata"]["identifiers"] == {"doi": "10.1000/example"}


def test_preview_route_matches_original_access_and_guards_input(pdf, monkeypatch):
    root = pdf.parent
    store = SimpleNamespace(library_root=root, get_record=lambda *a, **k: {"pdf_path": str(pdf)})
    monkeypatch.setattr(api, "_store_for_request", lambda *args: (store, root, True))
    app = FastAPI()
    app.include_router(api.router)
    client = TestClient(app)
    url = "/api/paper-library/paper-test/pdf"
    endpoint = url + "/highlight"
    assert client.get(url).content == pdf.read_bytes()
    response = client.post(endpoint, json={"page": 2, "quote": ROW})
    assert response.status_code == 200 and response.headers["content-type"] == "application/pdf"
    assert "no-store" in response.headers["cache-control"]
    cell = client.post(endpoint, json={"page": 2, "quote": ROW, "column": 2})
    assert cell.status_code == 200
    annotation, = PdfReader(BytesIO(cell.content)).pages[1].annotations
    x0, _, x1, _ = annotation.get_object()["/Rect"]
    assert 10 < x1 - x0 < 18
    assert client.post(endpoint, json={"page": 2, "quote": ROW, "column": 0}).status_code == 422
    assert client.post(endpoint, json={"page": 2, "quote": REPEATED}).status_code == 204
    assert client.post(endpoint, json={"page": 0, "quote": QUOTE}).status_code == 422
    assert client.post(endpoint, json={"page": 1, "quote": "x" * 2001}).status_code == 422
    store.get_record = lambda *a, **k: {"pdf_path": str(root.parent / "elsewhere.pdf")}
    assert client.get(url).status_code == 403
    assert client.post(endpoint, json={"page": 2, "quote": QUOTE}).status_code == 403
