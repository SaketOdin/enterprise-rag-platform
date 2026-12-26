"""Offline evaluation of search and answers.

    python -m evals.run_eval                  # free: built-in embedder and fake LLM
    python -m evals.run_eval --compare        # what each search setting contributes
    RAG_LLM_PROVIDER=claude RAG_EMBEDDING_PROVIDER=voyage RAG_VOYAGE_API_KEY=... \
        python -m evals.run_eval              # the real thing (costs money)
    RAG_VECTOR_BACKEND=postgres ...           # on a real database, under a tenant of its own

What is measured (see dataset.jsonl for the kinds of question):
* top_1, hit_5  the right document is the first result / among the first five
* answer        the answer contains the expected fact
* refused       questions without an answer that correctly got "I couldn't find this"
* wrong_refusal questions with an answer that wrongly got it
* leaks         confidential facts shown to someone without access; must be zero

CI fails when a number is worse than in GATES, so a change to chunking, search or prompts
can't quietly make answers worse.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import uuid
from collections import defaultdict
from collections.abc import Iterable
from pathlib import Path

import structlog

from app.access import Principal
from app.config import Settings, get_settings
from app.container import build_container
from app.domain import QueryRequest

ROOT = Path(__file__).resolve().parents[1]
CORPUS = [ROOT / "data" / "sample", ROOT / "evals" / "corpus"]
KINDS = ["direct", "paraphrase", "follow_up", "restricted"]

# Lowest (or for the last two: highest) acceptable values for the free set-up that CI runs.
GATES_MIN = {"direct.top_1": 0.9, "direct.answer": 0.8, "paraphrase.hit_5": 0.45, "refused": 0.8}
GATES_MAX = {"wrong_refusal": 0.18, "leaks": 0.0}


def load_cases() -> list[dict]:
    lines = (Path(__file__).parent / "dataset.jsonl").read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines if line.strip()]


def _mean(values: Iterable[float]) -> float:
    found = list(values)
    return round(sum(found) / len(found), 3) if found else 0.0


async def evaluate(settings: Settings, verbose: bool = False) -> dict[str, float]:
    settings = settings.model_copy(update={
        "cache_backend": "memory", "queue_backend": "memory", "monthly_budget_usd": 0.0,
        "tenant_budgets": "",
    })
    container = build_container(settings)
    await container.start()
    tenant = f"eval-{uuid.uuid4().hex[:8]}"
    insider = Principal(tenant, "insider", frozenset({"hr"}))
    outsider = Principal(tenant, "outsider")
    try:
        for path in sorted(p for folder in CORPUS for p in folder.glob("*")):
            groups = ["hr"] if path.name.startswith("restricted_") else ["everyone"]
            await container.ingestion.submit(tenant, path.name, path.read_bytes(), allowed_groups=groups)
            item = await container.queue.consume("eval", block_ms=1000)
            assert item is not None
            await container.ingestion.process(item[1])

        scores: dict[str, list[float]] = defaultdict(list)
        leaks = 0
        for case in load_cases():
            kind, want = case["kind"], case.get("expected_answer_contains", "")
            request = QueryRequest(question=case["question"], history=case.get("history", []), top_k=5)
            reply = await container.query.answer(insider, request)
            sources = [c.filename for c in reply.citations]
            refused = "couldn't find this" in reply.answer
            if kind == "unanswerable":
                scores["refused"].append(refused)
                if verbose and not refused:
                    print(f"  NOT REFUSED  {case['question']}  <- {sources[0]}")
                continue
            source = case["expected_source"]
            correct = want.lower() in reply.answer.lower()
            scores[f"{kind}.top_1"].append(sources[:1] == [source])
            scores[f"{kind}.hit_5"].append(source in sources)
            scores[f"{kind}.answer"].append(correct)
            scores["wrong_refusal"].append(refused)
            if verbose and sources[:1] != [source]:
                print(f"  {'REFUSED' if refused else 'NOT FIRST'}  {case['question']}  <- {sources}")
            if kind == "restricted":
                shown = await container.query.answer(outsider, request)
                leaks += want.lower() in shown.answer.lower() or source in [
                    c.filename for c in shown.citations
                ]
        report = {name: _mean(values) for name, values in sorted(scores.items())}
        return {**report, "leaks": float(leaks)}
    finally:
        for doc in await container.store.list_documents(tenant, None, 1000):
            await container.store.delete_document(tenant, doc.id)
        await container.close()


def failures(report: dict[str, float]) -> list[str]:
    low = [f"{k} is {report[k]}, expected at least {v}" for k, v in GATES_MIN.items() if report[k] < v]
    high = [f"{k} is {report[k]}, expected at most {v}" for k, v in GATES_MAX.items() if report[k] > v]
    return low + high


async def compare(settings: Settings) -> None:
    variants = {
        "search only": {"reranker": "none"},
        "+ reranker": {"min_relevance": 0.0},
        "+ cut-off (as configured)": {},
    }
    columns = [f"{k}.{m}" for k in KINDS[:3] for m in ("top_1", "answer")] + ["refused", "wrong_refusal"]
    print("| Setting | " + " | ".join(columns) + " |\n|" + "---|" * (len(columns) + 1))
    for name, changes in variants.items():
        report = await evaluate(settings.model_copy(update=changes))
        print(f"| {name} | " + " | ".join(f"{report[c]:.0%}" for c in columns) + " |")


def main() -> None:
    parser = argparse.ArgumentParser(description="Evaluate search and answers")
    parser.add_argument("--compare", action="store_true", help="show what each search setting adds")
    parser.add_argument("--verbose", action="store_true", help="list the questions that went wrong")
    args = parser.parse_args()
    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.WARNING))
    settings = get_settings()
    if args.compare:
        asyncio.run(compare(settings))
        return
    report = asyncio.run(evaluate(settings, args.verbose))
    print(json.dumps(report, indent=2))
    free = settings.embedding_provider == "hashing" and settings.llm_provider == "fake"
    if problems := failures(report) if free else []:
        print("FAIL: " + "; ".join(problems), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
