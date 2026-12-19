"""Unit tests for Case application service using in-memory database."""

from pathlib import Path

import pytest

from trace_core.cases.domain import CaseStatus
from trace_core.cases.dto import (
    CaseCreateDto,
    CaseFilterDto,
    CaseResponseDto,
    CaseUpdateDto,
)
from trace_core.cases.service import (
    CaseNotFoundError,
    CaseService,
    DuplicateCaseNumberError,
    InvalidCaseStateError,
)
from trace_core.core.database.session import DatabaseSessionManager

pytestmark = pytest.mark.unit


def test_create_and_get_case(service: CaseService) -> None:
    dto = CaseCreateDto(
        number="2026-TEST-0001",
        title="Laptop Drive Analysis",
        lead_examiner="Investigator A",
        description="Initial acquisition",
        tags=["laptop", "ssd"],
    )
    created = service.create_case(dto)
    assert created.number == "2026-TEST-0001"
    assert created.title == "Laptop Drive Analysis"
    assert created.status == CaseStatus.OPEN

    # Query by Case Number
    fetched = service.get_case("2026-TEST-0001")
    assert fetched.id == created.id

    # Query by UUID string
    by_uuid = service.get_case(str(created.id))
    assert by_uuid.number == created.number


def test_count_cases_is_zero_before_any_case(service: CaseService) -> None:
    assert service.count_cases() == 0
    assert service.count_cases(CaseFilterDto(include_deleted=True)) == 0

    service.create_case(CaseCreateDto(title="Count", lead_examiner="Ex"))

    assert service.count_cases() == 1
    assert service.count_cases(CaseFilterDto(include_deleted=True)) == 1


def test_duplicate_case_number_raises(service: CaseService) -> None:
    dto = CaseCreateDto(
        number="2026-DUP-0001",
        title="First Case",
        lead_examiner="Investigator A",
    )
    service.create_case(dto)

    with pytest.raises(DuplicateCaseNumberError):
        service.create_case(dto)


def test_update_case(service: CaseService) -> None:
    dto = CaseCreateDto(
        number="2026-UPDATE-0001",
        title="Old Title",
        lead_examiner="Examiner 1",
    )
    case = service.create_case(dto)

    update_dto = CaseUpdateDto(
        title="Updated Title",
        notes="Added critical note",
        tags=["updated"],
    )
    updated = service.update_case(case.number, update_dto)
    assert updated.title == "Updated Title"
    assert updated.notes == "Added critical note"
    assert updated.tags == ["updated"]


def test_close_case(service: CaseService) -> None:
    dto = CaseCreateDto(
        number="2026-CLOSE-0001",
        title="Close Test",
        lead_examiner="Examiner 1",
    )
    service.create_case(dto)

    closed = service.close_case(
        "2026-CLOSE-0001",
        reason="Completed successfully",
        closed_by="Special Agent Scully",
    )
    assert closed.status == CaseStatus.CLOSED
    assert closed.closed_at is not None
    assert closed.closure_reason == "Completed successfully"
    assert closed.closed_by == "Special Agent Scully"

    # Attempting to re-close already sealed case must raise InvalidCaseStateError
    with pytest.raises(InvalidCaseStateError, match="already permanently closed"):
        service.close_case("2026-CLOSE-0001", reason="Duplicate close")


def test_close_refuses_when_the_audit_hook_publishes_no_position(service: CaseService, monkeypatch) -> None:
    from trace_core.audit import service as audit_service_mod
    from trace_core.core.domain import InvariantViolationError

    service.create_case(CaseCreateDto(number="2026-CLOSE-0002", title="Anchor gap", lead_examiner="Examiner 1"))

    class _SilentAuditService:
        def record_hook(self, build, actor, claimed=None):  # type: ignore[no-untyped-def]
            return lambda session: None

    monkeypatch.setattr(audit_service_mod, "AuditService", _SilentAuditService)
    with pytest.raises(InvariantViolationError, match="refusing to seal"):
        service.close_case("2026-CLOSE-0002", reason="Sealing without a ledger position")
    assert service.get_case("2026-CLOSE-0002").status != CaseStatus.CLOSED


def test_soft_delete_and_purge(service: CaseService) -> None:
    dto = CaseCreateDto(
        number="2026-DEL-0001",
        title="Delete Test",
        lead_examiner="Examiner 1",
    )
    service.create_case(dto)

    # Soft delete
    assert service.delete_case("2026-DEL-0001", purge=False) is True

    # By default, list does not include soft deleted
    active = service.list_cases(CaseFilterDto(include_deleted=False))
    assert not any(c.number == "2026-DEL-0001" for c in active)

    # With include_deleted=True, it appears
    all_cases = service.list_cases(CaseFilterDto(include_deleted=True))
    assert any(c.number == "2026-DEL-0001" and c.is_deleted for c in all_cases)

    # Permanent purge
    assert service.delete_case("2026-DEL-0001", purge=True) is True
    with pytest.raises(CaseNotFoundError):
        service.get_case("2026-DEL-0001")


def test_cannot_update_closed_case(service: CaseService) -> None:
    dto = CaseCreateDto(
        number="2026-SEALED-0001",
        title="Sealed Case",
        lead_examiner="Examiner 1",
    )
    service.create_case(dto)
    service.close_case("2026-SEALED-0001", reason="Sealing for test")

    update_dto = CaseUpdateDto(title="Illegal Edit")
    with pytest.raises(InvalidCaseStateError, match="permanently sealed"):
        service.update_case("2026-SEALED-0001", update_dto)


def test_review_case_moves_under_review_and_resumes(service: CaseService) -> None:
    service.create_case(CaseCreateDto(number="2026-REVIEW-0001", title="Review Test", lead_examiner="Examiner 1"))

    under = service.review_case("2026-REVIEW-0001", reason="Second pair of eyes")
    assert under.status == CaseStatus.UNDER_REVIEW
    assert [c.number for c in service.list_cases(CaseFilterDto(status=CaseStatus.UNDER_REVIEW))] == ["2026-REVIEW-0001"]

    resumed = service.review_case("2026-REVIEW-0001", resume=True)
    assert resumed.status == CaseStatus.OPEN
    assert service.list_cases(CaseFilterDto(status=CaseStatus.UNDER_REVIEW)) == []


def test_review_refuses_closed_and_archived_cases(service: CaseService) -> None:
    service.create_case(CaseCreateDto(number="2026-REVIEW-0002", title="Sealed", lead_examiner="Examiner 1"))
    service.close_case("2026-REVIEW-0002", reason="Sealing for test")
    with pytest.raises(InvalidCaseStateError, match="permanently closed"):
        service.review_case("2026-REVIEW-0002")

    service.create_case(CaseCreateDto(number="2026-REVIEW-0003", title="Archived", lead_examiner="Examiner 1"))
    service.delete_case("2026-REVIEW-0003")
    with pytest.raises(InvalidCaseStateError, match="archived"):
        service.review_case("2026-REVIEW-0003")


def test_review_refuses_same_state_transitions(service: CaseService) -> None:
    service.create_case(CaseCreateDto(number="2026-REVIEW-0004", title="Double", lead_examiner="Examiner 1"))
    service.review_case("2026-REVIEW-0004")
    with pytest.raises(InvalidCaseStateError, match="Illegal transition"):
        service.review_case("2026-REVIEW-0004")

    service.review_case("2026-REVIEW-0004", resume=True)
    with pytest.raises(InvalidCaseStateError, match="Illegal transition"):
        service.review_case("2026-REVIEW-0004", resume=True)


def test_review_records_a_status_change_in_the_ledger(
    service: CaseService, session_manager: DatabaseSessionManager
) -> None:
    import json

    from trace_core.audit.service import AuditService

    service.create_case(CaseCreateDto(number="2026-REVIEW-0005", title="Ledger", lead_examiner="Examiner 1"))
    service.review_case("2026-REVIEW-0005", reason="Peer check", actor="Claimed Name")

    events = AuditService(session_manager).list_events()
    updated = next(e for e in events if json.loads(e.payload_json)["action"] == "CASE_UPDATED")
    details = json.loads(updated.payload_json)["details"]
    assert details["changed"] == ["status"]
    assert details["before"] == {"status": "OPEN"}
    assert details["after"] == {"status": "UNDER_REVIEW"}
    assert details["reason"] == "Peer check"
    assert details["command"] == "case review 2026-REVIEW-0005"


def test_tracked_snapshot_and_changed_fields() -> None:
    """Verify the shared 5W1H snapshot used by service diffs and shell previews."""
    from trace_core.cases.domain import Case, changed_fields, tracked_snapshot

    case = Case(number="2026-SNP-0001", title="T", lead_examiner="E", tags=["A", "b "])
    snap = tracked_snapshot(case)
    assert snap["title"] == "T"
    assert snap["tags"] == ["a", "b"]
    assert changed_fields(snap, {**snap, "notes": "new"}) == ["notes"]
    assert changed_fields(snap, dict(snap)) == []


def test_cannot_update_deleted_case(service: CaseService) -> None:
    dto = CaseCreateDto(
        number="2026-ARCHIVED-0001",
        title="Archived Case",
        lead_examiner="Examiner 1",
    )
    service.create_case(dto)
    service.delete_case("2026-ARCHIVED-0001", purge=False)

    update_dto = CaseUpdateDto(title="Illegal Edit")
    with pytest.raises(InvalidCaseStateError, match="Cannot update soft-deleted"):
        service.update_case("2026-ARCHIVED-0001", update_dto)


def test_sequence_generation_after_purge(service: CaseService) -> None:
    # Create 2 cases
    c1 = service.create_case(CaseCreateDto(title="Case 1", lead_examiner="Inv 1"))
    c2 = service.create_case(CaseCreateDto(title="Case 2", lead_examiner="Inv 2"))

    # Soft delete and then purge c1
    service.delete_case(c1.number, purge=False)
    service.delete_case(c1.number, purge=True)

    # Creating c3 must generate a number higher than c2, never colliding with c2
    c3 = service.create_case(CaseCreateDto(title="Case 3", lead_examiner="Inv 3"))
    assert c3.number != c2.number
    c2_seq = int(c2.number.split("-")[-1])
    c3_seq = int(c3.number.split("-")[-1])
    assert c3_seq > c2_seq


def test_reusable_service_and_dto_hierarchy(service: CaseService) -> None:
    import uuid

    from trace_core.cases.repository import SqlAlchemyCaseRepository
    from trace_core.core.dto import BaseFilterDto, BaseResponseDto
    from trace_core.core.service import BaseService

    # 1. BaseService inheritance
    assert isinstance(service, BaseService)

    # 2. BaseResponseDto and BaseFilterDto inheritance
    case = service.create_case(CaseCreateDto(title="Hierarchy Test", lead_examiner="Inv 1"))
    assert isinstance(case, BaseResponseDto)
    assert isinstance(case.id, uuid.UUID)

    filter_dto = CaseFilterDto(search="Hierarchy")
    assert isinstance(filter_dto, BaseFilterDto)

    # 3. SqlAlchemyBaseRepository exists() and count()
    with service.session_manager.session() as session:
        repo = SqlAlchemyCaseRepository(session)
        assert repo.exists(case.id) is True
        assert repo.exists(uuid.uuid4()) is False
        assert repo.count() >= 1


def test_sample_cases_batch_and_storage(
    service: CaseService,
    sample_cases_batch: list[CaseResponseDto],
    temp_storage: Path,
) -> None:
    assert len(sample_cases_batch) == 3
    assert temp_storage.is_dir()

    results = service.list_cases(CaseFilterDto(search="Malware"))
    assert len(results) == 1
    assert results[0].number == "2026-BATCH-0002"
