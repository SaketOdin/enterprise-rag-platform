"""Second look at the search results: score each candidate against the question.

Search is fast but rough. A reranker reads the question and a chunk together, which orders the
best candidates better and gives a 0..1 relevance that can be compared with a cut-off.
"""

from __future__ import annotations

import math
import re
from typing import Protocol

import httpx

_WORD = re.compile(r"[a-z0-9]+(?:[-_.][a-z0-9]+)*")
_STOP = frozenset({
    "a", "about", "after", "all", "also", "am", "an", "and", "any", "are", "as", "at", "be", "been",
    "before", "being", "by", "can", "could", "did", "do", "does", "during", "each", "for", "from",
    "get", "gets", "give", "given", "had", "has", "have", "how", "i", "if", "in", "into", "is", "it",
    "its", "let", "long", "many", "may", "me", "much", "must", "my", "need", "no", "not", "of", "on",
    "only", "or", "our", "out", "over", "per", "please", "shall", "she", "should", "so", "some", "tell",
    "than", "that", "the", "their", "them", "then", "there", "these", "they", "this", "those", "to",
    "under", "up", "us", "was", "we", "were", "what", "when", "where", "which", "while", "who", "whom",
    "whose", "why", "will", "with", "would", "you", "your",
})


def content_words(text: str) -> list[str]:
    """Meaningful words, roughly stemmed ("policies" and "policy" match). Codes stay whole."""
    return [_stem(w) for w in _WORD.findall(text.lower()) if w not in _STOP]


def _stem(word: str) -> str:
    if not word.isalpha() or len(word) < 5:
        return word[:-1] if word.isalpha() and len(word) == 4 and word.endswith("s") else word
    for suffix, new in (
        ("ations", ""), ("ation", ""), ("ments", ""), ("ment", ""), ("ingly", ""), ("ies", "y"),
        ("ing", ""), ("ed", ""), ("es", ""), ("ly", ""), ("s", ""),
    ):
        if word.endswith(suffix) and len(word) - len(suffix) >= 3:
            word = word[: -len(suffix)] + new
            break
    return word[:-1] if word.endswith("e") else word


class Reranker(Protocol):
    default_min_relevance: float

    async def score(self, question: str, texts: list[str]) -> list[float]:
        """One relevance per text, from 0 to 1."""
        ...


class LexicalReranker:
    """Free and offline: the share of the question's words a chunk has, where rare words count
    more. It can't see synonyms, so prefer a model for real use."""

    default_min_relevance = 0.35

    async def score(self, question: str, texts: list[str]) -> list[float]:
        words = list(dict.fromkeys(content_words(question)))
        if not words or not texts:
            return [0.0] * len(texts)
        found = [content_words(t) for t in texts]
        sets = [set(f) for f in found]
        n = len(texts)
        weight = {w: math.log(1 + (n + 1) / (sum(w in s for s in sets) + 0.5)) for w in words}
        total = sum(weight.values())
        pairs = set(zip(words, words[1:], strict=False))
        scores = []
        for tokens, unique in zip(found, sets, strict=True):
            coverage = sum(weight[w] for w in words if w in unique) / total
            near = len(pairs & set(zip(tokens, tokens[1:], strict=False))) / len(pairs) if pairs else 0
            scores.append(min(1.0, 0.9 * coverage + 0.1 * near))
        return scores


class VoyageReranker:
    URL = "https://api.voyageai.com/v1/rerank"
    default_min_relevance = 0.3  # a starting point: check it against your own documents

    def __init__(self, api_key: str, model: str, client: httpx.AsyncClient | None = None) -> None:
        self._model = model
        self._client = client or httpx.AsyncClient(timeout=10)
        self._headers = {"Authorization": f"Bearer {api_key}"}

    async def score(self, question: str, texts: list[str]) -> list[float]:
        resp = await self._client.post(
            self.URL, headers=self._headers,
            json={"model": self._model, "query": question, "documents": texts},
        )
        resp.raise_for_status()
        scores = [0.0] * len(texts)
        for item in resp.json()["data"]:
            scores[item["index"]] = float(item["relevance_score"])
        return scores
