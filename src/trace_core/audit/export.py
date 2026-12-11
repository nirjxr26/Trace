"""Audit ledger bundle producer."""

from collections.abc import Iterable
from typing import Any

from sqlalchemy import Select, select
from sqlalchemy.orm import Session

from trace_core.audit.models import AuditEventModel
from trace_core.audit.repository import _common_fields
from trace_core.bundles.registry import RecordSpec, register_producer, register_record
from trace_core.bundles.selection import BundleQuery
from trace_core.cases.domain import normalize_number
from trace_core.core.canonical import canonical_ts, coerce_utc_required

KIND = "audit_event"


def _parse(payload: dict[str, Any]) -> dict[str, Any]:
    return payload


def _statement(query: BundleQuery) -> Select[tuple[AuditEventModel]]:
    stmt = select(AuditEventModel)
    if query.case_number:
        stmt = stmt.where(AuditEventModel.subject_case_number == normalize_number(query.case_number))
    if query.action:
        stmt = stmt.where(AuditEventModel.action == query.action)
    if query.actor:
        stmt = stmt.where(AuditEventModel.actor == query.actor)
    if query.device_serial:
        stmt = stmt.where(AuditEventModel.subject_device_serial == query.device_serial)
    if query.since is not None:
        stmt = stmt.where(AuditEventModel.ts >= query.since)
    if query.until is not None:
        stmt = stmt.where(AuditEventModel.ts <= query.until)
    if query.from_seq is not None:
        stmt = stmt.where(AuditEventModel.seq >= query.from_seq)
    if query.to_seq is not None:
        stmt = stmt.where(AuditEventModel.seq <= query.to_seq)
    return stmt.order_by(AuditEventModel.seq.asc())


def produce_audit_events(session: Session, query: BundleQuery) -> Iterable[dict[str, Any]]:
    for row in session.scalars(_statement(query)).yield_per(500):
        yield _common_fields(
            row,
            ts=canonical_ts(coerce_utc_required(row.ts)),
            action=row.action,
            subject_case_id=str(row.subject_case_id) if row.subject_case_id else None,
        )


register_record(RecordSpec(kind=KIND, version=1, parse=_parse))
register_producer(KIND, produce_audit_events)
