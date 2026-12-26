"""Turn uploaded bytes into text sections that remember where they came from.

Extend by registering new suffixes in ``PARSERS``. Parsing is CPU-bound: run it in a thread.
"""

from __future__ import annotations

import csv
import io
import re
import zipfile
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any, Protocol

from pypdf import PdfReader

MAX_UNZIPPED_BYTES = 300 * 1024 * 1024  # a small Office file can unpack to gigabytes
MAX_TEXT_CHARS = 10_000_000


class UnsupportedFileType(ValueError):
    pass


class OcrUnavailable(RuntimeError):
    """OCR is switched on but its program or language is missing. Worth a retry after a fix."""


@dataclass(frozen=True)
class Section:
    text: str
    location: str = ""  # shown in citations, e.g. "page 3"


@dataclass
class Parsed:
    sections: list[Section] = field(default_factory=list)
    warning: str | None = None  # shown to the uploader, e.g. pages that could not be read


class OcrEngine(Protocol):
    def read_pages(self, pdf: bytes, pages: list[int]) -> dict[int, str]:
        """Text of the given pages (counted from 0) of a scanned PDF."""
        ...


def _parse_text(data: bytes, ocr: OcrEngine | None) -> Parsed:
    return Parsed([Section(data.decode("utf-8-sig", errors="replace"))])


def _parse_pdf(data: bytes, ocr: OcrEngine | None) -> Parsed:
    pages = [page.extract_text() or "" for page in PdfReader(io.BytesIO(data)).pages]
    empty = [i for i, text in enumerate(pages) if not text.strip()]
    if empty and ocr:
        for i, text in ocr.read_pages(data, empty).items():
            pages[i] = text
        empty = [i for i in empty if not pages[i].strip()]
    warning = None
    if empty:
        shown = ", ".join(str(i + 1) for i in empty[:20]) + (", ..." if len(empty) > 20 else "")
        hint = "" if ocr else " If they are scans, turn on OCR."
        warning = f"No text found on {len(empty)} of {len(pages)} pages ({shown}).{hint}"
    return Parsed([Section(t, f"page {i}") for i, t in enumerate(pages, start=1)], warning)


def _table(rows: Iterable[Iterable[Any]]) -> Iterator[str]:
    """One line per row that repeats the column names, so a row still makes sense in any chunk."""
    header: list[str] | None = None
    for row in rows:
        cells = ["" if c is None else " ".join(str(c).split()) for c in row]
        if not any(cells):
            continue
        if header is None:
            header = cells
            yield " | ".join(c for c in cells if c)
            continue
        named = zip(header + [""] * len(cells), cells, strict=False)
        yield "; ".join(f"{h}: {c}" if h else c for h, c in named if c) + "."


def _parse_csv(data: bytes, ocr: OcrEngine | None) -> Parsed:
    text = data.decode("utf-8-sig", errors="replace")
    try:
        dialect: Any = csv.Sniffer().sniff(text[:4096], delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    return Parsed([Section("\n\n".join(_table(csv.reader(io.StringIO(text), dialect))))])


def _check_zip(data: bytes) -> None:
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        if sum(i.file_size for i in z.infolist()) > MAX_UNZIPPED_BYTES:
            raise ValueError("The file is too large when unpacked")


def _parse_docx(data: bytes, ocr: OcrEngine | None) -> Parsed:
    from docx import Document as open_docx
    from docx.table import Table

    _check_zip(data)
    # Word files don't store page numbers, so point to the nearest heading instead.
    parts: list[tuple[str, list[str]]] = [("", [])]
    for block in open_docx(io.BytesIO(data)).iter_inner_content():
        if isinstance(block, Table):
            parts[-1][1].extend(_table([c.text for c in row.cells] for row in block.rows))
        elif text := block.text.strip():
            style = (block.style.name or "") if block.style else ""
            if style.startswith("Heading") or style == "Title":
                parts.append((f'section "{text[:80]}"', [f"# {text}"]))
            else:
                parts[-1][1].append(text)
    return Parsed([Section("\n\n".join(lines), where) for where, lines in parts if lines])


def _parse_xlsx(data: bytes, ocr: OcrEngine | None) -> Parsed:
    from openpyxl import load_workbook

    _check_zip(data)
    book = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    try:
        return Parsed([
            Section("\n\n".join(_table(sheet.iter_rows(values_only=True))), f'sheet "{sheet.title}"')
            for sheet in book.worksheets
        ])
    finally:
        book.close()


def _shape_text(shapes: Iterable[Any]) -> Iterator[str]:
    for shape in shapes:
        if hasattr(shape, "shapes"):  # a group
            yield from _shape_text(shape.shapes)
        elif getattr(shape, "has_table", False):
            yield from _table([c.text for c in row.cells] for row in shape.table.rows)
        elif getattr(shape, "has_text_frame", False) and shape.text_frame.text.strip():
            yield shape.text_frame.text


def _parse_pptx(data: bytes, ocr: OcrEngine | None) -> Parsed:
    from pptx import Presentation

    _check_zip(data)
    sections = []
    for number, slide in enumerate(Presentation(io.BytesIO(data)).slides, start=1):
        parts = list(_shape_text(slide.shapes))
        if slide.has_notes_slide and (frame := slide.notes_slide.notes_text_frame):
            parts.append(frame.text)
        sections.append(Section("\n\n".join(p for p in parts if p.strip()), f"slide {number}"))
    return Parsed(sections)


class _HtmlText(HTMLParser):
    SKIP = {"script", "style", "template", "noscript"}
    BLOCKS = {"p", "div", "li", "tr", "br", "table", "ul", "ol", "section", "article", "pre"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self._skipping = 0

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag in self.SKIP:
            self._skipping += 1
        elif tag in {"h1", "h2", "h3", "h4", "h5", "h6"}:
            self.out.append(f"\n\n{'#' * int(tag[1])} ")
        elif tag in self.BLOCKS:
            self.out.append("\n\n")
        elif tag in {"td", "th"}:
            self.out.append(" | ")

    def handle_endtag(self, tag: str) -> None:
        if tag in self.SKIP:
            self._skipping = max(0, self._skipping - 1)
        elif tag[0] == "h" and tag[1:].isdigit():
            self.out.append("\n\n")

    def handle_data(self, data: str) -> None:
        if not self._skipping:
            self.out.append(re.sub(r"\s+", " ", data))


def _parse_html(data: bytes, ocr: OcrEngine | None) -> Parsed:
    parser = _HtmlText()
    parser.feed(data.decode("utf-8-sig", errors="replace"))
    parser.close()
    return Parsed([Section("".join(parser.out))])


PARSERS: dict[str, Callable[[bytes, OcrEngine | None], Parsed]] = {
    ".txt": _parse_text,
    ".md": _parse_text,
    ".markdown": _parse_text,
    ".json": _parse_text,
    ".csv": _parse_csv,
    ".pdf": _parse_pdf,
    ".docx": _parse_docx,
    ".xlsx": _parse_xlsx,
    ".pptx": _parse_pptx,
    ".html": _parse_html,
    ".htm": _parse_html,
}


def file_suffix(filename: str) -> str:
    return "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ""


def parse(filename: str, data: bytes, ocr: OcrEngine | None = None) -> Parsed:
    parser = PARSERS.get(file_suffix(filename))
    if parser is None:
        raise UnsupportedFileType(f"Unsupported file type: {file_suffix(filename) or filename}")
    try:
        parsed = parser(data, ocr)
    except (ValueError, MemoryError, OcrUnavailable):
        raise
    except Exception as exc:
        # A damaged or password-protected file stays unreadable: ValueError means don't retry.
        raise ValueError(f"The file could not be read ({type(exc).__name__})") from exc
    if sum(len(s.text) for s in parsed.sections) > MAX_TEXT_CHARS:
        raise ValueError("The file contains too much text; split it into smaller files")
    # Postgres can't store NUL characters, which some PDFs contain.
    parsed.sections = [Section(s.text.replace("\x00", ""), s.location) for s in parsed.sections]
    return parsed
