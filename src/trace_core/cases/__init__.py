"""Case management domain and application feature package (Subpart 1)."""

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from trace_core.cases.commands import case_app
    from trace_core.cases.domain import Case, CaseStatus
    from trace_core.cases.dto import CaseCreateDto, CaseFilterDto, CaseResponseDto, CaseUpdateDto
    from trace_core.cases.service import CaseService

__all__ = [
    "Case",
    "CaseCreateDto",
    "CaseFilterDto",
    "CaseResponseDto",
    "CaseService",
    "CaseStatus",
    "CaseUpdateDto",
    "case_app",
]

_LAZY = {
    "Case": ("trace_core.cases.domain", "Case"),
    "CaseCreateDto": ("trace_core.cases.dto", "CaseCreateDto"),
    "CaseFilterDto": ("trace_core.cases.dto", "CaseFilterDto"),
    "CaseResponseDto": ("trace_core.cases.dto", "CaseResponseDto"),
    "CaseService": ("trace_core.cases.service", "CaseService"),
    "CaseStatus": ("trace_core.cases.domain", "CaseStatus"),
    "CaseUpdateDto": ("trace_core.cases.dto", "CaseUpdateDto"),
    "case_app": ("trace_core.cases.commands", "case_app"),
}


def __getattr__(name: str) -> Any:
    target = _LAZY.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(target[0]), target[1])
    globals()[name] = value
    return value
