"""Textual theme mapped from the forensic workstation tokens. Single source: core/ui/theme."""

from collections.abc import Sequence
from typing import Any

from rich.text import Text
from textual.theme import Theme

from trace_core.core.ui.status import get_status_style_and_label
from trace_core.core.ui.text import plural
from trace_core.core.ui.theme import THEME_HEX, THEME_TOKENS

TRACE_THEME = Theme(
    name="trace",
    primary=THEME_HEX["blue"],
    secondary=THEME_HEX["blue_deep"],
    warning=THEME_HEX["amber"],
    error=THEME_HEX["red"],
    success=THEME_HEX["green"],
    accent=THEME_HEX["blue"],
    foreground=THEME_HEX["value"],
    background=THEME_HEX["background"],
    surface=THEME_HEX["surface"],
    panel=THEME_HEX["border_card"],
    dark=True,
    variables={
        "muted": THEME_HEX["muted"],
        "tag": THEME_HEX["tag"],
        "surface-active": THEME_HEX["surface_active"],
        "surface-elevated": THEME_HEX["surface_elevated"],
        "palette-active": THEME_HEX["surface_active"],
        "palette-bar": THEME_HEX["blue"],
        "violet": THEME_HEX["violet"],
        "scrollbar": THEME_HEX["scrollbar"],
        "form-bg": THEME_HEX["form_bg"],
    },
)


def _status_parts(status: Any, is_deleted: bool = False) -> tuple[str, str]:
    label, style, _border = get_status_style_and_label(status, is_deleted)
    return label, style


def status_label(status: Any, is_deleted: bool = False) -> str:
    """Single source for the status label, including the review abbreviation."""
    return _status_parts(status, is_deleted)[0]


def status_style(status: Any, is_deleted: bool = False) -> str:
    """Single source for the status colour."""
    return _status_parts(status, is_deleted)[1]


def status_text(status: Any, is_deleted: bool = False) -> Text:
    """Single source for TUI status rendering. Delegates to the terminal's resolver."""
    label, style = _status_parts(status, is_deleted)
    return Text(label, style=style)


SELECT_PREFIX = "› "
UNSELECTED_PREFIX = "  "

DOT_OK = THEME_HEX["green"]
DOT_BAD = THEME_HEX["red"]


def dot_line(ok: bool, label: str) -> Text:
    """Single source for ●/× status lines. Never color-only: glyph differs too."""
    glyph = "● " if ok else "× "
    body = Text()
    body.append(glyph, style=DOT_OK if ok else DOT_BAD)
    body.append(label)
    return body


def _integrity_scope(checked: int, sampled: int | None) -> str:
    return f" of {sampled}" if sampled is not None and sampled > checked else ""


def integrity_line(verified: bool | None, checked: int = 0, *, sampled: int | None = None) -> Text:
    """Single source for Cases/Audit integrity summary. Hashes live in Integrity tab only.

    `verified=None` means the check could not run at all. It must not render as Verified:
    an unreadable ledger and an empty loop both used to leave the flag True, so a total
    outage showed a green tick.

    `sampled` is the total the check drew from when `checked` is a subset. The line then
    names the window instead of implying the whole history was covered.
    """
    if verified is None:
        return dot_line(False, "Couldn't verify · ledger unavailable")
    if not verified:
        return dot_line(False, "Mismatch")
    if checked == 0:
        return dot_line(True, "No records to verify")
    return dot_line(
        True, f"{plural(checked, 'newest record')}{_integrity_scope(checked, sampled)} checked · all matched"
    )


def detail_placeholder(has_rows: bool, empty_message: str) -> Text:
    """Detail-pane placeholder shared by Cases/Audit: empty-list message vs select hint."""
    return Text(empty_message if not has_rows else "Select an entry…", style=THEME_TOKENS["muted"])


def table_head_text(columns: list[tuple[str, int]]) -> str:
    """Manual header row aligned to fixed DataTable widths. Single source.

    Measured geometry (ruler probe): width = content width, each column adds
    1 cell padding on BOTH sides, so separators are 2 spaces and text starts
    at 1 + cumulative(width + 2). Used because box borders on
    .datatable--header are ignored by Textual (proven by probe).
    """
    return (" " + "  ".join(label.ljust(width) for label, width in columns)).rstrip()


def header_with_count(columns: Sequence[tuple[str, int]], count: int, total: int | None = None) -> str:
    """Header row plus the `· N` count suffix. Single source for the two views
    that each assembled this separately in on_mount and again on refresh."""
    head = table_head_text(list(columns))
    span = 1 + sum(width for _, width in columns) + 2 * (len(columns) - 1)
    suffix = f"· {count} of {total}" if total is not None and total > count else f"· {count}"
    gap = min(2, max(0, span - len(head) - len(suffix)))
    return f"{head}{' ' * gap}{suffix}"
