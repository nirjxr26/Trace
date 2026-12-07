import uuid
from datetime import UTC, datetime

import pytest

from trace_core.cases.domain import Case, CaseStatus
from trace_core.core.domain import InvariantViolationError

pytestmark = pytest.mark.unit


def test_case_creation_valid() -> None:
    case = Case(
        number="2026-CR-0001",
        title="Test Case",
        lead_examiner="Investigator X",
        tags=["usb", "test"],
    )
    assert case.number == "2026-CR-0001"
    assert case.title == "Test Case"
    assert case.lead_examiner == "Investigator X"
    assert case.status == CaseStatus.OPEN
    assert case.is_deleted is False
    assert case.opened_at.tzinfo == UTC


def test_case_validation_rejects_empty_number() -> None:
    with pytest.raises(ValueError, match="at least 1 character"):
        Case(number="", title="Test", lead_examiner="Investigator X")


def test_case_validation_rejects_empty_title() -> None:
    with pytest.raises(ValueError, match="title cannot be empty"):
        Case(number="2026-CR-0002", title="   ", lead_examiner="Investigator X")


def test_case_validation_rejects_empty_examiner() -> None:
    with pytest.raises(ValueError, match="at least 1 character"):
        Case(number="2026-CR-0003", title="Test", lead_examiner="")


def test_case_validation_rejects_naive_datetime() -> None:
    naive_dt = datetime.now()  # no tzinfo
    with pytest.raises(ValueError, match="timezone-aware UTC"):
        Case(
            number="2026-CR-0004",
            title="Test",
            lead_examiner="Investigator X",
            opened_at=naive_dt,
        )


def test_case_converts_non_utc_timezone_to_canonical_utc() -> None:
    from datetime import timedelta, timezone

    ist = timezone(timedelta(hours=5, minutes=30))
    ist_time = datetime(2026, 9, 12, 15, 30, 0, tzinfo=ist)

    case = Case(
        number="2026-CR-0004",
        title="Test",
        lead_examiner="Investigator X",
        opened_at=ist_time,
    )
    assert case.opened_at.tzinfo == UTC
    assert case.opened_at.hour == 10  # 15:30 IST is 10:00 UTC
    assert case.opened_at.minute == 0


def test_case_validation_rejects_open_with_closed_at() -> None:
    now = datetime.now(UTC)
    with pytest.raises(ValueError, match="A case in OPEN cannot have a closed_at timestamp"):
        Case(
            number="2026-CR-0005",
            title="Invalid Open",
            lead_examiner="Investigator X",
            status=CaseStatus.OPEN,
            closed_at=now,
        )


def test_case_tag_cleaning_and_lowercasing() -> None:
    case = Case(
        number="2026-CR-0006",
        title="Tag Test",
        lead_examiner="Investigator X",
        tags=["USB", "  usb ", "", "  LAPTOP  ", "laptop"],
    )
    assert case.tags == ["usb", "laptop"]


def test_case_identity_immutability() -> None:
    case = Case(
        number="2026-CR-0007",
        title="Immutability Test",
        lead_examiner="Investigator X",
    )

    # Attempting to alter number must raise InvariantViolationError
    with pytest.raises(InvariantViolationError, match="Case number is strictly immutable"):
        case.number = "2026-CR-9999"

    # Attempting to alter UUID id must raise InvariantViolationError
    new_uuid = uuid.uuid4()
    with pytest.raises(InvariantViolationError, match="Case id is strictly immutable"):
        case.id = new_uuid


def test_case_validation_rejects_open_with_closure_details() -> None:
    with pytest.raises(ValueError, match="A case in OPEN cannot have a closure_reason"):
        Case(
            number="2026-CR-0008",
            title="Invalid Open",
            lead_examiner="Investigator X",
            status=CaseStatus.OPEN,
            closure_reason="Premature reason",
        )

    with pytest.raises(ValueError, match="A case in OPEN cannot have a closed_by examiner"):
        Case(
            number="2026-CR-0009",
            title="Invalid Open",
            lead_examiner="Investigator X",
            status=CaseStatus.OPEN,
            closed_by="Examiner Y",
        )
