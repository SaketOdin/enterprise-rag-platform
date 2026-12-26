"""Structured logging, Prometheus metrics and optional OpenTelemetry tracing."""

from __future__ import annotations

import logging

import structlog
from prometheus_client import Counter, Histogram

REQUESTS = Counter("rag_http_requests_total", "HTTP requests", ["route", "method", "status"])
REQUEST_LATENCY = Histogram(
    "rag_http_request_seconds", "HTTP request latency", ["route"],
    buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10, 30),
)
RETRIEVAL_LATENCY = Histogram("rag_retrieval_seconds", "Hybrid retrieval latency")
GENERATION_LATENCY = Histogram(
    "rag_generation_seconds", "LLM generation latency", buckets=(0.5, 1, 2, 5, 10, 20, 60)
)
CACHE_EVENTS = Counter("rag_answer_cache_total", "Answer cache lookups", ["result"])
INGEST_EVENTS = Counter("rag_ingest_jobs_total", "Ingestion jobs", ["result"])
CHUNKS_INDEXED = Counter("rag_chunks_indexed_total", "Chunks written to the index")
RERANK_FAILURES = Counter("rag_rerank_failures_total", "Reranker calls that failed (search order was used)")
LLM_TOKENS = Counter("rag_llm_tokens_total", "Tokens sent to and received from the LLM", ["kind"])
LLM_COST = Counter("rag_llm_cost_usd_total", "Estimated LLM cost in USD")
RATE_LIMITED = Counter("rag_rate_limited_total", "Requests rejected by rate limiter")


def configure_logging(env: str) -> None:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    renderer = (
        structlog.processors.JSONRenderer()
        if env == "prod"
        else structlog.dev.ConsoleRenderer(colors=False)
    )
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso"),
            renderer,
        ]
    )


def configure_tracing(app, service_name: str, endpoint: str) -> None:
    """Export traces over OTLP (e.g. to Jaeger/Tempo). Requires the `otel` extra."""
    from opentelemetry import trace
    from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint)))
    trace.set_tracer_provider(provider)
    FastAPIInstrumentor.instrument_app(app)
