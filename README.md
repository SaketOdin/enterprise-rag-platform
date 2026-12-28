# Enterprise RAG Platform

A multi-tenant, production-style **Retrieval-Augmented Generation** service: companies
upload their documents, employees ask questions in plain English and get **streamed,
cited answers** grounded in those documents, powered by **Claude**.

Built to demonstrate AI engineering *and* backend system design: hybrid retrieval,
async ingestion pipelines, caching, rate limiting, multi-tenancy, observability, and
evaluation-driven quality gates.

![CI](https://github.com/SaketOdin/enterprise-rag-platform/actions/workflows/ci.yml/badge.svg)

## Contents

- [The problem](#the-problem)
- [The solution](#the-solution)
- [Highlights](#highlights)
- [Architecture](#architecture)
- [High-level design](#high-level-design)
- [Low-level design](#low-level-design)
- [Design decisions](#design-decisions)
- [Quick start](#quick-start)
- [API](#api)
- [Project layout](#project-layout)
- [Configuration](#configuration)
- [Built with](#built-with)
- [Run in a dev container](#run-in-a-dev-container)
- [Known limits](#known-limits)
- [Glossary](#glossary)
- [License](#license)

## The problem

Company knowledge sits in handbooks, policies, slides and scanned PDFs. People cannot find the right page, so they ask a colleague or guess. Pasting documents into a chatbot does not solve it, because a company needs more than an answer:

- **Proof.** An answer without its source cannot be trusted or checked.
- **Privacy.** A salary policy must not reach someone who may not open it, and one customer must never see another customer's files.
- **Freshness.** When a policy changes, the old text has to stop being used, without a gap while the new file is processed.
- **Honesty.** When the documents do not contain the answer, the system has to say so.
- **Control.** Someone has to see what it costs, who asked what, and whether quality dropped after a change.

## The solution

A service where each company uploads its documents and employees ask questions in plain English.

1. Uploads are accepted at once and processed in the background: read (with OCR for scans), split, embedded and stored.
2. A question runs two searches at the same time, one by meaning and one by keywords, over **only the documents that person may read**.
3. The two result lists are merged, re-scored and cut off below a relevance limit.
4. Claude writes the answer from those passages only and marks the source of each statement. If nothing relevant is left, the answer is "I couldn't find this in the knowledge base."
5. Every question is logged with its sources, tokens and cost.

## Highlights

| Area | What's implemented |
|---|---|
| **Retrieval** | Hybrid search: pgvector HNSW (dense) + Postgres full-text (sparse), fused with Reciprocal Rank Fusion, then re-ranked, with a cut-off for "I couldn't find this" ([ADR 0005](docs/adr/0005-reranking-and-cut-off.md)) |
| **Permissions** | Company sign-in (OpenID Connect) or API keys; every document lists the groups that can read it, enforced inside the search query ([ADR 0004](docs/adr/0004-document-permissions.md)) |
| **Conversation** | Follow-up questions are completed from the history before searching |
| **Web page** | Ask, open the cited passage, upload, history, readers; for admins cost, feedback and activity |
| **File types** | PDF, scanned PDF (OCR), Word, Excel, PowerPoint, HTML, CSV, Markdown, text; sources name the page, slide or sheet |
| **Sync** | SharePoint, Google Drive and Confluence ([docs/SYNC.md](docs/SYNC.md)) |
| **Accountability** | Audit log, thumbs up/down, cost per user, monthly budget per company |
| **Generation** | Claude (`claude-opus-5-5`) with adaptive thinking, prompt caching, mandatory citations, SSE token streaming, server-side refusal fallback |
| **Ingestion** | Async pipeline on Redis Streams consumer groups: at-least-once delivery, crash recovery (`XAUTOCLAIM`), retries, dead-letter queue, idempotent content-addressed uploads |
| **Versioning** | An updated file replaces the old one in search only once it is ready; history is kept ([ADR 0003](docs/adr/0003-document-versions.md)) |
| **Multi-tenancy** | Tenant resolved from the sign-in token or API key, tenant-scoped storage, Postgres Row-Level Security policies (defined, not yet active), per-tenant rate limits and caches |
| **Performance** | Redis answer cache with O(1) versioned invalidation; parallel dense+sparse search; stateless horizontally-scalable API |
| **Safety** | Prompt-injection guardrails, XML-escaped untrusted context, personal data masked in logs (and optionally in documents), upload size/type limits |
| **Operability** | Prometheus metrics, OpenTelemetry traces (Jaeger), structured JSON logs with request IDs, liveness/readiness probes |
| **Quality** | Offline eval harness: 71 questions, including unanswerable, follow-up and confidential ones, wired into CI as a regression gate |
| **Delivery** | Multi-stage non-root Docker image, docker-compose full stack, Kubernetes manifests with HPA + PDB, GitHub Actions CI |

## Architecture

```mermaid
flowchart LR
    C[Client] --> LB[Load balancer] --> API[FastAPI replicas]
    API --> R[(Redis: cache, rate limit, queue)]
    API --> PG[(Postgres + pgvector)]
    API --> CL[Claude API]
    R --> W[Ingest workers] --> PG
    W --> EM[Embeddings API]
```

Full design, sequence diagrams, capacity estimates and failure modes:
**[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)** · Decisions: [docs/adr](docs/adr)

## High-level design

### Main parts

| Part | What it is responsible for | Code |
|---|---|---|
| **Employee** | Asks questions and uploads files. |  |
| **Sync** | Copies new and changed files in, and removes deleted ones. | [`SyncEngine`](app/sync/engine.py) |
| **HTTP API** | Checks the caller's role and limits. | [`get_principal`](app/api.py) |
| **Sign-in** | Finds the company, the user and their groups. | [`Authenticator`](app/auth.py) |
| **Query service** | Checks, searches, writes and records the answer. | [`QueryService`](app/answering.py) |
| **Ingestion service** | Decides if a file is new, the same or a new version. | [`IngestionService`](app/services.py) |
| **Worker** | Reads, splits and stores documents. | [`run_worker`](app/worker.py) |
| **Claude** | Uses only the passages it is given. | [`ClaudeGenerator`](app/llm.py) |
| **Hybrid search** | Merges two searches and drops weak results. | [`HybridRetriever`](app/retrieval.py) |
| **Re-ranker** | Scores each passage against the question. | [`VoyageReranker`](app/rerank.py) |
| **Document store** | Keeps passages, always filtered by company and group. | [`PostgresStore`](app/store/postgres.py) |

### Layers

| Layer | Purpose | Where |
|---|---|---|
| Entry points | Web service, web page and background worker | [`main.py`](app/main.py) [`api.py`](app/api.py) [`web.py`](app/web.py) [`static`](app/static) [`worker.py`](app/worker.py) |
| Who may do what | Sign-in, roles and document readers | [`app/auth.py`](app/auth.py), [`app/access.py`](app/access.py) |
| Uploading | Taking files, versions and copying from other systems | [`app/services.py`](app/services.py), [`app/versioning.py`](app/versioning.py), [`app/sync`](app/sync) |
| Answering | Questions, safety checks and activity records | [`app/answering.py`](app/answering.py), [`app/guardrails.py`](app/guardrails.py), [`app/activity.py`](app/activity.py) |
| Search and answer | Finding passages and writing the reply | [`retrieval.py`](app/retrieval.py) [`rerank.py`](app/rerank.py) [`embeddings.py`](app/embeddings.py) [`llm.py`](app/llm.py) |
| Reading documents | Text extraction, OCR and splitting | [`app/ingestion`](app/ingestion) |
| Storage and messaging | Documents, activity, cache, limits and queue | [`app/store`](app/store), [`app/infra.py`](app/infra.py) |
| Shared basics | Data shapes, settings and wiring | [`domain.py`](app/domain.py) [`config.py`](app/config.py) [`container.py`](app/container.py) [`observability.py`](app/observability.py) |
| Evaluation | Measures search and answer quality | [`evals`](evals) |

## Low-level design

### Step by step: uploading a document

1. The caller is identified and must be an editor or admin. [`get_editor`](app/api.py)
2. submit() makes a fingerprint of the content. [`IngestionService.submit`](app/services.py)
3. The rules decide: the same file, a new document or the next version. [`plan_upload`](app/versioning.py)
4. A job is put on the queue and the user gets a quick reply. [`RedisStreamQueue.enqueue`](app/infra.py)
5. The worker reads the text, page by page. Scanned pages go through OCR. [`parse`](app/ingestion/parsers.py)
6. The text is split, and each piece remembers its page, slide or sheet. [`chunk_sections`](app/ingestion/chunker.py)
7. Each passage is turned into numbers. [`VoyageEmbedder.embed_documents`](app/embeddings.py)
8. Old and new versions are swapped in one step. [`PostgresStore.publish`](app/store/postgres.py)
9. Older saved answers are made invalid. [`bump_corpus_version`](app/services.py)

### Step by step: asking a question

1. The person's company, role and groups are found. [`Authenticator.authenticate`](app/auth.py)
2. Obvious tricks are refused, and the monthly budget is checked. [`QueryService.prepare`](app/answering.py)
3. A follow-up such as "and in the UK?" is turned into a full question. [`ClaudeGenerator.rewrite`](app/llm.py)
4. A saved answer is used if someone with the same groups asked it. [`QueryService._cache_key`](app/answering.py)
5. Two searches run at the same time, only over readable documents. [`HybridRetriever.retrieve`](app/retrieval.py)
6. The two lists are merged into one ranking. [`reciprocal_rank_fusion`](app/retrieval.py)
7. A re-ranker scores the results, and weak ones are dropped. [`HybridRetriever._rerank`](app/retrieval.py)
8. Claude writes from the passages and marks each source. [`ClaudeGenerator.stream`](app/llm.py)
9. The question, sources and cost are recorded. [`ActivityService.save_query`](app/activity.py)

### Step by step: copying files from SharePoint, Drive or Confluence

1. A settings file lists the sources, and one command starts the copy. [`sync_all`](app/sync/__main__.py)
2. The connector signs in and lists the files. [`SharePoint.list_files`](app/sync/connectors.py)
3. Each new or changed file goes through the normal upload. [`SyncEngine._sync_file`](app/sync/engine.py)
4. Files that were removed at the source are removed here too. [`SyncEngine._apply_deletions`](app/sync/engine.py)

### Data model

| Table | Holds | Important rules |
|---|---|---|
| `documents` | One row per version: `family_id`, `version`, `is_current`, `status`, `content_hash`, `allowed_groups` | Unique `(tenant_id, family_id, version)`; a partial unique index allows only one current version per family |
| `chunks` | Text, `embedding vector(n)`, generated `tsv` column | HNSW index (cosine, `m=16`, `ef_construction=64`) on current chunks; GIN index on `tsv` |
| `query_log` | Question, answer, documents used, tokens, cost, feedback | Feeds usage reports and the monthly budget |
| `audit_events` | Who did what to which document | Read by admins through `/v1/audit` |
| `sync_items` | Which outside file became which document, and its last revision | Key `(tenant_id, source, external_id)` |

### Life of a document version

```mermaid
stateDiagram-v2
    [*] --> queued: upload accepted
    queued --> processing: worker takes the job
    processing --> ready: text split, embedded, published
    processing --> queued: temporary error, up to 3 attempts
    processing --> failed: unreadable file, or attempts used up
    failed --> queued: same file uploaded again
    ready --> [*]: replaced or deleted
```

The switch to a new version happens in one database step, only when the new version is `ready`. Until then the old one keeps answering. A failed job also goes to a dead-letter queue, so it can be inspected.

### What an upload means

`plan_upload()` looks at the documents the caller can read and decides:

| Situation | Result |
|---|---|
| Same content as the newest version | `DUPLICATE`: nothing is stored again |
| Same content and name as a failed upload | `RETRY`: it goes back on the queue |
| Known filename, new content | Next version of that document, with the same readers |
| Name matches several documents | Refused with `409`, listing the candidates |
| Anything else | A new document |

Going back to earlier content counts as a real change, so it becomes a new version.

### Search and ranking

- **Splitting:** about 400 tokens per piece with 60 tokens of overlap, cut at headings, then paragraphs, then sentences. Each piece keeps its page, slide or sheet.
- **Merging:** Reciprocal Rank Fusion. Each list adds `1 / (60 + rank)` to a passage's score, so the two kinds of score never have to be compared directly.
- **Funnel:** 30 candidates per search, re-ranked, then the best 6 go to the model.
- **Re-ranker outage:** the merged order is used and a metric is raised. Answers get a little worse; they do not stop.

### Answer cache

The key is `tenant + corpus version + hash(question, top_k, model, reader's groups)`. The groups are part of the key, so two people with different access never share an answer. Any change to the documents raises the corpus version, which makes every older entry unreachable in one step.

## Design decisions

| Decision | Why |
|---|---|
| Two kinds of search | Meaning finds "holiday" for "annual leave"; keywords find exact codes |
| A second scoring with a cut-off | When nothing fits well, it says so instead of guessing |
| Readers are checked inside the search | A private passage never reaches the model, so it cannot leak |
| Swap versions only when ready | The old text keeps answering while the new file is read |
| Saved answers depend on groups | Nobody receives an answer built from documents they cannot open |
| One database for everything | Fewer systems to run and keep in step |

## Quick start

### 1. Offline, in-memory (no Docker, no API keys)

```bash
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
pytest -q                     # full test suite in seconds
python -m evals.run_eval      # retrieval quality report
uvicorn app.main:app --reload # http://localhost:8000/docs
```

### 2. Full stack with Docker

```bash
cp .env.example .env          # set RAG_LLM_PROVIDER=claude and ANTHROPIC_API_KEY for real answers
docker compose up --build
```

| URL | What |
|---|---|
| http://localhost:8000 | Web page: sign in with the access key `dev-key` |
| http://localhost:8000/docs | Interactive API docs (OpenAPI) |
| http://localhost:16686 | Jaeger traces |
| http://localhost:9090 | Prometheus |

### 3. Try it

```bash
# Upload a document (tenant is derived from the API key)
curl -H "X-API-Key: dev-key" -F "file=@data/sample/employee_handbook.md" \
     http://localhost:8000/v1/documents

# Changed the file? Upload it again under the same name: it becomes version 2.

# Ask a question
curl -H "X-API-Key: dev-key" -H "Content-Type: application/json" \
     -d '{"question": "How many days of annual leave do I get?"}' \
     http://localhost:8000/v1/query

# Stream the answer (Server-Sent Events)
curl -N -H "X-API-Key: dev-key" -H "Content-Type: application/json" \
     -d '{"question": "What does error PAY-5021 mean?", "stream": true}' \
     http://localhost:8000/v1/query
```

## API

| Method | Path | Description |
|---|---|---|
| `POST` | `/v1/documents` | Upload a file (`.pdf .docx .xlsx .pptx .html .md .txt .csv .json`). Editors and admins only. Returns `202` + document id; `200` if duplicate. A known filename with new content becomes its next version. Optional form fields: `replaces` (id, for a renamed file) or `new_document=true`, and `allowed_groups` (comma-separated); `409` if the name matches several documents |
| `GET` | `/v1/documents` | List the tenant's documents and their status, without replaced versions |
| `GET` | `/v1/documents/{id}` | Document status (`queued → processing → ready / failed`) |
| `GET` | `/v1/documents/{id}/versions` | The document's history, newest first |
| `GET` | `/v1/documents/{id}/text` | The text of one version, including replaced ones |
| `DELETE` | `/v1/documents/{id}` | Current version: delete the document and its whole history. Any other version: delete only that one. Invalidates cached answers |
| `PUT` | `/v1/documents/{id}/access` | Admins: change who can read it, all versions included |
| `POST` | `/v1/query` | `{question, history?, top_k?, stream?}` → answer + citations (JSON or SSE). `429` when over budget |
| `POST` | `/v1/queries/{id}/feedback` | `{helpful, comment?}` for an answer you received |
| `GET` | `/v1/me` | Who you are and what you may do |
| `GET` | `/v1/usage` `/v1/queries` `/v1/audit` | Admins: cost this month, questions (`?helpful=false`), activity |
| `GET` | `/healthz` `/readyz` `/metrics` | Liveness, readiness (checks DB/Redis), Prometheus metrics |

## Project layout

```
app/
  api.py            HTTP routes, roles, rate limiting
  web.py, static/   The web page
  auth.py           API keys and company sign-in
  access.py         Who may see what
  services.py       Ingestion: upload, index, delete
  answering.py      Questions: guardrails, follow-ups, cache, budget, answer
  activity.py       Audit log, question log, cost
  rerank.py         Second scoring of search results
  sync/             SharePoint, Google Drive, Confluence
  versioning.py     Rules for matching an upload to a document
  retrieval.py      Hybrid search + Reciprocal Rank Fusion
  llm.py            Claude streaming generator, grounded prompt
  embeddings.py     Voyage AI + offline hashing embedder
  store/            Storage port + Postgres/pgvector and in-memory adapters
  infra.py          Cache, token-bucket rate limiter, Redis Streams queue
  ingestion/        Parsers, OCR + structure-aware chunker
  worker.py         Ingestion worker process
  guardrails.py     Prompt-injection + PII checks
  observability.py  Metrics, logging, tracing
  container.py      Dependency injection / composition root
migrations/         SQL schema: HNSW + GIN indexes, Row-Level Security
evals/              Labelled dataset + evaluation harness
tests/              Unit, API and integration tests
deploy/             Kubernetes manifests, Prometheus config
docs/               Architecture, ADRs, interview guide
```

## Configuration

All settings are environment variables prefixed `RAG_` (see `app/config.py` and
`.env.example`). Key ones: `RAG_LLM_PROVIDER` (`claude`/`fake`),
`RAG_EMBEDDING_PROVIDER` (`voyage`/`hashing`), `RAG_VECTOR_BACKEND`
(`postgres`/`memory`), `RAG_CLAUDE_EFFORT` (`low`…`max`), `RAG_MIN_RELEVANCE`,
`RAG_MONTHLY_BUDGET_USD`, `RAG_PII_REDACTION` (`off`/`logs`/`all`). Sign-in: [docs/SIGN_IN.md](docs/SIGN_IN.md).

<details>
<summary>All 51 settings with their defaults</summary>

From [`app/config.py`](app/config.py):

| Environment variable | Default | Notes |
|---|---|---|
| `RAG_ENV` | `dev` |  |
| `RAG_SERVICE_NAME` | `enterprise-rag-platform` |  |
| `RAG_VECTOR_BACKEND` | `memory` |  |
| `RAG_CACHE_BACKEND` | `memory` |  |
| `RAG_QUEUE_BACKEND` | `memory` |  |
| `RAG_DATABASE_URL` | `postgresql://rag:rag@localhost:5432/rag` |  |
| `RAG_REDIS_URL` | `redis://localhost:6379/0` |  |
| `RAG_EMBEDDING_PROVIDER` | `hashing` |  |
| `RAG_EMBEDDING_DIM` | `1024` |  |
| `RAG_VOYAGE_API_KEY` | `None` |  |
| `RAG_VOYAGE_MODEL` | `voyage-3.5` |  |
| `RAG_LLM_PROVIDER` | `fake` |  |
| `RAG_CLAUDE_MODEL` | `claude-opus-5-5` |  |
| `RAG_CLAUDE_EFFORT` | `medium` |  |
| `RAG_CLAUDE_MAX_TOKENS` | `16000` |  |
| `RAG_CHUNK_SIZE_TOKENS` | `400` |  |
| `RAG_CHUNK_OVERLAP_TOKENS` | `60` |  |
| `RAG_RETRIEVAL_TOP_K` | `6` |  |
| `RAG_RETRIEVAL_CANDIDATES` | `30` |  |
| `RAG_RRF_K` | `60` |  |
| `RAG_RERANKER` | `auto` |  |
| `RAG_VOYAGE_RERANK_MODEL` | `rerank-2.5` |  |
| `RAG_MIN_RELEVANCE` | `None` |  |
| `RAG_OCR_PROVIDER` | `none` | the Docker image includes tesseract |
| `RAG_OCR_LANGUAGES` | `eng` |  |
| `RAG_OCR_MAX_PAGES` | `300` |  |
| `RAG_PII_REDACTION` | `logs` |  |
| `RAG_ANSWER_CACHE_TTL_SECONDS` | `3600` |  |
| `RAG_RATE_LIMIT_PER_MINUTE` | `60` |  |
| `RAG_MAX_UPLOAD_MB` | `20` |  |
| `RAG_API_KEYS` | `dev-key:acme,dev-key-2:globex` |  |
| `RAG_OIDC_ISSUER` | `None` |  |
| `RAG_OIDC_AUDIENCE` | empty | usually the client id |
| `RAG_OIDC_CLIENT_ID` | empty | set it to show a sign-in button on the web page |
| `RAG_OIDC_JWKS_URL` | `None` | found through the issuer when unset |
| `RAG_OIDC_TENANTS` | empty | comma-separated "claim value:tenant" |
| `RAG_OIDC_TENANT_CLAIM` | `tid` |  |
| `RAG_OIDC_GROUPS_CLAIM` | `groups` |  |
| `RAG_OIDC_USER_CLAIM` | `preferred_username` |  |
| `RAG_ADMIN_GROUPS` | `rag-admins` | read everything, manage access, see activity |
| `RAG_EDITOR_GROUPS` | `rag-editors` | upload, update and delete what they can read |
| `RAG_PRICE_INPUT` | `4.0` |  |
| `RAG_PRICE_OUTPUT` | `20.0` |  |
| `RAG_PRICE_CACHE_READ` | `0.2` |  |
| `RAG_PRICE_CACHE_WRITE` | `5.0` |  |
| `RAG_MONTHLY_BUDGET_USD` | `0.0` | per company; 0 means no limit |
| `RAG_TENANT_BUDGETS` | empty | comma-separated "tenant:usd", overrides the line above |
| `RAG_ACTIVITY_RETENTION_DAYS` | `365` |  |
| `RAG_SOURCES_FILE` | `None` |  |
| `RAG_OTEL_ENABLED` | `False` |  |
| `RAG_OTEL_ENDPOINT` | `http://localhost:4317` |  |

</details>

## Built with

Python 3.12 · FastAPI · Anthropic Claude API · PostgreSQL 17 + pgvector · Redis 7
(Streams, Lua) · Voyage AI embeddings · OpenTelemetry · Prometheus · Docker ·
Kubernetes · GitHub Actions.

Design decisions are documented in `docs/`.

## Run in a dev container

Needs Docker Desktop and VS Code with the **Dev Containers** extension (or the `devcontainer` CLI).
Open the repo and choose **Reopen in Container**. It installs the dependencies and starts Postgres + pgvector and Redis next to it, reachable on `localhost`, so the commands below work as-is:

```bash
pytest -q   # includes the integration tests against the real services
```

Ports forwarded to your machine: 8000. The same setup is built and tested in CI (`.github/workflows/devcontainer.yml`).

## Known limits

- Database row-level security rules are written but not switched on yet. Separation relies on every query filtering by company.
- Sign-in, SharePoint, Drive, Confluence and the Voyage re-ranker were tested against simulated services, not the real ones.
- Sync does not copy permissions. Readers are set for each source.
- The offline embedder and re-ranker compare words, not deep meaning. They are for tests and demos.
- The trick-question check catches common patterns only.

## Glossary

| Word | Meaning |
|---|---|
| **RAG** | Find relevant text first, then let the model answer from it |
| **Chunk** | A small piece of a document |
| **Embedding** | Numbers that represent the meaning of a text |
| **Tenant** | One company using the service |
| **Re-ranker** | A second, more careful scoring of the search results |
| **OCR** | Reading text from a picture of a page |
| **OpenID Connect** | A standard way to sign in with a company account |
| **Dead-letter queue** | Where jobs go after failing too many times |

## License

MIT
