"""Turn uploaded bytes into plain text. Extend by registering new suffixes."""

from __future__ import annotations

import io
from collections.abc import Callable

from pypdf import PdfReader


class UnsupportedFileType(ValueError):
    pass


def _parse_text(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")


def _parse_pdf(data: bytes) -> str:
    reader = PdfReader(io.BytesIO(data))
    return "\n\n".join(page.extract_text() or "" for page in reader.pages)


PARSERS: dict[str, Callable[[bytes], str]] = {
    ".txt": _parse_text,
    ".md": _parse_text,
    ".markdown": _parse_text,
    ".csv": _parse_text,
    ".json": _parse_text,
    ".pdf": _parse_pdf,
}


def parse(filename: str, data: bytes) -> str:
    suffix = "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    parser = PARSERS.get(suffix)
    if parser is None:
        raise UnsupportedFileType(f"Unsupported file type: {suffix or filename}")
    return parser(data)
