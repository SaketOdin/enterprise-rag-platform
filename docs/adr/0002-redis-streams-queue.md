# ADR 0002: Redis Streams for the ingestion queue

**Status:** Accepted

## Context
Ingestion must be asynchronous, retryable and horizontally scalable. We already run
Redis for caching and rate limiting.

## Options
1. Kafka — durable log, replay, very high throughput; heavy to operate.
2. RabbitMQ / SQS — mature queues; another system to run (or cloud lock-in).
3. Redis Streams with consumer groups.

## Decision
Option 3 for now.

## Consequences
* (+) No new infrastructure; consumer groups give at-least-once delivery, pending-entry
  tracking and `XAUTOCLAIM` for crashed consumers.
* (−) Retention bounded by memory (`MAXLEN`), weaker durability than Kafka.
* Revisit when: multiple independent consumers need replay (e.g. analytics, re-embed
  the whole corpus with a new model) → Kafka.
