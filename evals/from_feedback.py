"""Turn answers that users marked as not helpful into evaluation cases.

    RAG_VECTOR_BACKEND=postgres python -m evals.from_feedback acme > cases.jsonl

Fill in ``expected_source`` and ``expected_answer_contains`` by hand, then add the good ones to
dataset.jsonl. The questions come from real users: check them for confidential details first.
"""

from __future__ import annotations

import argparse
import asyncio
import json

from app.config import get_settings
from app.container import build_container


async def export(tenant: str, limit: int) -> list[dict]:
    container = build_container(get_settings())
    await container.start()
    try:
        queries = await container.activity.store.list_queries(tenant, limit, helpful=False)
    finally:
        await container.close()
    return [
        {
            "kind": "paraphrase", "question": q.question, "expected_source": "",
            "expected_answer_contains": "", "note": q.comment or "", "bad_answer": q.answer,
        }
        for q in queries
    ]


def main() -> None:
    parser = argparse.ArgumentParser(description="Export badly rated questions")
    parser.add_argument("tenant")
    parser.add_argument("--limit", type=int, default=200)
    args = parser.parse_args()
    for case in asyncio.run(export(args.tenant, args.limit)):
        print(json.dumps(case, ensure_ascii=False))


if __name__ == "__main__":
    main()
