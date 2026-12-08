"""Case domain entity, status enum, and lifecycle state machine."""

import re
import unicodedata
from datetime import datetime
from enum import StrEnum
from typing import Any, Protocol

from pydantic import ConfigDict, Field, field_validator, model_validator

from trace_core.core.domain import (
    BaseEntity,
    DomainError,
    InvariantViolationError,
    now_utc,
    parse_enum_value,
    require_utc,
    strip_controls,
)

MAX_CASE_NUMBER = 100
MAX_TITLE = 255
MAX_EXAMINER = 255
MAX_DESCRIPTION = 10000
MAX_NOTES = 50000
MAX_TAGS = 50
MAX_TAG_LENGTH = 50
MAX_SEQUENCE = 9999
_SEQUENCE_DIGITS = len(str(MAX_SEQUENCE))
CASE_NUMBER_RE = re.compile(rf"^\d{{4}}-[A-Z]{{2,8}}-\d{{{_SEQUENCE_DIGITS}}}$", re.ASCII)


def _validate_multiline(value: str | None, limit: int, field_name: str) -> str | None:
    if value is None:
        return None
    cleaned = strip_controls(value, multiline=True)
    if len(cleaned) > limit:
        raise InvariantViolationError(f"{field_name} exceeds maximum length of {limit} characters.")
    return cleaned


def _required_text(value: str, message: str) -> str:
    """Strip controls and reject an empty result. Single source for the required case fields."""
    cleaned = strip_controls(value).strip()
    if not cleaned:
        raise InvariantViolationError(message)
    return cleaned


def normalize_number(value: str) -> str:
    """Canonical form (NFKC, stripped, upper) without grammar rejection.

    Lookup paths use this so `2026-cr-0001` finds `2026-CR-0001`; unknown
    values simply miss. Grammar enforcement stays on the creation path.
    """
    return unicodedata.normalize("NFKC", value.strip()).upper()


def parse_case_number(value: str) -> tuple[int, str, int] | None:
    """(year, code, sequence) for a canonical case number, else None. Single grammar source."""
    normalized = normalize_number(value)
    if not CASE_NUMBER_RE.match(normalized):
        return None
    year, code, sequence = normalized.split("-")
    return int(year), code, int(sequence)


def format_case_number(year: int, code: str, sequence: int) -> str:
    """Canonical case number from its parts. Single format source."""
    return f"{year}-{code.upper()}-{sequence:0{_SEQUENCE_DIGITS}d}"


def canonical_number(value: str) -> str:
    """Normalized form, rejecting anything outside the canonical grammar."""
    normalized = normalize_number(value)
    if not normalized:
        raise InvariantViolationError("Case number cannot be empty.")
    if parse_case_number(normalized) is None:
        raise InvariantViolationError("Case number must match YYYY-CODE-XXXX (e.g. 2026-CR-0001).")
    return normalized


class CaseStatus(StrEnum):
    """Lifecycle status of a forensic case."""

    OPEN = "OPEN"
    UNDER_REVIEW = "UNDER_REVIEW"
    CLOSED = "CLOSED"


def require_no_active_imaging(has_active_imaging: bool) -> None:
    if has_active_imaging:
        raise InvariantViolationError("A case with an unresolved imaging operation cannot be closed or archived.")


class TransitionError(DomainError):
    """Raised when an illegal case lifecycle state transition is attempted.

    Inherits DomainError like InvariantViolationError, so it is routed by the typed
    error ladder and rendered as invalid input. As a bare Exception it escaped
    capture_cli_errors, which has no branch for it, and surfaced as an internal fault.
    """

    def __init__(self, current: CaseStatus, target: CaseStatus, reason: str = ""):
        message = f"Illegal transition from {current.value} to {target.value}"
        if reason:
            message += f": {reason}"
        super().__init__(message)
        self.current = current
        self.target = target
        self.reason = reason


_VALID_TRANSITIONS: dict[CaseStatus, set[CaseStatus]] = {
    CaseStatus.OPEN: {CaseStatus.UNDER_REVIEW, CaseStatus.CLOSED},
    CaseStatus.UNDER_REVIEW: {CaseStatus.OPEN, CaseStatus.CLOSED},
    CaseStatus.CLOSED: set(),  # Permanently sealed: CLOSED cases cannot transition to any other status
}


_NO_TRANSITIONS: frozenset[CaseStatus] = frozenset()


def can_transition(current: CaseStatus, target: CaseStatus) -> bool:
    """Check if transition between statuses is allowed."""
    return target in _VALID_TRANSITIONS.get(current, _NO_TRANSITIONS)


class StatusFilter(StrEnum):
    ALL = "ALL"
    ARCHIVED = "ARCHIVED"


def is_archived_filter(raw: str | None) -> bool:
    """Check if a status filter string requests archived (soft-deleted) records."""
    return raw is not None and raw.upper() == StatusFilter.ARCHIVED


def parse_status_value(raw: str | None) -> CaseStatus | None:
    """Parse a CLI status filter. ALL/ARCHIVED/None mean no lifecycle filter; invalid raises."""
    if not raw or raw.upper() in StatusFilter.__members__:
        return None
    status = parse_enum_value(CaseStatus, raw)
    if status is None:
        valid = ", ".join([*(s.value for s in CaseStatus), StatusFilter.ARCHIVED, StatusFilter.ALL])
        raise InvariantViolationError(f"Status '{raw}' is not valid. Valid: {valid}.")
    return status


def transition_case(
    case: "Case",
    target: CaseStatus,
    reason: str = "",
    closed_by: str = "",
) -> "Case":
    """
    Transition a Case entity to a new status.
    Mutates case status and timestamps, returns the mutated case.
    Raises TransitionError if transition is disallowed.
    """
    if not can_transition(case.status, target):
        raise TransitionError(case.status, target, reason)

    now = now_utc()

    if target == CaseStatus.CLOSED:
        object.__setattr__(case, "closed_at", now)
        object.__setattr__(case, "closure_reason", strip_controls(reason).strip() if reason else None)
        object.__setattr__(case, "closed_by", strip_controls(closed_by).strip() if closed_by else None)
        case.status = CaseStatus.CLOSED
    elif target == CaseStatus.OPEN:
        object.__setattr__(case, "closed_at", None)
        object.__setattr__(case, "closure_reason", None)
        object.__setattr__(case, "closed_by", None)
        case.status = CaseStatus.OPEN
    else:
        case.status = target

    case.updated_at = now
    return case


class Case(BaseEntity):
    """Domain entity representing a forensic case."""

    number: str = Field(
        ..., min_length=1, max_length=MAX_CASE_NUMBER, description="Unique human-readable case identifier"
    )
    title: str = Field(..., min_length=1, max_length=MAX_TITLE, description="Brief descriptive title")
    lead_examiner: str = Field(
        ..., min_length=1, max_length=MAX_EXAMINER, description="Primary investigator identifier/name"
    )
    status: CaseStatus = Field(default=CaseStatus.OPEN)
    closed_at: datetime | None = None
    closed_by: str | None = None
    closure_reason: str | None = None
    description: str | None = None
    notes: str | None = None
    tags: list[str] = Field(default_factory=list)

    model_config = ConfigDict(
        frozen=False,
        validate_assignment=True,
    )

    def __setattr__(self, name: str, value: Any) -> None:
        """Enforce strict immutability for Case identity fields once assigned."""
        if name in ("id", "number") and hasattr(self, name):
            current = getattr(self, name, None)
            if current is not None and current != value:
                raise InvariantViolationError(f"Case {name} is strictly immutable once assigned.")
        super().__setattr__(name, value)

    @model_validator(mode="after")
    def validate_lifecycle_consistency(self) -> "Case":
        """Enforce domain invariants: non-closed cases carry no closure details; CLOSED cases have closed_at."""
        if self.status != CaseStatus.CLOSED:
            if self.closed_at is not None:
                raise InvariantViolationError(f"A case in {self.status.value} cannot have a closed_at timestamp.")
            if self.closure_reason is not None:
                raise InvariantViolationError(f"A case in {self.status.value} cannot have a closure_reason.")
            if self.closed_by is not None:
                raise InvariantViolationError(f"A case in {self.status.value} cannot have a closed_by examiner.")
        elif self.closed_at is None:
            raise InvariantViolationError("A CLOSED case must have a closed_at timestamp.")
        return self

    @field_validator("closed_at")
    @classmethod
    def validate_closed_at_utc(cls, v: datetime | None) -> datetime | None:
        """Validate that closed_at is converted to canonical UTC if present."""
        return require_utc(v)

    @field_validator("number")
    @classmethod
    def validate_number(cls, v: str) -> str:
        # Canonical form blocks traversal, glob metachars, homoglyphs, and case twins.
        return canonical_number(v)

    @field_validator("title")
    @classmethod
    def validate_title(cls, v: str) -> str:
        return _required_text(v, "Case title cannot be empty.")

    @field_validator("lead_examiner")
    @classmethod
    def validate_examiner(cls, v: str) -> str:
        return _required_text(v, "Lead examiner cannot be empty.")

    @field_validator("tags")
    @classmethod
    def validate_tags(cls, v: list[str]) -> list[str]:
        """Strip whitespace, lowercase, discard empty tags, deduplicate, cap 50 tags ×50 chars."""
        cleaned: list[str] = []
        for tag in v:
            stripped = strip_controls(tag).strip().lower()
            if not stripped or stripped in cleaned:
                continue
            if len(stripped) > MAX_TAG_LENGTH:
                raise InvariantViolationError(f"tag exceeds maximum length of {MAX_TAG_LENGTH} characters.")
            cleaned.append(stripped)
            if len(cleaned) > MAX_TAGS:
                raise InvariantViolationError(f"too many tags (max {MAX_TAGS}).")
        return cleaned

    @field_validator("description")
    @classmethod
    def validate_description(cls, v: str | None) -> str | None:
        return _validate_multiline(v, MAX_DESCRIPTION, "description")

    @field_validator("notes")
    @classmethod
    def validate_notes(cls, v: str | None) -> str | None:
        return _validate_multiline(v, MAX_NOTES, "notes")


CASE_TRACKED_FIELDS = ("title", "lead_examiner", "description", "notes", "tags")


class _TrackedCase(Protocol):
    title: str
    lead_examiner: str
    description: str | None
    notes: str | None
    tags: list[str]


def tracked_snapshot(case: _TrackedCase) -> dict[str, Any]:
    """5W1H field snapshot shared by service diffs and shell previews. Single source.

    Accepts the domain entity or its response DTO (same field names, duck-typed) so the
    domain layer never imports DTOs.
    """
    snapshot: dict[str, Any] = {}
    for field_name in CASE_TRACKED_FIELDS:
        value = getattr(case, field_name)
        snapshot[field_name] = list(value) if isinstance(value, list) else value
    return snapshot


def normalise_optional(value: str | None) -> str | None:
    """None and "" both mean empty. Single source for the normalisation rule."""
    return value or None


def changed_fields(before: dict[str, Any], after: dict[str, Any]) -> list[str]:
    """Field names whose snapshot values differ. Single source for diff detection."""
    return [k for k in dict.fromkeys((*before, *after)) if before.get(k) != after.get(k)]
