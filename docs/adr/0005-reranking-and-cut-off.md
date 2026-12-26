# ADR 0005: Re-ranking and "I don't know"

**Status:** Accepted

## Context
Search always returns something, so an unrelated question still got an answer built on unrelated text. Rank
fusion scores can't tell: the first result scores about the same whether it fits or not.

## Decision
A reranker scores the best 30 results against the question from 0 to 1. The best 6 are used, and results
under `RAG_MIN_RELEVANCE` are dropped. With nothing left, the answer is "I couldn't find this" and no model
is called. With Voyage embeddings the reranker is `rerank-2.5`; otherwise a free one that compares words.

## Measured
71 questions, with the free word-based search and reranker (`python -m evals.run_eval --compare`):

| Setting | Right document first (direct) | Right document first (reworded) | Refused when there is no answer | Refused wrongly |
|---|---|---|---|---|
| Search only | 83% | 43% | 0% | 0% |
| + reranker | 97% | 57% | 0% | 0% |
| + cut-off 0.35 | 97% | 43% | 86% | 14% |

The cut-off trades some reworded questions for far fewer made-up answers. The word-based reranker can't see
that "vacation" means "holiday"; a model can. The cut-off was chosen on these same questions, so expect
somewhat worse numbers on new ones.

## Consequences
* **The Voyage cut-off of 0.3 is a starting value and has not been measured.** Run the evaluation with your
  own documents and keys before relying on it.
* If the reranker is down, answers use the search order without a cut-off
  (`rag_rerank_failures_total` counts this).
