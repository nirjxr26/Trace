import json
from collections.abc import Iterable
from datetime import datetime
from uuid import UUID

from sqlalchemy import Select, func, or_, select
from sqlalchemy.orm import Session

from trace_core.audit.domain import AuditAction
from trace_core.audit.models import AuditEventModel
from trace_core.core.canonical import canonical_ts, coerce_utc_required
from trace_core.core.clock import now_utc
from trace_core.core.database.repository import ilike_literal
from trace_core.imaging.domain import (
    FAILURE_STATES,
    INACTIVE_STATES,
    BlockerMode,
    ImagingFailure,
    ImagingOperation,
    ImagingSource,
    ImagingState,
    ImagingTransitionError,
    require_transition,
)
from trace_core.imaging.models import ImagingOperationModel

_INACTIVE_VALUES = tuple(state.value for state in INACTIVE_STATES)


def _to_dto(model: ImagingOperationModel) -> ImagingOperation:
    return ImagingOperation.model_validate(model, from_attributes=True)


class SqlAlchemyImagingRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def _claim(
        self,
        operation_id: UUID,
        target: ImagingState,
        *,
        expected_bytes: int | None = None,
        copied_bytes: int | None = None,
        readback_bytes: int | None = None,
        acquisition_sha256: str | None = None,
        readback_sha256: str | None = None,
    ) -> ImagingOperationModel | None:
        model = self.session.get(ImagingOperationModel, operation_id)
        if model is None:
            return None
        return self._require(
            model,
            target,
            expected_bytes=expected_bytes,
            copied_bytes=copied_bytes,
            readback_bytes=readback_bytes,
            acquisition_sha256=acquisition_sha256,
            readback_sha256=readback_sha256,
        )

    @staticmethod
    def _require(
        model: ImagingOperationModel,
        target: ImagingState,
        *,
        expected_bytes: int | None = None,
        copied_bytes: int | None = None,
        readback_bytes: int | None = None,
        acquisition_sha256: str | None = None,
        readback_sha256: str | None = None,
    ) -> ImagingOperationModel:
        require_transition(
            ImagingState(model.state),
            target,
            expected_bytes=expected_bytes,
            copied_bytes=copied_bytes,
            readback_bytes=readback_bytes,
            acquisition_sha256=acquisition_sha256,
            readback_sha256=readback_sha256,
        )
        return model

    def _latest_details(
        self, operation: ImagingOperation, key: str, action: AuditAction = AuditAction.IMAGING_VERIFYING
    ) -> dict[str, object] | None:
        statement = (
            select(AuditEventModel.payload_json, AuditEventModel.ts)
            .where(
                AuditEventModel.subject_case_id == operation.case_id,
                AuditEventModel.action == action.value,
            )
            .order_by(AuditEventModel.seq.desc())
        )
        for payload, ts in self.session.execute(statement).yield_per(100):
            details = json.loads(payload)["details"]
            if details.get("operation_id") == str(operation.id) and key in details:
                return {**details, "checked_at": canonical_ts(coerce_utc_required(ts))}
        return None

    def latest_verifications(self, operations: Iterable[ImagingOperation]) -> dict[UUID, dict[str, object]]:
        wanted = {(op.case_id, str(op.id)): op.id for op in operations}
        found: dict[UUID, dict[str, object]] = {}
        if not wanted:
            return found
        statement = (
            select(AuditEventModel.subject_case_id, AuditEventModel.payload_json, AuditEventModel.ts)
            .where(
                AuditEventModel.subject_case_id.in_({case_id for case_id, _ in wanted}),
                AuditEventModel.action == AuditAction.IMAGING_VERIFYING.value,
            )
            .order_by(AuditEventModel.seq.desc())
        )
        for case_id, payload, ts in self.session.execute(statement).yield_per(100):
            details = json.loads(payload).get("details", {})
            if not isinstance(details, dict) or "verified" not in details:
                continue
            key = (case_id, str(details.get("operation_id")))
            if key in wanted:
                found[wanted.pop(key)] = {**details, "checked_at": canonical_ts(coerce_utc_required(ts))}
            if not wanted:
                break
        return found

    def seal_details(self, operation: ImagingOperation) -> dict[str, object] | None:
        return self._latest_details(operation, "sealed_relpath", AuditAction.IMAGING_SEALED)

    def completion_details(self, operation: ImagingOperation) -> dict[str, object]:
        return self._latest_details(operation, "readback_sha256", AuditAction.IMAGING_COMPLETED) or {}

    def verification_details(self, operation: ImagingOperation) -> dict[str, object]:
        return self._latest_details(operation, "bad_region_count") or {}

    def latest_verification(self, operation: ImagingOperation) -> dict[str, object] | None:
        return self._latest_details(operation, "verified")

    def _has_blocking(self, case_id: UUID | None = None) -> bool:
        statement = select(ImagingOperationModel.id).where(ImagingOperationModel.state.not_in(_INACTIVE_VALUES))
        if case_id is not None:
            statement = statement.where(ImagingOperationModel.case_id == case_id)
        return self.session.scalar(statement.limit(1)) is not None

    def has_blocking_operation(self, case_id: UUID) -> bool:
        return self._has_blocking(case_id)

    def has_any_blocking_operation(self) -> bool:
        return self._has_blocking()

    def create(self, case_id: UUID, case_number: str, actor: str) -> ImagingOperation:
        model = ImagingOperationModel(case_id=case_id, case_number=case_number, created_by=actor)
        self.session.add(model)
        self.session.flush()
        return _to_dto(model)

    def get(self, operation_id: UUID) -> ImagingOperation | None:
        model = self.session.get(ImagingOperationModel, operation_id)
        return _to_dto(model) if model is not None else None

    def _filtered(
        self, case_number: str | None = None, search: str | None = None
    ) -> Select[tuple[ImagingOperationModel]]:
        statement = select(ImagingOperationModel)
        if case_number is not None:
            statement = statement.where(ImagingOperationModel.case_number == case_number)
        term = (search or "").strip()
        if term:
            clauses = [
                ilike_literal(ImagingOperationModel.case_number, term),
                ilike_literal(ImagingOperationModel.source_node, term),
                ilike_literal(ImagingOperationModel.source_serial, term),
            ]
            try:
                clauses.append(ImagingOperationModel.id == UUID(term))
            except ValueError:
                pass
            statement = statement.where(or_(*clauses))
        return statement

    def _list(
        self, *, case_number: str | None = None, limit: int = 100, search: str | None = None
    ) -> list[ImagingOperation]:
        if limit <= 0:
            return []
        statement = (
            self._filtered(case_number, search)
            .order_by(ImagingOperationModel.created_at.desc(), ImagingOperationModel.id.asc())
            .limit(limit)
        )
        return [_to_dto(model) for model in self.session.scalars(statement)]

    def count(self, *, case_number: str | None = None, search: str | None = None) -> int:
        statement = (
            self._filtered(case_number, search).with_only_columns(func.count(ImagingOperationModel.id)).order_by(None)
        )
        return int(self.session.scalar(statement) or 0)

    def list_for_case(self, case_number: str, search: str | None = None) -> list[ImagingOperation]:
        return self._list(case_number=case_number, search=search)

    def resumable_for_case(self, case_number: str) -> list[ImagingOperation]:
        statement = (
            self._filtered(case_number)
            .where(
                ImagingOperationModel.state.in_(
                    (
                        ImagingState.PREPARING.value,
                        ImagingState.ACQUIRING.value,
                        ImagingState.INTERRUPTED.value,
                        ImagingState.VERIFYING.value,
                    )
                )
            )
            .order_by(ImagingOperationModel.created_at.desc(), ImagingOperationModel.id.asc())
        )
        return [_to_dto(row) for row in self.session.scalars(statement)]

    def list_recent(self, limit: int = 100, search: str | None = None) -> list[ImagingOperation]:
        return self._list(limit=limit, search=search)

    def list_recent_for_node(self, node: str, limit: int = 2, *, serial: str | None = None) -> list[ImagingOperation]:
        if limit <= 0:
            return []
        statement = (
            select(ImagingOperationModel)
            .where(
                ImagingOperationModel.source_serial == serial if serial else ImagingOperationModel.source_node == node
            )
            .order_by(ImagingOperationModel.created_at.desc(), ImagingOperationModel.id.asc())
            .limit(limit)
        )
        return [_to_dto(model) for model in self.session.scalars(statement)]

    def claim_for_acquisition(
        self,
        operation_id: UUID,
        source: ImagingSource,
        expected_bytes: int,
        image_relpath: str,
        manifest_relpath: str,
        started_at: datetime,
        blocker_mode: BlockerMode,
    ) -> ImagingOperation | None:
        model = self._claim(operation_id, ImagingState.ACQUIRING)
        if model is None:
            return None
        model.blocker_mode = blocker_mode.value
        model.source_node = source.node
        model.source_kind = source.kind.value
        model.source_serial = source.serial
        model.source_model = source.model
        model.source_size_bytes = source.size_bytes
        model.source_protection = source.protection
        model.source_adapter = source.adapter
        model.source_inspected_at = source.inspected_at
        model.expected_bytes = expected_bytes
        model.image_relpath = image_relpath
        model.manifest_relpath = manifest_relpath
        model.started_at = started_at
        model.updated_at = started_at
        model.state = ImagingState.ACQUIRING.value
        self.session.flush()
        return _to_dto(model)

    def resume_claim(self, operation_id: UUID, started_at: datetime) -> ImagingOperation | None:
        model = self._claim(operation_id, ImagingState.ACQUIRING)
        if model is None:
            return None
        model.state = ImagingState.ACQUIRING.value
        model.failure_category = None
        model.finished_at = None
        model.updated_at = started_at
        self.session.flush()
        return _to_dto(model)

    def mark_verifying(self, operation_id: UUID, copied_bytes: int, acquisition_sha256: str) -> ImagingOperation | None:
        model = self._claim(operation_id, ImagingState.VERIFYING)
        if model is None:
            return None
        model.copied_bytes = copied_bytes
        model.acquisition_sha256 = acquisition_sha256
        model.updated_at = now_utc()
        model.state = ImagingState.VERIFYING.value
        self.session.flush()
        return _to_dto(model)

    def mark_verified(
        self,
        operation_id: UUID,
        readback_bytes: int,
        readback_sha256: str,
        finished_at: datetime,
    ) -> ImagingOperation | None:
        model = self.session.get(ImagingOperationModel, operation_id)
        if model is None:
            return None
        self._require(
            model,
            ImagingState.BYTE_VERIFIED,
            expected_bytes=model.expected_bytes,
            copied_bytes=model.copied_bytes,
            readback_bytes=readback_bytes,
            acquisition_sha256=model.acquisition_sha256,
            readback_sha256=readback_sha256,
        )
        model.readback_sha256 = readback_sha256
        model.finished_at = finished_at
        model.updated_at = finished_at
        model.state = ImagingState.BYTE_VERIFIED.value
        self.session.flush()
        return _to_dto(model)

    def mark_failure(
        self,
        operation_id: UUID,
        target: ImagingState,
        failure: ImagingFailure,
        finished_at: datetime,
        *,
        copied_bytes: int | None = None,
    ) -> ImagingOperation | None:
        if target not in FAILURE_STATES:
            raise ImagingTransitionError("Only an interrupted, failed, or quarantined state can record a failure.")
        model = self._claim(operation_id, target)
        if model is None:
            return None
        if copied_bytes is not None:
            model.copied_bytes = copied_bytes
        model.failure_category = failure.value
        model.finished_at = finished_at
        model.updated_at = finished_at
        model.state = target.value
        self.session.flush()
        return _to_dto(model)

    def abandon(self, operation_id: UUID) -> ImagingOperation | None:
        model = self._claim(operation_id, ImagingState.FAILED)
        if model is None:
            return None
        current = ImagingState(model.state)
        finished_at = now_utc()
        model.failure_category = None if current is ImagingState.PREPARING else ImagingFailure.INTERRUPTED.value
        model.state = ImagingState.FAILED.value
        model.finished_at = finished_at
        model.updated_at = finished_at
        self.session.flush()
        return _to_dto(model)
