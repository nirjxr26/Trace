from typing import Any

from trace_core.core.ui.terminal import sanitize_terminal


def format_field_name(field: Any) -> str:
    """`lead_examiner` → `Lead Examiner`.

    Field names reach the reader as prose in the audit timeline (`Changed: Title, Lead
    Examiner`) and in the edit review gate, where a bare `lead_examiner` reads as a bug
    rather than a list. One source so the two views cannot disagree on what a field is
    called.
    """
    return sanitize_terminal(str(getattr(field, "value", field)).replace("_", " ").title())


def plural(count: int, word: str) -> str:
    """`3 events` / `1 event`. Single source for the count labels in three renderers."""
    return f"{count} {word}" + ("s" if count != 1 else "")
