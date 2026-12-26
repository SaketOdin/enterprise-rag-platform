"""Makes our documents match an outside source: add, update and delete."""

from __future__ import annotations

from dataclasses import dataclass

import structlog

from app.access import UNRESTRICTED, Principal, normalize_groups
from app.container import Container
from app.domain import DocumentStatus, SyncItem
from app.ingestion.parsers import PARSERS, file_suffix
from app.sync.connectors import Connector, RemoteFile

log = structlog.get_logger()


@dataclass
class SyncReport:
    added: int = 0
    updated: int = 0
    unchanged: int = 0
    deleted: int = 0
    skipped: int = 0  # unsupported type or too large
    failed: int = 0
    deletions_held: int = 0  # looked like a mistake, see _apply_deletions


class SyncEngine:
    def __init__(self, container: Container, confirm_deletes: bool = False) -> None:
        self._c = container
        self._records = container.activity.store
        self._confirm_deletes = confirm_deletes

    async def run(
        self, tenant_id: str, name: str, allowed_groups: list[str], connector: Connector
    ) -> SyncReport:
        """Safe to repeat. A file that fails is tried again on the next run."""
        who = Principal(tenant_id, f"sync:{name}", is_admin=True)
        groups = normalize_groups(allowed_groups)
        report = SyncReport()
        known = {i.external_id: i for i in await self._records.sync_items(tenant_id, name)}
        files = {f.id: f for f in await connector.list_files()}
        for file in files.values():
            try:
                await self._sync_file(who, name, groups, connector, file, known.get(file.id), report)
            except Exception as exc:
                report.failed += 1
                log.warning("sync_file_failed", source=name, file=file.name, error=repr(exc)[:300])
        await self._apply_deletions(who, name, files, known, report)
        log.info("sync_done", source=name, tenant=tenant_id, **vars(report))
        return report

    async def _sync_file(
        self, who: Principal, source: str, groups: list[str], connector: Connector,
        file: RemoteFile, item: SyncItem | None, report: SyncReport,
    ) -> None:
        tenant, ingestion = who.tenant_id, self._c.ingestion
        # First, and even if the file itself can't be read: a stricter setting must take effect.
        # Compared with what was applied last, so an admin's change to one document is kept.
        if item and item.allowed_groups != groups:
            if await ingestion.set_access(tenant, item.document_id, groups):
                await self._c.activity.audit(who, "access_changed", item.document_id, after=groups)
            item = item.model_copy(update={"allowed_groups": groups})
            await self._records.save_sync_item(item)

        if file_suffix(file.name) not in PARSERS or file.size > self._c.settings.max_upload_mb * 1024 * 1024:
            report.skipped += 1
            return
        doc = None
        if item:
            doc = await self._c.store.get_document(tenant, item.document_id, UNRESTRICTED)
            # No document: someone deleted it here on purpose. It comes back only when it changes.
            failed = doc is not None and doc.status is DocumentStatus.FAILED
            if item.revision == file.revision and not failed:
                report.unchanged += 1
                return

        data = await connector.download(file)
        origin = f"{source}:{file.id}:"
        if doc:
            saved, same = await ingestion.submit(tenant, file.name, data, replaces=doc.id, origin=origin)
        else:
            saved, same = await ingestion.submit(
                tenant, file.name, data, new_document=True, allowed_groups=groups, origin=origin
            )
        await self._records.save_sync_item(SyncItem(
            tenant_id=tenant, source=source, external_id=file.id, revision=file.revision,
            document_id=saved.id, allowed_groups=groups,
        ))
        if same:  # only its name or date changed
            report.unchanged += 1
            return
        await self._c.activity.audit(
            who, "upload", saved.id, filename=file.name, version=saved.version, groups=saved.allowed_groups
        )
        if doc:
            report.updated += 1
        else:
            report.added += 1

    async def _apply_deletions(
        self, who: Principal, source: str, files: dict[str, RemoteFile], known: dict[str, SyncItem],
        report: SyncReport,
    ) -> None:
        """Delete what the source no longer has. When most files vanish at once it is more likely
        a lost permission or a moved folder, so then nothing is deleted without confirmation."""
        gone = [i for key, i in known.items() if key not in files]
        if len(gone) * 2 > len(known) and not self._confirm_deletes:
            report.deletions_held = len(gone)
            log.warning("sync_deletions_held", source=source, missing=len(gone), known=len(known))
            return
        for item in gone:
            # All versions: the newest one may not be the current one (it can have failed).
            deleted = False
            for version in await self._c.store.list_versions(who.tenant_id, item.document_id):
                deleted |= await self._c.ingestion.delete(who.tenant_id, version.id)
            await self._records.delete_sync_item(item)
            if deleted:
                report.deleted += 1
                await self._c.activity.audit(who, "delete", item.document_id)
