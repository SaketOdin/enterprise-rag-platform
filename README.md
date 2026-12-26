# Enterprise RAG Platform

A multi-tenant, production-style **Retrieval-Augmented Generation** service: companies
upload their documents, employees ask questions in plain English and get **streamed,
cited answers** grounded in those documents, powered by **Claude**.

Built to demonstrate AI engineering *and* backend system design: hybrid retrieval,
async ingestion pipelines, caching, rate limiting, multi-tenancy, observability, and
evaluation-driven quality gates.

![CI](https://github.com/SaketOdin/enterprise-rag-platform/actions/workflows/ci.yml/badge.svg)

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

## License

MIT
