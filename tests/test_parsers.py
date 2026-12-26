from __future__ import annotations

import io
import shutil
import zipfile

import pytest
from docx import Document as Docx
from openpyxl import Workbook
from PIL import Image, ImageDraw, ImageFont
from pptx import Presentation
from pptx.util import Inches

from app.ingestion import parsers
from app.ingestion.chunker import chunk_sections
from app.ingestion.ocr import TesseractOcr
from app.ingestion.parsers import OcrUnavailable, Section, UnsupportedFileType, parse


def saved(obj) -> bytes:
    out = io.BytesIO()
    obj.save(out)
    return out.getvalue()


def scanned_pdf(*pages: str) -> bytes:
    """A PDF that contains only pictures of text, like a scanner makes."""
    images = []
    for text in pages:
        image = Image.new("RGB", (1240, 400), "white")
        ImageDraw.Draw(image).text((60, 120), text, fill="black", font=ImageFont.load_default(48))
        images.append(image)
    out = io.BytesIO()
    images[0].save(out, format="PDF", save_all=True, append_images=images[1:], resolution=150)
    return out.getvalue()


def test_word_keeps_order_headings_and_tables() -> None:
    doc = Docx()
    doc.add_paragraph("Before any heading.")
    doc.add_heading("Leave", 1)
    doc.add_paragraph("Staff get 24 days.")
    table = doc.add_table(rows=2, cols=2)
    cells = [c for r in table.rows for c in r.cells]
    for cell, text in zip(cells, ["Type", "Days", "Sick", "12"], strict=True):
        cell.text = text
    doc.add_paragraph("After the table.")
    first, leave = parse("a.docx", saved(doc)).sections
    assert first == Section("Before any heading.", "")
    assert leave.location == 'section "Leave"'
    assert leave.text.split("\n\n") == [
        "# Leave", "Staff get 24 days.", "Type | Days", "Type: Sick; Days: 12.", "After the table."
    ]


def test_excel_rows_repeat_their_column_names() -> None:
    book = Workbook()
    book.active.title = "Rates"
    for row in (["Grade", "Rate", "Note"], [None, None, None], ["A1", 40, None], ["B2", 55.5, "new"]):
        book.active.append(row)
    book.create_sheet("Empty")
    sections = parse("a.XLSX", saved(book)).sections
    assert sections[0].location == 'sheet "Rates"'
    assert "Grade: B2; Rate: 55.5; Note: new." in sections[0].text
    assert "Grade: A1; Rate: 40." in sections[0].text
    assert sections[1].text == ""


def test_powerpoint_slides_tables_and_notes() -> None:
    deck = Presentation()
    for text in ("Plan for May", "Budget"):
        slide = deck.slides.add_slide(deck.slide_layouts[6])
        slide.shapes.add_textbox(0, 0, Inches(3), Inches(1)).text_frame.text = text
    slide.notes_slide.notes_text_frame.text = "Ask finance first"
    sections = parse("a.pptx", saved(deck)).sections
    assert [s.location for s in sections] == ["slide 1", "slide 2"]
    assert sections[1].text == "Budget\n\nAsk finance first"


def test_csv_and_html() -> None:
    [table] = parse("a.csv", b"\xef\xbb\xbfName;City\nAna;Oslo\n").sections
    assert table.text == "Name | City\n\nName: Ana; City: Oslo."
    page = b"<h2>Rules</h2><script>bad()</script><p>Be <b>kind</b> &amp; clear.</p><style>x{}</style>"
    text = " ".join(parse("a.html", page).sections[0].text.split())
    assert text == "## Rules Be kind & clear."


def test_damaged_unknown_and_oversized_files(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("a.pdf", "a.docx", "a.xlsx", "a.pptx"):
        with pytest.raises(ValueError):
            parse(name, b"not really this type")
    with pytest.raises(UnsupportedFileType):
        parse("a.exe", b"MZ")
    bomb = io.BytesIO()
    with zipfile.ZipFile(bomb, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("word/document.xml", b"0" * 5_000_000)
    assert len(bomb.getvalue()) < 10_000
    monkeypatch.setattr(parsers, "MAX_UNZIPPED_BYTES", 1_000_000)
    with pytest.raises(ValueError, match="too large"):
        parse("a.docx", bomb.getvalue())


def test_chunks_say_which_pages_they_cover() -> None:
    pages = [Section(f"Page {i} text. " + "word " * 60, f"page {i}") for i in range(1, 6)]
    chunks = chunk_sections([*pages[:2], Section("  ", "page 9"), *pages[2:]], chunk_size=200, overlap=0)
    assert [c.location for c in chunks] == ["pages 1-2", "pages 3-4", "page 5"]
    mixed = chunk_sections([Section("a", 'sheet "X"'), Section("b", 'sheet "Y"')])
    assert mixed[0].location == 'sheet "X" to sheet "Y"'


def test_scan_without_ocr_says_what_is_missing() -> None:
    parsed = parse("scan.pdf", scanned_pdf("Hello", "World"))
    assert parsed.warning and "2 of 2 pages (1, 2)" in parsed.warning and "OCR" in parsed.warning


class FakeOcr:
    def read_pages(self, pdf: bytes, pages: list[int]) -> dict[int, str]:
        return {pages[0]: "Read by OCR"}


def test_ocr_fills_empty_pages_only() -> None:
    parsed = parse("scan.pdf", scanned_pdf("One", "Two"), FakeOcr())
    assert parsed.sections[0] == Section("Read by OCR", "page 1")
    assert parsed.warning == "No text found on 1 of 2 pages (2)."


def test_missing_tesseract_is_a_retryable_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("pytesseract.pytesseract.tesseract_cmd", "no-such-program")
    with pytest.raises(OcrUnavailable):
        parse("scan.pdf", scanned_pdf("Hello"), TesseractOcr())


@pytest.mark.skipif(shutil.which("tesseract") is None, reason="tesseract is not installed")
def test_real_ocr_reads_a_scan() -> None:
    pdf = scanned_pdf("Annual leave is 24 days", "Badge number 7731")
    parsed = parse("scan.pdf", pdf, TesseractOcr())
    assert "24 days" in parsed.sections[0].text and "7731" in parsed.sections[1].text
    assert parsed.warning is None
    with pytest.raises(ValueError, match="Too many"):
        parse("scan.pdf", pdf, TesseractOcr(max_pages=1))
