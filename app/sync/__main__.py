"""Run once (from cron or a Kubernetes CronJob) or keep running:

    python -m app.sync
    python -m app.sync --every 900
    python -m app.sync --only handbook --confirm-deletes
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

import httpx
import structlog

from app.config import get_settings
from app.container import Container, build_container
from app.observability import configure_logging
from app.sync.connectors import SourcesFile, build_connector
from app.sync.engine import SyncEngine

log = structlog.get_logger()


async def sync_all(container: Container, config: SourcesFile, only: str | None, confirm: bool) -> bool:
    """One source failing doesn't stop the others. True if everything went well."""
    ok = True
    max_bytes = container.settings.max_upload_mb * 1024 * 1024
    async with httpx.AsyncClient(timeout=60) as client:
        for source in config.sources:
            if only and source.name != only:
                continue
            try:
                report = await SyncEngine(container, confirm).run(
                    source.tenant, source.name, source.allowed_groups,
                    build_connector(source, client, max_bytes),
                )
                ok &= not (report.failed or report.deletions_held)
            except Exception as exc:
                ok = False
                log.error("sync_failed", source=source.name, error=repr(exc)[:300])
    return ok


async def _run(config: SourcesFile, every: int, only: str | None, confirm: bool) -> bool:
    container = build_container(get_settings())
    await container.start()
    try:
        while True:
            ok = await sync_all(container, config, only, confirm)
            if not every:
                return ok
            await asyncio.sleep(every)
    finally:
        await container.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Sync documents from outside sources")
    parser.add_argument("--every", type=int, default=0, metavar="SECONDS", help="keep running")
    parser.add_argument("--only", metavar="NAME", help="just this source")
    parser.add_argument(
        "--confirm-deletes", action="store_true",
        help="delete documents even when more than half of a source is gone",
    )
    args = parser.parse_args()
    settings = get_settings()
    configure_logging(settings.env)
    if not settings.sources_file:
        sys.exit("Set RAG_SOURCES_FILE, see docs/SYNC.md")
    if "memory" in (settings.vector_backend, settings.queue_backend, settings.cache_backend):
        sys.exit("Sync needs Postgres and Redis: with the in-memory set-up nothing would be kept")
    config = SourcesFile.model_validate_json(Path(settings.sources_file).read_text(encoding="utf-8"))
    if args.only and args.only not in {s.name for s in config.sources}:
        sys.exit(f"No source is called {args.only}")
    ok = asyncio.run(_run(config, args.every, args.only, args.confirm_deletes))
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
