"""Case repository port interface and SQLAlchemy adapter implementation."""

import uuid
from typing import Any, Protocol

from sqlalchemy import Select, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from trace_core.cases.domain import (
    MAX_SEQUENCE as _MAX_SEQUENCE,
)
from trace_core.cases.domain import (
    Case,
    CaseStatus,
    format_case_number,
    normalize_number,
    parse_case_number,
)
from trace_core.cases.dto import CaseFilterDto
from trace_core.cases.models import CaseModel, CaseSequenceModel, PurgedNumberModel
from trace_core.core.canonical import coerce_utc, coerce_utc_required, parse_trailing_seq
from trace_core.core.clock import now_utc
from trace_core.core.database.repository import SqlAlchemyBaseRepository, ilike_literal, paginate
from trace_core.core.domain import parse_enum_value


class CaseRepository(Protocol):
    """Port defining persistence contracts for Case entities."""

    def create(self, entity: Case) -> Case: ...
    def get_by_id(self, entity_id: uuid.UUID) -> Case | None: ...
    def get_by_number(self, number: str) -> Case | None: ...
    def number_exists(self, number: str) -> bool: ...
    def resolve(self, identifier: str) -> Case | None: ...
    def list_cases(self, filters: CaseFilterDto | None = None) -> list[Case]: ...
    def count_cases(self, filters: CaseFilterDto | None = None) -> int: ...
    def update(self, entity: Case) -> Case: ...
    def delete(self, entity_id: uuid.UUID, purge: bool = False, expected_version: int | None = None) -> bool: ...
    def soft_delete(self, case_id: uuid.UUID, expected_version: int, archived_by: str | None = None) -> bool: ...
    def restore(self, case_id: uuid.UUID, expected_version: int) -> bool: ...
    def purge(self, case_id: uuid.UUID, expected_version: int) -> bool: ...
    def get_next_sequence_number(self, year: int | None = None) -> str: ...
    def exists(self, entity_id: uuid.UUID) -> bool: ...
    def count(self, include_deleted: bool = False) -> int: ...


_COPIED_FIELDS = (
    "number",
    "title",
    "lead_examiner",
    "closed_by",
    "closure_reason",
    "archived_by",
    "version",
    "description",
    "notes",
    "tags",
    "is_deleted",
)


def _model_values(case: Case) -> dict[str, Any]:
    values: dict[str, Any] = {name: getattr(case, name) for name in _COPIED_FIELDS}
    values["status"] = case.status.value
    values["closed_at"] = case.closed_at
    values["archived_at"] = case.archived_at
    return values


class SqlAlchemyCaseRepository(SqlAlchemyBaseRepository[CaseModel, Case, uuid.UUID], CaseRepository):
    """Case persistence repository extending generic CRUD."""

    def __init__(self, session: Session):
        super().__init__(session=session, model_cls=CaseModel)

    def lock_for_imaging(self, case_id: uuid.UUID) -> Case | None:
        statement = select(CaseModel).where(CaseModel.id == case_id)
        if self.session.get_bind().dialect.name == "postgresql":
            model = self.session.scalar(statement.with_for_update())
        else:
            self.session.execute(
                update(CaseModel)
                .where(CaseModel.id == case_id)
                .values(version=CaseModel.version, updated_at=CaseModel.updated_at)
            )
            model = self.session.scalar(statement)
        return self._to_domain(model) if model else None

    def _to_domain(self, model: CaseModel) -> Case:
        values: dict[str, Any] = {name: getattr(model, name) for name in _COPIED_FIELDS}
        values.update(
            id=model.id,
            status=parse_enum_value(CaseStatus, model.status)
            or (CaseStatus.CLOSED if model.closed_at else CaseStatus.OPEN),
            opened_at=coerce_utc_required(model.opened_at),
            closed_at=coerce_utc(model.closed_at),
            archived_at=coerce_utc(model.archived_at),
            updated_at=coerce_utc_required(model.updated_at),
        )
        values["tags"] = list(model.tags or [])
        return Case(**values)

    def _to_model(self, case: Case) -> CaseModel:
        return CaseModel(
            id=case.id,
            opened_at=case.opened_at,
            updated_at=case.updated_at,
            **_model_values(case),
        )

    def _update_model(self, model: CaseModel, entity: Case) -> None:
        for name, value in _model_values(entity).items():
            setattr(model, name, value)

    def get_by_number(self, number: str) -> Case | None:
        """Fetch a case by human-readable case number."""
        stmt = select(CaseModel).where(CaseModel.number == normalize_number(number))
        model = self.session.scalar(stmt)
        return self._to_domain(model) if model else None

    def is_purged(self, number: str) -> bool:
        """Check the tombstone without hydrating. Single source for create/allocator guards."""
        return self.session.get(PurgedNumberModel, normalize_number(number)) is not None

    def number_exists(self, number: str) -> bool:
        stmt = select(CaseModel.id).where(CaseModel.number == normalize_number(number)).limit(1)
        return self.session.scalar(stmt) is not None

    def record_purge(self, number: str) -> None:
        """Tombstone a purged number in the same transaction. Never re-register."""
        self.session.add(PurgedNumberModel(number=normalize_number(number)))
        self.session.flush()

    def note_manual_number(self, number: str) -> None:
        """Advance the year counter past a high manual number so autos never collide."""
        parsed = parse_case_number(number)
        if parsed is None:
            return
        year, _, sequence = parsed
        self.session.execute(
            update(CaseSequenceModel)
            .where(CaseSequenceModel.year == year, CaseSequenceModel.last_sequence < sequence)
            .values(last_sequence=sequence)
        )

    def resolve(self, identifier: str) -> Case | None:
        """Dual-key lookup: resolve by UUID or by canonical case number."""
        identifier = normalize_number(identifier)
        try:
            val_uuid = uuid.UUID(identifier)
            case = self.get_by_id(val_uuid)
            if case:
                return case
        except ValueError:
            pass
        return self.get_by_number(identifier)

    @staticmethod
    def _filtered(f: CaseFilterDto) -> Select[tuple[CaseModel]]:
        stmt = select(CaseModel)
        if f.deleted_only:
            stmt = stmt.where(CaseModel.is_deleted.is_(True))
        elif not f.include_deleted:
            stmt = stmt.where(CaseModel.is_deleted.is_(False))
        if f.status is not None:
            stmt = stmt.where(CaseModel.status == f.status.value)
        normalized_search = (f.search.strip() or None) if f.search else None
        if normalized_search:
            stmt = stmt.where(
                or_(
                    ilike_literal(CaseModel.number, normalized_search),
                    ilike_literal(CaseModel.title, normalized_search),
                    ilike_literal(CaseModel.lead_examiner, normalized_search),
                    ilike_literal(CaseModel.description, normalized_search),
                    ilike_literal(CaseModel.notes, normalized_search),
                )
            )
        return stmt

    def list_cases(self, filters: CaseFilterDto | None = None) -> list[Case]:
        """List cases with search, status filters, deterministic sorting, and pagination."""
        f = filters or CaseFilterDto()
        stmt = self._filtered(f)
        if f.recent:
            stmt = stmt.order_by(CaseModel.updated_at.desc(), CaseModel.id.asc())
        else:
            stmt = stmt.order_by(CaseModel.opened_at.desc(), CaseModel.id.asc())
        models = self.session.scalars(paginate(stmt, f.limit, f.offset)).all()
        return [self._to_domain(m) for m in models]

    def count_cases(self, filters: CaseFilterDto | None = None) -> int:
        f = filters or CaseFilterDto()
        stmt = self._filtered(f).with_only_columns(func.count(CaseModel.id)).order_by(None)
        return int(self.session.scalar(stmt) or 0)

    def _set_archived(
        self, case_id: uuid.UUID, expected_version: int, *, archived: bool, archived_by: str | None = None
    ) -> bool:
        model = self._fetch(case_id)
        if not model:
            return False

        self._guard_version(model, expected_version, "Case", str(model.number))

        # One clock read for both columns: two calls could differ by microseconds
        # on the same forensic row.
        now = now_utc()
        model.is_deleted = archived
        model.archived_at = now if archived else None
        model.archived_by = archived_by if archived else None
        model.version += 1
        model.updated_at = now
        self.session.flush()
        return True

    def soft_delete(self, case_id: uuid.UUID, expected_version: int, archived_by: str | None = None) -> bool:
        """Mark a case as archived/deleted without corrupting investigation status."""
        return self._set_archived(case_id, expected_version, archived=True, archived_by=archived_by)

    def restore(self, case_id: uuid.UUID, expected_version: int) -> bool:
        """Restore an archived case back to active retention."""
        return self._set_archived(case_id, expected_version, archived=False)

    def _guard_sealed(self, model: CaseModel, entity: Case) -> None:
        """Refuse to write a closed case back to an open state [§14.3].

        The domain forbids the transition and the service refuses the command, but a caller
        holding a stale entity could otherwise reach `update` directly. `purge` already
        re-checks archive-before-purge here; sealed closure gets the same defence, so the
        repository is not a way around the invariant it persists.
        """
        from trace_core.cases.domain import TransitionError

        if parse_enum_value(CaseStatus, model.status) is CaseStatus.CLOSED and entity.status is not CaseStatus.CLOSED:
            raise TransitionError(CaseStatus.CLOSED, entity.status, f"Case {model.number} is permanently sealed.")

    def purge(self, case_id: uuid.UUID, expected_version: int) -> bool:
        """Permanently delete a case record. Archive-first is enforced here, not only
        at the service, so no repository caller can hard-delete an active case."""
        from trace_core.core.errors import StateTransitionError

        model = self._fetch(case_id)
        if not model:
            return False

        self._guard_version(model, expected_version, "Case", str(model.number))
        if not model.is_deleted:
            raise StateTransitionError(
                "ACTIVE",
                "PURGED",
                f"Forensic safety violation: Case '{model.number}' must be archived before it can be purged.",
            )

        purged_number = str(model.number)
        self.session.delete(model)
        self.record_purge(purged_number)
        return True

    def delete(self, entity_id: uuid.UUID, purge: bool = False, expected_version: int | None = None) -> bool:
        """Delete case entity. Forensic path requires OCC version."""
        if expected_version is None:
            from trace_core.core.errors import ValidationError

            raise ValidationError("expected_version is required for forensic delete")
        if purge:
            return self.purge(entity_id, expected_version=expected_version)
        return self.soft_delete(entity_id, expected_version=expected_version)

    def update(self, entity: Case) -> Case:
        """Update case entity with optimistic concurrency checking."""
        model = self._fetch(entity.id)
        if not model:
            from trace_core.core.errors import NotFoundError

            raise NotFoundError("Case", str(entity.id))

        self._guard_sealed(model, entity)
        self._guard_version(model, entity.version, "Case", entity.number)

        self._update_model(model, entity)
        model.version += 1
        model.updated_at = now_utc()
        self.session.flush()
        return self._to_domain(model)

    def _scan_max_seq(self, current_year: int) -> int:
        """Max trailing seq among existing numbers of the year. Cold-start helper."""
        stmt_cases = select(CaseModel.number).where(CaseModel.number.startswith(f"{current_year}-"))
        existing_numbers = self.session.scalars(stmt_cases).all()
        max_seq = 0
        for num in existing_numbers:
            seq = parse_trailing_seq(num)
            if seq is not None:
                max_seq = max(max_seq, seq)
        return max_seq

    def _ensure_seq_record(self, current_year: int, seq_record: CaseSequenceModel | None) -> CaseSequenceModel:
        """Return locked sequence row, creating it on cold start with race recovery."""
        if seq_record is not None:
            return seq_record
        max_seq = self._scan_max_seq(current_year)
        try:
            with self.session.begin_nested():
                new_seq = CaseSequenceModel(year=current_year, last_sequence=max_seq)
                self.session.add(new_seq)
                self.session.flush()
            return new_seq
        except IntegrityError:
            # Concurrent transaction inserted the initial sequence row for this year; re-query with row lock
            stmt = select(CaseSequenceModel).where(CaseSequenceModel.year == current_year).with_for_update()
            seq_record = self.session.scalar(stmt)
            if seq_record is None:
                raise
            return seq_record

    def get_next_sequence_number(self, year: int | None = None) -> str:
        """Atomically allocate the next sequential case number for the year (e.g. '2026-CR-0001')."""
        current_year = year or now_utc().year

        stmt = select(CaseSequenceModel).where(CaseSequenceModel.year == current_year).with_for_update()
        seq_record = self._ensure_seq_record(current_year, self.session.scalar(stmt))

        for _ in range(_MAX_SEQUENCE):
            if seq_record.last_sequence >= _MAX_SEQUENCE:
                break
            seq_record.last_sequence += 1
            self.session.flush()
            candidate = format_case_number(current_year, "CR", seq_record.last_sequence)
            # Candidate must be unused and not tombstoned.
            if not self.number_exists(candidate) and not self.is_purged(candidate):
                return candidate
        raise ValueError(f"Case sequence exhausted for year {current_year} (check for manual number crowding).")
