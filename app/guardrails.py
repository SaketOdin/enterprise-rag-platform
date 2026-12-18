"""Lightweight input guardrails applied before retrieval and generation.

These are cheap, deterministic first-line checks. They complement (not replace) the
model's own safety training and the prompt-level injection defences in ``llm.py``.
"""

from __future__ import annotations

import re

_INJECTION_PATTERNS = [
    r"ignore (all |any )?(previous|prior|above) (instructions|prompts)",
    r"disregard (the |your )?(system|previous) (prompt|instructions)",
    r"you are now (in )?(developer|dan|jailbreak) mode",
    r"reveal (your|the) (system prompt|hidden instructions)",
]
_INJECTION = re.compile("|".join(_INJECTION_PATTERNS), re.IGNORECASE)

_PII = {
    "EMAIL": re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b"),
    "CARD": re.compile(r"\b(?:\d[ -]?){13,16}\b"),
    "PHONE": re.compile(r"(?<!\d)(?:\+?\d{1,3}[ -]?)?\d{10}(?!\d)"),
}


class GuardrailViolation(ValueError):
    pass


def check_prompt_injection(text: str) -> None:
    if _INJECTION.search(text):
        raise GuardrailViolation("The question looks like a prompt-injection attempt.")


def redact_pii(text: str) -> str:
    """Mask PII before it is logged or cached."""
    for label, pattern in _PII.items():
        text = pattern.sub(f"[{label}]", text)
    return text
