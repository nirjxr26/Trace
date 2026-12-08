"""Data Transfer Objects (DTOs) for Case operations."""

from datetime import datetime

from pydantic import Field

from trace_core.cases.domain import (
    MAX_CASE_NUMBER,
    MAX_DESCRIPTION,
    MAX_EXAMINER,
    MAX_NOTES,
    MAX_TAGS,
    MAX_TITLE,
    Case,
    CaseStatus,
    is_archived_filter,
)
from trace_core.core.dto import BaseCreateDto, BaseFilterDto, BaseResponseDto, BaseUpdateDto

_RECENT_LIMIT = 5


class CaseCreateDto(BaseCreateDto):
    """Input DTO for creating a new Case."""

    title: str = Field(..., min_length=1, max_length=MAX_TITLE)
    lead_examiner: str = Field(..., min_length=1, max_length=MAX_EXAMINER)
    number: str | None = Field(default=None, max_length=MAX_CASE_NUMBER)
    description: str | None = Field(default=None, max_length=MAX_DESCRIPTION)
    notes: str | None = Field(default=None, max_length=MAX_NOTES)
    tags: list[str] = Field(default_factory=list, max_length=MAX_TAGS)
    # Per-tag length is enforced by Case.validate_tags, the single source for the rule
    # (dto.py carried a second copy whose error strings had drifted from the domain's).


class CaseUpdateDto(BaseUpdateDto):
    """Input DTO for updating mutable fields of an existing Case."""

    title: str | None = Field(default=None, min_length=1, max_length=MAX_TITLE)
    lead_examiner: str | None = Field(default=None, min_length=1, max_length=MAX_EXAMINER)
    description: str | None = Field(default=None, max_length=MAX_DESCRIPTION)
    notes: str | None = Field(default=None, max_length=MAX_NOTES)
    tags: list[str] | None = Field(default=None, max_length=MAX_TAGS)


class CaseResponseDto(BaseResponseDto):
    """Standard serialized DTO representation of a Case."""

    number: str
    title: str
    lead_examiner: str
    status: CaseStatus
    closed_at: datetime | None = None
    closed_by: str | None = None
    closure_reason: str | None = None
    archived_at: datetime | None = None
    archived_by: str | None = None
    version: int = 1
    description: str | None = None
    notes: str | None = None
    tags: list[str] = Field(default_factory=list)

    @classmethod
    def from_domain(cls, case: Case) -> "CaseResponseDto":
        """Factory method to convert domain Case to DTO."""
        return cls.model_validate(case)


class CaseFilterDto(BaseFilterDto):
    """Query filters for listing cases."""

    status: CaseStatus | None = None
    recent: bool = False

    def with_recent(self) -> "CaseFilterDto":
        """Recent ordering keeps all filters; only order + page change. Single source."""
        return self.model_copy(update={"recent": True, "limit": _RECENT_LIMIT, "offset": 0})


def parse_tags(value: str | None) -> list[str] | None:
    """Parse comma-separated tag string into stripped non-empty list. None stays None."""
    if value is None:
        return None
    return [t.strip() for t in value.split(",") if t.strip()]


def archived_scope(raw_status: str | None, include_all: bool) -> tuple[bool, bool]:
    """(include_deleted, deleted_only) for a status filter. Single source for CLI and shell."""
    archived = is_archived_filter(raw_status)
    return (include_all or archived, archived and not include_all)
