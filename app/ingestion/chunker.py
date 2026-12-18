"""Structure-aware recursive chunker.

Splits on the strongest boundary available (headings > paragraphs > sentences > words)
so chunks stay semantically coherent, then packs pieces into windows of roughly
``chunk_size`` tokens with ``overlap`` tokens carried over between windows.

Token counts are approximated (1 token ~= 0.75 words) to keep ingestion fast and
dependency-free; exact counts are unnecessary for chunk sizing.
"""

from __future__ import annotations

import re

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


def chunk_text(text: str, chunk_size: int = 400, overlap: int = 60) -> list[str]:
    if overlap >= chunk_size:
        raise ValueError("overlap must be smaller than chunk_size")
    text = re.sub(r"[ \t]+", " ", text).strip()
    if not text:
        return []

    pieces = _split(text, chunk_size)
    chunks: list[str] = []
    window: list[str] = []
    window_tokens = 0

    for piece in pieces:
        t = approx_tokens(piece)
        if window and window_tokens + t > chunk_size:
            chunks.append(" ".join(window).strip())
            # Carry the tail of the previous window forward as overlap.
            carried: list[str] = []
            carried_tokens = 0
            for prev in reversed(window):
                pt = approx_tokens(prev)
                if carried_tokens + pt > overlap:
                    break
                carried.insert(0, prev)
                carried_tokens += pt
            window, window_tokens = carried, carried_tokens
        window.append(piece)
        window_tokens += t

    if window:
        chunks.append(" ".join(window).strip())
    return [c for c in chunks if c]
