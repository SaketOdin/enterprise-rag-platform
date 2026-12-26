"""Which document does an upload belong to? Pure rules, shared by every ``Store``.

A *family* is one logical document; each changed upload adds a version to it. Exactly one
version per family is ``is_current``, and only that one is searchable.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from enum import StrEnum

from app.domain import Document, DocumentStatus


class UploadAction(StrEnum):
    CREATE = "create"
    RETRY = "retry"  # the same file failed before: process the same row again
    DUPLICATE = "duplicate"


@dataclass(frozen=True)
class UploadPlan:
    action: UploadAction
    document: Document


class AmbiguousFilenameError(ValueError):
    """Several documents share this filename, so we can't know which one to replace."""

    def __init__(self, filename: str, document_ids: list[str]) -> None:
        super().__init__(
            f"Several documents are named {filename!r}. Set 'replaces' to one of these ids, "
            f"or 'new_document' to add another: {', '.join(document_ids)}"
        )
        self.document_ids = document_ids


def plan_upload(
    related: list[Document],
    tenant_id: str,
    filename: str,
    content_hash: str,
    replaces: str | None = None,
    new_document: bool = False,
) -> UploadPlan:
    """Decide what an upload means.

    ``related`` holds every version of each family that has a version with this filename, this
    content hash or the id ``replaces``. The caller must hold a lock that keeps it up to date.
    """
    families: dict[str, list[Document]] = defaultdict(list)
    for doc in sorted(related, key=lambda d: d.version):
        families[doc.family_id].append(doc)

    if replaces:
        targets = [f for f, docs in families.items() if any(d.id == replaces for d in docs)]
        if not targets:
            raise LookupError(f"document {replaces} not found")
    elif new_document:
        targets = []
    else:
        targets = [f for f, docs in families.items() if any(d.filename == filename for d in docs)]

    # Without a target, the same content under any name is still the same document.
    scope = [families[f] for f in targets] or list(families.values())
    for docs in scope:
        # Compare with the newest upload, not with old versions: going back to earlier
        # content is a real change and must become a new version.
        newest = next((d for d in reversed(docs) if d.status is not DocumentStatus.FAILED), None)
        if newest and newest.content_hash == content_hash:
            return UploadPlan(UploadAction.DUPLICATE, newest)
    for docs in scope:
        last = docs[-1]
        if (
            last.status is DocumentStatus.FAILED
            and last.content_hash == content_hash
            and last.filename == filename
        ):
            retry = last.model_copy(update={"status": DocumentStatus.QUEUED, "error": None})
            return UploadPlan(UploadAction.RETRY, retry)

    if len(targets) > 1:
        raise AmbiguousFilenameError(filename, [families[f][-1].id for f in targets])
    doc = Document(tenant_id=tenant_id, filename=filename, content_hash=content_hash)
    if targets:
        doc.family_id = targets[0]
        doc.version = families[targets[0]][-1].version + 1
    return UploadPlan(UploadAction.CREATE, doc)
