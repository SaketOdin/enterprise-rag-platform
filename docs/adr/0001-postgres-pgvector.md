# ADR 0001: Use PostgreSQL + pgvector as the vector store

**Status:** Accepted

## Context
We need ANN vector search, full-text search, document metadata, transactional
re-indexing and strict tenant isolation.

## Options
1. Dedicated vector DB (Pinecone / Qdrant / Milvus) + Postgres for metadata.
2. Elasticsearch/OpenSearch (BM25 + kNN).
3. PostgreSQL + pgvector (HNSW) + built-in full-text search.

## Decision
Option 3.

## Consequences
* (+) One system to operate, back up and secure; ACID re-indexing; Row-Level Security.
* (+) Hybrid search in one database, one network hop.
* (−) Single-node vector scale limit (~tens of millions of vectors before tuning
  partitioning/quantisation).
* Mitigation: storage behind the `Store` interface; swapping in a dedicated engine is a
  new adapter.
