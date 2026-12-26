"""Who may see what.

Every document lists the groups that may read it. ``everyone`` means the whole company
(tenant), never other companies. Admins see every document of their company.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field

from app.domain import Document

EVERYONE = "everyone"

# Groups a caller can read as, or None for no restriction (admins and internal jobs).
Access = frozenset[str] | None
UNRESTRICTED: Access = None


class AccessMismatchError(ValueError):
    """An upload asked for other groups than its existing document has."""


@dataclass(frozen=True)
class Principal:
    """The authenticated caller. Everything here comes from the key or token, never the request."""

    tenant_id: str
    user_id: str
    groups: frozenset[str] = field(default_factory=frozenset)
    is_admin: bool = False
    is_editor: bool = False

    @property
    def access(self) -> Access:
        return UNRESTRICTED if self.is_admin else self.groups | {EVERYONE}

    @property
    def can_edit(self) -> bool:
        return self.is_admin or self.is_editor

    def may_share_with(self, groups: Iterable[str]) -> bool:
        """Editors can share with groups they belong to; admins with any."""
        return self.is_admin or set(groups) <= self.groups | {EVERYONE}


def normalize_groups(groups: Iterable[str]) -> list[str]:
    cleaned = {g.strip() for g in groups if g.strip()}
    return [EVERYONE] if EVERYONE in cleaned else sorted(cleaned)


def can_read(doc: Document, access: Access) -> bool:
    return access is None or not access.isdisjoint(doc.allowed_groups)
