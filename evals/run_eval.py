"""Offline evaluation harness for retrieval and answer quality.

Metrics
* Hit@k   - did the expected source appear in the top-k retrieved chunks?
* MRR     - mean reciprocal rank of the first chunk from the expected source.
* Answer  - does the generated answer contain the expected fact?

Run:  python -m evals.run_eval            (offline: hashing embedder + fake LLM)
      RAG_LLM_PROVIDER=claude python -m evals.run_eval   (real Claude answers)

Use this in CI as a regression gate: a change to chunking, embeddings or prompts
must not drop these numbers.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

from app.config import Settings, get_settings
from app.container import build_container

ROOT = Path(__file__).resolve().parents[1]
TENANT = "eval"


async def evaluate(settings: Settings, k: int = 5) -> dict[str, float]:
    container = build_container(settings)
    await container.start()
    try:
        for path in sorted((ROOT / "data" / "sample").glob("*")):
            doc, _ = await container.ingestion.submit(TENANT, path.name, path.read_bytes())
            item = await container.queue.consume("eval", block_ms=1000)
            assert item is not None
            await container.ingestion.process(item[1])

        cases = [json.loads(line) for line in (Path(__file__).parent / "dataset.jsonl").open()]
        hits, rr, answers = 0, 0.0, 0
        for case in cases:
            results = await container.query.retrieve(TENANT, case["question"], k)
            sources = [r.chunk.filename for r in results]
            if case["expected_source"] in sources:
                hits += 1
                rr += 1.0 / (sources.index(case["expected_source"]) + 1)
            resp = await container.query.answer(TENANT, case["question"], k)
            if case["expected_answer_contains"].lower() in resp.answer.lower():
                answers += 1
        n = len(cases)
        return {"cases": n, f"hit@{k}": hits / n, "mrr": rr / n, "answer_accuracy": answers / n}
    finally:
        await container.close()


def main() -> None:
    settings = get_settings().model_copy(update={"vector_backend": "memory",
                                                 "cache_backend": "memory",
                                                 "queue_backend": "memory"})
    report = asyncio.run(evaluate(settings))
    print(json.dumps(report, indent=2))
    threshold = 0.8
    if report["hit@5"] < threshold:
        print(f"FAIL: hit@5 below {threshold}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
