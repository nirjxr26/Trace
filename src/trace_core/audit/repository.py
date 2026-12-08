"""Audit repository: serialized global chain append, list, and streaming helpers."""

import re
from typing import Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from trace_core.audit.domain import GENESIS_CHAIN, AuditAction, build_payload, chain_hash, payload_hash
from trace_core.audit.dto import AuditEventDto, AuditEventSummaryDto, AuditFilterDto
from trace_core.audit.events import SUBJECT_TYPES
from trace_core.audit.models import AuditChainStateModel, AuditEventModel
from trace_core.cases.domain import normalize_number
from trace_core.core.canonical import coerce_utc
from trace_core.core.database.repository import ilike_literal, paginate

_APPEND_ATTEMPTS = 3
_SEQ_SEARCH_RE = re.compile(r"^\d+$")
SUMMARY_COLUMNS = (
    AuditEventModel.seq,
    AuditEventModel.ts,
    AuditEventModel.action,
    AuditEventModel.actor,
    AuditEventModel.subject_case_number,
)


def _common_fields(m: AuditEventModel, *, ts: Any, action: Any, subject_case_id: Any) -> dict[str, Any]:
    """Single source for the 13 ledger keys the DTO and the export bundle share."""
    return {
        "seq": m.seq,
        "ts": ts,
        "action": action,
        "actor": m.actor,
        "subject_case_number": m.subject_case_number,
        "subject_case_id": subject_case_id,
        "subject_device_serial": m.subject_device_serial,
        "payload_json": m.payload_json,
        "payload_hash": m.payload_hash,
        "prev_chain": m.prev_chain,
        "chain_hash": m.chain_hash,
        "key_id": m.key_id,
        "signature": m.signature,
    }


def _base_fields(m: AuditEventModel) -> dict[str, Any]:
    return {
        **_common_fields(
            m,
            ts=coerce_utc(m.ts),  # type: ignore[arg-type]
            action=AuditAction(m.action),
            subject_case_id=m.subject_case_id,
        ),
        "subject_type": m.subject_type,
    }


def _model_to_dto(m: AuditEventModel) -> AuditEventDto:
    return AuditEventDto(**_base_fields(m))  # type: ignore[arg-type]


def get_by_seq(session: Session, seq: int) -> AuditEventDto | None:
    row = session.get(AuditEventModel, seq)
    return _model_to_dto(row) if row else None


class SqlAlchemyAuditRepository:
    def __init__(self, session: Session):
        self.session = session

    def _ensure_head_locked(self) -> AuditChainStateModel:
        # SELECT FOR UPDATE on head row; create genesis if missing
        # ponytail: SQLite has single writer, skip FOR UPDATE; PG uses it to serialize chain
        dialect = getattr(getattr(self.session, "bind", None), "dialect", None)
        dialect_name = getattr(dialect, "name", "") if dialect else ""
        stmt = select(AuditChainStateModel).where(AuditChainStateModel.id == 1)
        if dialect_name == "postgresql":
            stmt = stmt.with_for_update()
        head = self.session.scalar(stmt)
        if not head:
            head = AuditChainStateModel(id=1, last_seq=0, last_chain_hash=GENESIS_CHAIN)
            self.session.add(head)
            self.session.flush()
            if dialect_name == "postgresql":
                head = self.session.scalar(stmt) or head
        return head

    def append(
        self,
        action: AuditAction,
        actor: str,
        subject_case_number: str | None,
        subject_case_id: UUID | None,
        payload_details: dict[str, Any] | None = None,
        *,
        subject_type: str,
        subject_device_serial: str | None = None,
    ) -> AuditEventDto:
        """Append one event. Retries transient head/seq collisions on a savepoint.

        PostgreSQL serializes writers via the head lock; the retry exists for
        the genesis-head race and SQLite writers, which have no row lock. Each
        attempt rebuilds the payload (fresh timestamp), so attempts are
        self-consistent. The last error wins after exhausting attempts.
        """
        if subject_type not in SUBJECT_TYPES:
            raise ValueError(f"Unknown audit subject type: {subject_type!r}")
        errors: list[Exception] = []
        for _ in range(_APPEND_ATTEMPTS):
            try:
                with self.session.begin_nested():
                    return self._append_locked(
                        action,
                        actor,
                        subject_case_number,
                        subject_case_id,
                        payload_details,
                        subject_type,
                        subject_device_serial,
                    )
            except (IntegrityError, OperationalError) as e:
                errors.append(e)
        raise errors[-1]

    def _append_locked(
        self,
        action: AuditAction,
        actor: str,
        subject_case_number: str | None,
        subject_case_id: UUID | None,
        payload_details: dict[str, Any] | None,
        subject_type: str,
        subject_device_serial: str | None,
    ) -> AuditEventDto:
        from trace_core.audit.signing import sign_bytes
        from trace_core.core.canonical import canonical_json, canonical_json_str
        from trace_core.core.clock import now_utc

        ts_val = now_utc()
        details = dict(payload_details or {})
        payload = build_payload(action, subject_case_number, actor, details, ts_val, subject_device_serial)
        payload_json_str = canonical_json_str(payload)
        p_hash = payload_hash(payload)
        key_id, signature = sign_bytes(payload_json_str.encode("utf-8"))

        head = self._ensure_head_locked()
        prev = head.last_chain_hash
        seq = head.last_seq + 1
        c_hash = chain_hash(prev, p_hash, seq)
        tip_key_id, tip_signature = sign_bytes(canonical_json({"last_seq": seq, "last_chain": c_hash}))

        model = AuditEventModel(
            seq=seq,
            ts=ts_val,
            action=action.value,
            actor=actor,
            subject_type=subject_type,
            subject_case_number=subject_case_number,
            subject_case_id=subject_case_id,
            subject_device_serial=subject_device_serial,
            payload_json=payload_json_str,
            payload_hash=p_hash,
            prev_chain=prev,
            chain_hash=c_hash,
            key_id=key_id,
            signature=signature,
        )
        self.session.add(model)
        head.last_seq = seq
        head.last_chain_hash = c_hash
        head.tip_key_id = tip_key_id
        head.tip_signature = tip_signature
        self.session.flush()
        return _model_to_dto(model)

    def head(self) -> tuple[int, str]:
        """Ledger tip (seq, chain) in one indexed row. Single source for anchors + tail checks."""
        row = self.session.execute(
            select(AuditChainStateModel.last_seq, AuditChainStateModel.last_chain_hash).where(
                AuditChainStateModel.id == 1
            )
        ).one_or_none()
        if row is None:
            return 0, GENESIS_CHAIN
        return row.last_seq, row.last_chain_hash

    def _filtered(self, filt: AuditFilterDto):  # type: ignore[no-untyped-def]
        stmt = select(AuditEventModel)
        if filt.before_seq is not None:
            stmt = stmt.where(AuditEventModel.seq < filt.before_seq)
        if filt.after_seq is not None:
            stmt = stmt.where(AuditEventModel.seq > filt.after_seq)
        if filt.case_number:
            stmt = stmt.where(AuditEventModel.subject_case_number == normalize_number(filt.case_number))
        if filt.action:
            stmt = stmt.where(AuditEventModel.action == filt.action.value)
        if filt.actor:
            stmt = stmt.where(ilike_literal(AuditEventModel.actor, filt.actor.strip()))
        if filt.device_serial:
            stmt = stmt.where(AuditEventModel.subject_device_serial == filt.device_serial.strip())
        term = (filt.search or "").strip()
        if term:
            if _SEQ_SEARCH_RE.match(term):
                stmt = stmt.where(AuditEventModel.seq == int(term))
            else:
                stmt = stmt.where(
                    ilike_literal(AuditEventModel.subject_case_number, term)
                    | ilike_literal(AuditEventModel.subject_device_serial, term)
                    | ilike_literal(AuditEventModel.actor, term)
                    | ilike_literal(AuditEventModel.action, term)
                )
        return stmt.order_by(AuditEventModel.seq.desc())

    def count_events(self, f: AuditFilterDto | None = None) -> int:
        filt = f or AuditFilterDto()
        stmt = self._filtered(filt).with_only_columns(func.count(AuditEventModel.seq)).order_by(None)
        return int(self.session.execute(stmt).scalar_one())

    def list_events(self, f: AuditFilterDto | None = None) -> list[AuditEventDto]:
        """Newest-first. Contract: seq/case_number/device exact, actor/action/search substring."""
        filt = f or AuditFilterDto()
        stmt = paginate(self._filtered(filt), filt.limit, filt.offset)
        rows = self.session.scalars(stmt).all()
        return [_model_to_dto(m) for m in rows]

    def list_event_summaries(self, f: AuditFilterDto | None = None) -> list[AuditEventSummaryDto]:
        filt = f or AuditFilterDto()
        stmt = paginate(
            self._filtered(filt).with_only_columns(*SUMMARY_COLUMNS),
            filt.limit,
            filt.offset,
        )
        rows = self.session.execute(stmt).all()
        return [
            AuditEventSummaryDto(
                seq=r.seq,
                ts=coerce_utc(r.ts),  # type: ignore[arg-type]
                action=AuditAction(r.action),
                actor=r.actor,
                subject_case_number=r.subject_case_number,
            )
            for r in rows
        ]
