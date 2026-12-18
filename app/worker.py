"""Ingestion worker. Run standalone (`python -m app.worker`) to scale ingestion
independently of the API, or in-process when using the in-memory queue."""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import socket

import structlog

from app.config import get_settings
from app.container import Container, build_container
from app.observability import configure_logging

log = structlog.get_logger()


async def run_worker(container: Container, stop: asyncio.Event, consumer: str | None = None) -> None:
    consumer = consumer or f"{socket.gethostname()}-{os.getpid()}"
    log.info("worker_started", consumer=consumer)
    while not stop.is_set():
        item = await container.queue.consume(consumer, block_ms=1000)
        if item is None:
            continue
        message_id, job = item
        try:
            await container.ingestion.process(job)
        except Exception as exc:  # noqa: BLE001 - worker must never die on one bad job
            await container.ingestion.handle_failure(job, exc)
        finally:
            # Ack after handling: success, retry (re-enqueued) and DLQ all
            # mean this delivery is finished.
            await container.queue.ack(message_id)
    log.info("worker_stopped", consumer=consumer)


async def main() -> None:
    settings = get_settings()
    configure_logging(settings.env)
    container = build_container(settings)
    await container.start()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):  # not supported on Windows
            loop.add_signal_handler(sig, stop.set)
    try:
        await run_worker(container, stop)
    finally:
        await container.close()


if __name__ == "__main__":
    asyncio.run(main())
