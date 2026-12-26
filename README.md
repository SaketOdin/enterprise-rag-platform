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
| **Retrieval** | Hybrid search: pgvector HNSW (dense) + Postgres full-text (sparse), fused with Reciprocal Rank Fusion, de-duplicated |
| **Generation** | Claude (`claude-opus-5-5`) with adaptive thinking, prompt caching, mandatory citations, SSE token streaming, server-side refusal fallback |
| **Ingestion** | Async pipeline on Redis Streams consumer groups: at-least-once delivery, crash recovery (`XAUTOCLAIM`), retries, dead-letter queue, idempotent content-addressed uploads |
| **Versioning** | An updated file replaces the old one in search only once it is ready; history is kept ([ADR 0003](docs/adr/0003-document-versions.md)) |
| **Multi-tenancy** | Tenant resolved from API key, tenant-scoped storage, Postgres Row-Level Security policies (defined, not yet active), per-tenant rate limits and caches |
| **Performance** | Redis answer cache with O(1) versioned invalidation; parallel dense+sparse search; stateless horizontally-scalable API |
| **Safety** | Prompt-injection guardrails, XML-escaped untrusted context, PII redaction helper, upload size/type limits |
| **Operability** | Prometheus metrics, OpenTelemetry traces (Jaeger), structured JSON logs with request IDs, liveness/readiness probes |
| **Quality** | Offline eval harness (Hit@k, MRR, answer accuracy) wired into CI as a regression gate |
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
| `POST` | `/v1/documents` | Upload a file (`.pdf .md .txt .csv .json`). Returns `202` + document id; `200` if duplicate. A known filename with new content becomes its next version. Optional form fields: `replaces` (id, for a renamed file) or `new_document=true`; `409` if the name matches several documents |
| `GET` | `/v1/documents` | List the tenant's documents and their status, without replaced versions |
| `GET` | `/v1/documents/{id}` | Document status (`queued → processing → ready / failed`) |
| `GET` | `/v1/documents/{id}/versions` | The document's history, newest first |
| `GET` | `/v1/documents/{id}/text` | The text of one version, including replaced ones |
| `DELETE` | `/v1/documents/{id}` | Current version: delete the document and its whole history. Any other version: delete only that one. Invalidates cached answers |
| `POST` | `/v1/query` | `{question, top_k?, stream?}` → answer + citations (JSON or SSE) |
| `GET` | `/healthz` `/readyz` `/metrics` | Liveness, readiness (checks DB/Redis), Prometheus metrics |

## Project layout

```
app/
  api.py            HTTP routes, auth, rate limiting
  services.py       Use-cases: ingestion + query orchestration
  versioning.py     Rules for matching an upload to a document
  retrieval.py      Hybrid search + Reciprocal Rank Fusion
  llm.py            Claude streaming generator, grounded prompt
  embeddings.py     Voyage AI + offline hashing embedder
  store/            Storage port + Postgres/pgvector and in-memory adapters
  infra.py          Cache, token-bucket rate limiter, Redis Streams queue
  ingestion/        Parsers + structure-aware chunker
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
(`postgres`/`memory`), `RAG_CLAUDE_EFFORT` (`low`…`max`).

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
