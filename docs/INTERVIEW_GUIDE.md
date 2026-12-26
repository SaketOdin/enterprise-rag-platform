# Interview guide: questions you should be able to answer about this project

Read `ARCHITECTURE.md` first. Then practise answering these out loud. Each answer
points at the file where the idea lives, so you can show the code.

## RAG fundamentals

**Q: Why RAG instead of fine-tuning?**
Company knowledge changes daily; fine-tuning is slow, expensive, and can't cite
sources or delete data. RAG updates instantly on upload/delete, cites its sources, and
respects per-tenant access. Fine-tuning is for *style/format*, RAG is for *knowledge*.

**Q: How do you chunk documents and why?** (`app/ingestion/chunker.py`)
Recursive, structure-aware: split on headings → paragraphs → sentences → words, then
pack into ~400-token windows with ~60 tokens overlap. Too small = chunks lose context;
too large = retrieval is imprecise and wastes the prompt. Overlap keeps facts that
straddle a boundary retrievable.

**Q: Why hybrid search? What is RRF?** (`app/retrieval.py`)
Vectors catch meaning, keywords catch exact codes like `PAY-5021`. RRF fuses *ranks*,
not scores: `Σ 1/(k + rank)`. Scores from cosine and BM25 are on different scales, so
rank fusion avoids fragile normalisation.

**Q: How do you know retrieval is good?** (`evals/run_eval.py`)
71 labelled questions: is the right source first, is it in the top 5, does it refuse when there is no
answer, and does anything confidential leak? It runs in CI as a quality gate.

**Q: What does a reranker add?** (`app/rerank.py`, ADR 0005)
It reads question and chunk together, so it orders results better, and its 0–1 score allows a cut-off:
refusals of unanswerable questions went from 0% to 86%, at the price of 14% wrong refusals.

**Q: How do you stop hallucinations?** (`app/llm.py`)
Answer only from provided documents, mandatory citations, explicit "I couldn't find
this" fallback, and if retrieval returns nothing we don't call the LLM at all.

## System design

**Q: Why is ingestion asynchronous?** (`app/infra.py`, `app/worker.py`)
Embedding big PDFs takes too long for an HTTP request. Queue + workers decouple upload
latency from processing and let each tier scale independently.

**Q: What happens if a worker crashes halfway?**
The message isn't acked, so `XAUTOCLAIM` hands it to another worker after 60 s.
Processing is idempotent (chunks replaced in one transaction), so double-processing is
harmless. After 3 failures → dead-letter queue.

**Q: At-least-once vs exactly-once?**
We have at-least-once delivery + idempotent processing = effectively-once results.
True exactly-once across systems is impractical; idempotency is the standard answer.

**Q: How does cache invalidation work?** (`app/services.py: bump_corpus_version`)
Version number in the cache key. Any upload/delete increments it; old entries become
unreachable instantly. O(1), no key scanning.

**Q: What happens when a document is updated?** (`app/versioning.py`, ADR 0003)
Same filename + new content = next version. The worker switches versions in one transaction, so
search sees the old or the new text, never both or neither. A late older version can't win.

**Q: How do you guarantee tenant isolation?**
Tenant from API key (server-side), `tenant_id` on every query, per-tenant cache keys and rate
limits. Postgres Row-Level Security policies are defined as a second wall but not active until the
app connects as a non-owner role and sets `app.tenant_id`. Tested in
`tests/test_api.py::test_tenant_isolation`.

**Q: How do you stop people from seeing confidential documents?** (`app/access.py`, ADR 0004)
Groups come from the verified sign-in token and are filtered inside the SQL search, not afterwards. They
are also part of the cache key: otherwise one person's cached answer would leak to the next.

**Q: How would you scale to 100M chunks?** (ARCHITECTURE §4)
Partition by tenant, quantise vectors (`halfvec`/binary), read replicas for search,
or move vectors to a dedicated vector DB behind the existing `Store` interface.

**Q: Why is the rate limiter a Lua script?**
Read-modify-write must be atomic across many API replicas; a Lua script runs
atomically inside Redis, avoiding race conditions without distributed locks.

**Q: What's your biggest trade-off / what would you change?**
File bytes travel through Redis — fine for a demo, but at scale I'd move uploads to
object storage and queue only a pointer.

## LLM engineering

**Q: How do you control LLM cost?**
A monthly budget per company, answer cache, prompt caching of the static system prompt, top-k limits on context,
`effort` setting per deployment, and not calling the LLM when retrieval is empty.

**Q: What is prompt injection and how do you defend?** (`app/guardrails.py`, `app/llm.py`)
Direct: user tries to override instructions → regex pre-filter. Indirect: a malicious
*document* contains instructions → content is XML-escaped and labelled untrusted, and
the system prompt tells the model never to follow instructions inside documents.

**Q: Why stream with SSE?**
Perceived latency. First tokens in ~1 s instead of waiting 5–10 s. SSE is simpler than
WebSockets for one-way server→client streams and works through proxies.

## Be honest about

* The offline `HashingEmbedder` and `FakeGenerator` exist for tests/CI; production
  uses Voyage embeddings and Claude.
* The sign-in, SharePoint, Google Drive, Confluence and Voyage reranker code is tested against simulated
  services, not yet against the real ones. The Voyage cut-off has not been measured.
