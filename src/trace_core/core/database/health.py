"""Single source for DB health snapshots shared by CLI status and TUI database tab."""

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import NamedTuple

from trace_core.core.database.session import DatabaseSessionManager
from trace_core.core.logging import get_logger

# PostgreSQL undefined_table / undefined_column; SQLite's own spelling.
_UNDEFINED_RELATION_SQLSTATE = {"42P01", "42703"}
# PostgreSQL says a relation/column "does not exist"; SQLite says "no such table"/"no such
# column". Anchored to those nouns: a bare "does not exist" also matches a missing
# database, role or function, which is not a schema-drift condition.
_MISSING_RELATION_RE = re.compile(
    r"\bno such (?:table|column)\b|\b(?:relation|table|column)\b[^\n]*\bdoes(?: not|n't) exist\b"
)


def is_missing_relation_error(exc: BaseException) -> bool:
    """True when a DBAPI error means the table or column does not exist.

    Single source for this decision. Two implementations existed — a thorough one in
    `audit/service.py` and a two-line subset in `core/operators.py` — and the subset is
    where the audit's `.pgcode` defect hid, so a missing operator store reported a raw
    ProgrammingError instead of the friendly message.
    """
    orig = getattr(exc, "orig", None)
    if getattr(orig, "sqlstate", None) in _UNDEFINED_RELATION_SQLSTATE:
        return True
    candidates = [str(exc).lower()]
    if orig is not None:
        args = getattr(orig, "args", ())
        candidates.extend(str(a).lower() for a in args if isinstance(a, str))
    return any(_MISSING_RELATION_RE.search(text) for text in candidates)


class AppliedMigration(NamedTuple):
    version: int
    name: str
    applied_at: datetime | None


class PendingMigration(NamedTuple):
    version: int
    name: str


@dataclass
class DbSnapshot:
    """Raw DB health data. Callers own rendering (CLI table vs TUI cards)."""

    healthy: bool
    message: str
    masked_url: str
    tables: list[str] = field(default_factory=list)
    applied: list[AppliedMigration] = field(default_factory=list)
    pending: list[PendingMigration] = field(default_factory=list)


def fetch_db_snapshot(mgr: DatabaseSessionManager | None = None) -> DbSnapshot:
    """Check connection + tables + migrations. Never raises on connection failure."""
    from trace_core.core.database.migrations import (
        get_applied_migrations,
        get_pending_migrations,
        get_table_names,
    )
    from trace_core.core.database.session import db_manager, sanitized_db_url
    from trace_core.core.settings import settings

    manager = mgr or db_manager
    try:
        healthy, message = manager.check_connection()
        tables = get_table_names(manager.engine) if healthy else []
        applied = (
            [
                AppliedMigration(m["version"], m["name"], m.get("applied_at"))
                for m in get_applied_migrations(manager.engine)
            ]
            if healthy
            else []
        )
        pending = [PendingMigration(*row) for row in get_pending_migrations(manager.engine)] if healthy else []
    except Exception as exc:
        get_logger().warning("database health snapshot failed", error=str(exc))
        healthy, message = False, "Database health check failed. Check the database service and TRACE_DATABASE_URL."
        tables, applied, pending = [], [], []
    # Display the database actually checked: injected managers (TUI, tests)
    # point elsewhere, and the global URL would mislead.
    url = getattr(manager, "url", None) or settings.database_url
    masked = sanitized_db_url(url)
    if not healthy:
        return DbSnapshot(healthy=False, message=message, masked_url=masked)
    return DbSnapshot(
        healthy=True,
        message=message,
        masked_url=masked,
        tables=tables,
        applied=applied,
        pending=pending,
    )


def migration_entries(applied: list[AppliedMigration], pending: list[PendingMigration]) -> list[tuple]:
    """Sorted (version, name, status, applied_at) rows shared by CLI and TUI tables."""
    applied_by_ver = {m.version: m for m in applied}
    pending_by_ver = {m.version: m.name for m in pending}
    entries = []
    for version in sorted(set(applied_by_ver) | set(pending_by_ver)):
        if version in applied_by_ver:
            m = applied_by_ver[version]
            entries.append((version, m.name, "Applied", m.applied_at))
        else:
            entries.append((version, pending_by_ver[version], "Pending", None))
    return entries
