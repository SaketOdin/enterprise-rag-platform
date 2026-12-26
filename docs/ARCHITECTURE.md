# Architecture

## 1. Problem

Employees waste hours searching wikis, PDFs and runbooks. We want a service where a
company uploads its documents and staff ask questions in natural language, getting
**grounded answers with citations** — never hallucinated policy.

### Requirements

| Functional | Non-functional |
|---|---|
| Upload PDF / Markdown / text documents | **Multi-tenant**: tenant A can never see tenant B's data |
| Ask questions, get answers with citations | p95 time-to-first-token < 2 s (streaming) |
| Stream answers token-by-token | Ingestion is async; uploads return in < 200 ms |
| List / delete documents | Horizontally scalable, stateless API tier |
| | Observable: metrics, traces, structured logs |
| | Safe: rate limits, prompt-injection defences, idempotent retries |

## 2. High-level design

```mermaid
flowchart LR
    C[Browser or client] -->|HTTPS + token or API key| LB[Load balancer]
    LB --> API1[API replica]
    LB --> API2[API replica]
    API1 & API2 -->|rate limit, answer cache,<br/>job queue| R[(Redis)]
    API1 & API2 -->|hybrid search| PG[(Postgres + pgvector)]
    API1 & API2 -->|stream answer| CL[Claude API]
    R -->|Redis Streams<br/>consumer group| W1[Ingest worker]
    R --> W2[Ingest worker]
    W1 & W2 -->|embed| EM[Embeddings API]
    W1 & W2 -->|chunks + vectors| PG
    API1 & W1 -.->|OTLP traces| J[Jaeger]
    P[Prometheus] -.->|scrape /metrics| API1
```

### Write path (ingestion)

```mermaid
sequenceDiagram
    participant U as Client
    participant A as API
    participant DB as Postgres
    participant Q as Redis Stream
    participant W as Worker
    U->>A: POST /v1/documents (file)
    A->>A: sha256(content)
    A->>DB: duplicate, or INSERT next version (status=queued)
    A->>Q: XADD ingest job
    A-->>U: 202 Accepted {document_id}
    W->>Q: XREADGROUP (or XAUTOCLAIM stale)
    W->>W: parse -> chunk -> embed (batched)
    W->>DB: BEGIN; un-mark old version; INSERT chunks as current; COMMIT
    W->>A: bump tenant corpus_version (cache invalidation)
    W->>Q: XACK
```

### Read path (query)

```mermaid
sequenceDiagram
    participant U as Client
    participant A as API
    participant R as Redis
    participant DB as Postgres
    participant L as Claude
    U->>A: POST /v1/query {question, stream}
    A->>R: token bucket (Lua, atomic)
    A->>A: guardrails (prompt-injection check)
    opt follow-up question
        A->>L: rewrite as a complete question
    end
    A->>R: GET answer:{tenant}:v{corpus_version}:{hash of question + groups}
    alt cache hit
        R-->>A: cached answer
    else miss
        par dense
            A->>DB: ORDER BY embedding <=> q LIMIT 30 (HNSW)
        and sparse
            A->>DB: ts_rank_cd(tsv, any word) LIMIT 30 (GIN)
        end
        A->>A: Reciprocal Rank Fusion -> re-rank -> cut-off -> top 6
        A->>DB: audit event
        A->>L: stream (cached system prompt + <documents>)
        L-->>A: tokens
        A->>R: SET answer (TTL 1h)
    end
    A-->>U: SSE: citations, tokens..., done
    A->>DB: question log: cost, sources
```

## 3. Key design decisions

### 3.1 Hybrid retrieval with Reciprocal Rank Fusion
Dense vectors understand paraphrase ("vacation" ≈ "annual leave") but are weak on exact
identifiers (`PAY-5021`, `EXP-104`). Full-text search is the opposite. We run both
**in parallel** (`asyncio.gather`) and fuse their *ranks* with RRF
(`score = Σ 1/(60 + rank)`). RRF needs no score normalisation or tuning, which is why it
is the industry default. See `app/retrieval.py`.

### 3.2 Postgres + pgvector instead of a dedicated vector DB
* One database holds documents, chunks, vectors and full-text indexes → transactional
  re-indexing (delete + insert chunks atomically), joins, backups, RLS — for free.
* HNSW index gives ~millisecond ANN search up to tens of millions of vectors.
* **When we'd switch**: beyond ~50–100M vectors, or when we need disk-based ANN /
  tiered storage, move vectors to a dedicated engine (Qdrant, Milvus, Vespa) and keep
  metadata in Postgres. The `Store` interface (`app/store/base.py`) makes this a new
  adapter, not a rewrite.

### 3.3 Asynchronous ingestion via Redis Streams
Parsing + embedding a 200-page PDF takes seconds to minutes — far too slow for an HTTP
request. The API enqueues and returns `202 Accepted`; workers scale independently.
* **At-least-once delivery**: consumer groups + `XACK`; a crashed worker's messages are
  reclaimed with `XAUTOCLAIM` after 60 s. A heartbeat protects slow jobs, such as long scans.
* **Idempotency**: chunks are *replaced* inside a transaction, so processing the same
  job twice yields the same state.
* **Retries + DLQ**: transient errors retry up to 3 times; permanent errors
  (unsupported file) go straight to the `ingest:dead` stream and the document is
  marked `failed`.
* **Trade-off**: the job currently carries the file bytes (base64). At scale, store the
  file in object storage (S3/GCS) and put only its key on the queue — Redis memory is
  expensive and stream entries should stay small. Kafka would replace Redis Streams
  when we need long retention/replay across many consumer types.

### 3.4 Document versions
A changed file with a known name becomes the next version of that document. The old version keeps
answering until the new one is ready, then both switch in one transaction. See
[ADR 0003](adr/0003-document-versions.md).

### 3.5 Caching and O(1) invalidation
Identical questions are common (onboarding, policy FAQs). Answers are cached in Redis
under `answer:{tenant}:v{corpus_version}:{sha256(question + caller's groups)}`. When a tenant's corpus
changes we `INCR corpus_version` — every old key becomes unreachable instantly and
expires via TTL. No scans, no stale answers after a policy update.
A **semantic cache** (match on question *embedding* similarity) is the next step; it
raises hit rate but risks returning an answer to a subtly different question, so it
needs a high similarity threshold and evaluation first.

### 3.6 Multi-tenancy
* Every `Store` method takes `tenant_id`; every SQL query filters on it.
* Postgres **Row-Level Security** policies are defined (`migrations/001_init.sql`) but not active yet: the app
  connects as the table owner, which is exempt. To enable them, connect as a non-owner role and set
  `app.tenant_id` in every transaction.
* Rate limits and cache keys are per tenant (noisy-neighbour protection).
* Tenant is derived server-side from the token or API key — never from the request body.

### 3.7 Rate limiting
Token bucket implemented as a **Redis Lua script** so the read-modify-write is atomic
across all API replicas. Returns `429` with `Retry-After`.

### 3.8 LLM layer
* Model `claude-opus-5-5` with adaptive thinking and an `effort` knob to trade cost
  vs. quality per deployment.
* **Prompt caching**: the system prompt is static and marked `cache_control`, so
  repeated requests reuse it at a fraction of the cost and latency.
* **Grounding**: the model must answer only from the numbered `<document>` blocks and
  cite them `[n]`; if not found, it says so.
* **Indirect prompt injection**: retrieved text is XML-escaped (a document cannot
  close its own `<document>` tag) and explicitly labelled as untrusted data.
* **Server-side fallbacks** (`fallbacks="default"`) keep requests answering if a
  safety classifier declines on the primary model.
* **Streaming (SSE)**: citations are sent first, then tokens — users see progress in
  ~1 s even when a full answer takes 5–10 s.

### 3.9 Permissions
Each document lists the groups that can read it, and both searches filter on them. See
[ADR 0004](adr/0004-document-permissions.md) and [sign-in](SIGN_IN.md).

### 3.10 Re-ranking and refusing
See [ADR 0005](adr/0005-reranking-and-cut-off.md).

### 3.11 Activity and cost
* `audit_events` records questions, uploads, reads, deletions and access changes. The question is recorded
  before the answer is sent. Rows are removed after `RAG_ACTIVITY_RETENTION_DAYS` (365).
* `query_log` holds one row per question with tokens, cost and feedback. An answer that the user cancels
  is still counted, with estimated output tokens.
* The monthly budget is checked before each paid call. Requests already running can go slightly over it.
  Cached answers stay available. Voyage's costs are not included.
* Emails, phone and card numbers are masked by pattern in both tables. This does not find names or addresses.

### 3.12 Hexagonal architecture
Domain logic (`services.py`, `answering.py`) depends on interfaces (`Store`, `Embedder`, `Generator`,
`Cache`, `JobQueue`), wired in one place (`container.py`). That's why the full test
suite runs **in-memory in seconds with no Docker and no API keys**, while production uses
Postgres/Redis/Claude — same code paths.

## 4. Capacity estimate (back-of-the-envelope)

Assume 500 tenants × 2,000 employees, 5 questions/user/day, 10k docs/tenant.

| Quantity | Estimate |
|---|---|
| Queries/day | 500 × 2,000 × 5 = **5M/day ≈ 58 QPS avg, ~300 QPS peak** |
| Chunks | 500 × 10k docs × 20 chunks = **100M chunks** |
| Vector storage | 100M × 1024 dims × 4 B ≈ **400 GB** (+ HNSW overhead ~1.5×) |
| LLM cost driver | ~6 chunks × 400 tokens ≈ 2.5k input tokens/query; cache hit rate directly cuts spend |

Implications: 100M vectors is at the upper edge for a single pgvector node → partition
`chunks` by tenant hash, or use int8/binary quantisation (`halfvec`, 4–32× smaller), or
move vectors to a dedicated engine (§3.2). The API tier is stateless and CPU-light; the
bottleneck is LLM latency, so we scale on concurrency (async I/O) not cores.

## 5. Failure modes

| Failure | Behaviour |
|---|---|
| Worker crashes mid-job | Message un-acked → reclaimed by another worker after 60 s → idempotent re-index |
| Poison document | Fails 1–3 times → DLQ, document `failed` with error, other jobs unaffected; the previous version keeps answering |
| Redis down | `/readyz` returns 503 → load balancer stops routing; queries can't be rate-limited/cached |
| Postgres failover | Pool reconnects; in-flight requests fail fast with 500 and clients retry |
| Claude 429/5xx | SDK retries with backoff; refusal → server-side fallback model |
| Embedding API down | Ingestion retries, then DLQ; queries fail (can't embed question) → circuit breaker is a next step |
| Reranker down | Search order is used, without the cut-off; `rag_rerank_failures_total` rises |
| Sign-in provider down | Known signing keys keep working; the web page can't start new sign-ins |
| Prompt injection in an uploaded doc | Escaped + labelled untrusted; model instructed never to follow it |

## 6. Observability

* **Metrics** (`/metrics`, Prometheus): request rate/latency per route, retrieval
  latency, generation latency, cache hit/miss, ingestion success/failure, rate-limit
  rejections.
* **Traces** (OpenTelemetry → Jaeger): one trace per request across API → DB → LLM.
* **Logs** (structlog, JSON in prod): every line carries `request_id`, also returned
  as `X-Request-ID` so support can correlate a user report to logs.

## 7. Quality: evaluation as a CI gate

`evals/run_eval.py` indexes 15 documents and asks 71 questions: direct, reworded, follow-up, without an
answer, and confidential ones asked by someone without access. CI fails when a result is worse than the
limits in that file, and on any leak. It runs in memory and on Postgres. With the offline fake model only
search and refusals mean something; run it with real keys to judge answers.

`python -m evals.from_feedback <tenant>` turns answers that users marked as bad into new cases.

## 8. Roadmap

1. Object storage for uploads; pre-signed upload URLs.
2. Copy permissions from SharePoint and Drive instead of setting them per source.
3. LLM-as-judge faithfulness evals on real traffic samples.
4. Semantic cache with a calibrated similarity threshold.
