"""Structure-aware recursive chunker.

Splits on the strongest boundary available (headings > paragraphs > sentences > words)
so chunks stay semantically coherent, then packs pieces into windows of roughly
``chunk_size`` tokens with ``overlap`` tokens carried over between windows.

Token counts are approximated (1 token ~= 0.75 words) to keep ingestion fast and
dependency-free; exact counts are unnecessary for chunk sizing.
"""

from __future__ import annotations

import re

from app.ingestion.parsers import Section

_SEPARATORS = [r"\n(?=#{1,6} )", r"\n\s*\n", r"(?<=[.!?])\s+", r"\s+"]


def approx_tokens(text: str) -> int:
    return max(1, round(len(text.split()) / 0.75))


def _split(text: str, max_tokens: int, level: int = 0) -> list[str]:
    if approx_tokens(text) <= max_tokens or level >= len(_SEPARATORS):
        return [text]
    parts = [p for p in re.split(_SEPARATORS[level], text) if p.strip()]
    if len(parts) <= 1:
        return _split(text, max_tokens, level + 1)
    out: list[str] = []
    for part in parts:
        out.extend(_split(part, max_tokens, level + 1))
    return out


def _merge_locations(first: str, last: str) -> str:
    """("page 3", "page 5") -> "pages 3-5"."""
    if first == last or not (first and last):
        return first or last
    unit, _, start = first.rpartition(" ")
    other, _, end = last.rpartition(" ")
    if unit == other and start.isdigit() and end.isdigit():
        return f"{unit}s {start}-{end}"
    return f"{first} to {last}"


def chunk_sections(
    sections: list[Section], chunk_size: int = 400, overlap: int = 60
) -> list[Section]:
    """Pack sections into chunks. Each chunk's location covers every section it has text from."""
    if overlap >= chunk_size:
        raise ValueError("overlap must be smaller than chunk_size")
    pieces: list[Section] = []
    for section in sections:
        text = re.sub(r"[ \t]+", " ", section.text).strip()
        if text:
            pieces.extend(Section(p, section.location) for p in _split(text, chunk_size))

    chunks: list[Section] = []
    window: list[Section] = []
    window_tokens = 0

    def flush() -> None:
        text = " ".join(p.text for p in window).strip()
        if text:
            chunks.append(Section(text, _merge_locations(window[0].location, window[-1].location)))

    for piece in pieces:
        t = approx_tokens(piece.text)
        if window and window_tokens + t > chunk_size:
            flush()
            # Carry the tail of the previous window forward as overlap.
            carried: list[Section] = []
            carried_tokens = 0
            for prev in reversed(window):
                pt = approx_tokens(prev.text)
                if carried_tokens + pt > overlap:
                    break
                carried.insert(0, prev)
                carried_tokens += pt
            window, window_tokens = carried, carried_tokens
        window.append(piece)
        window_tokens += t
    if window:
        flush()
    return chunks


def chunk_text(text: str, chunk_size: int = 400, overlap: int = 60) -> list[str]:
    return [c.text for c in chunk_sections([Section(text)], chunk_size, overlap)]
