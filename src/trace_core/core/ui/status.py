from typing import Any

from rich import box
from rich.panel import Panel
from rich.text import Text

from trace_core.core.ui.theme import THEME_HEX, THEME_TOKENS

_STATUS_STYLES: dict[str, tuple[str, str]] = {
    "OPEN": (THEME_TOKENS["status_open"], THEME_TOKENS["border_open"]),
    "UNDER_REVIEW": (THEME_TOKENS["status_review"], THEME_TOKENS["border_review"]),
    "CLOSED": (THEME_TOKENS["status_closed"], THEME_TOKENS["border_closed"]),
    "ARCHIVED": (THEME_TOKENS["status_archived"], THEME_TOKENS["border_archived"]),
    "ACTIVE": (THEME_TOKENS["record_active"], THEME_TOKENS["border_open"]),
    "VERIFIED": (THEME_TOKENS["status_open"], THEME_TOKENS["border_open"]),
    "FAILED": (THEME_TOKENS["status_archived"], THEME_TOKENS["border_archived"]),
    "QUARANTINED": (THEME_TOKENS["warning"], THEME_TOKENS["border_review"]),
}


def get_status_style_and_label(status: Any, is_deleted: bool = False) -> tuple[str, str, str]:
    """Return (label, text_style, border_color) for any status representation."""
    if is_deleted:
        return "ARCHIVED", THEME_TOKENS["status_archived"], THEME_HEX["red"]

    status_str = status.value if hasattr(status, "value") else str(status)
    status_upper = status_str.upper()

    style, border = _STATUS_STYLES.get(status_upper, (THEME_TOKENS["value"], THEME_TOKENS["border"]))
    label = "REVIEW" if status_upper == "UNDER_REVIEW" else status_upper.replace("_", " ")
    return label, style, border


def format_status_badge(status: Any, is_deleted: bool = False) -> Text:
    """Format a consistent color-coded status badge. Single label/style source."""
    label, style, _ = get_status_style_and_label(status, is_deleted)
    return Text(f"[{label}]", style=style)


_BADGE_MIN_WIDTH = 10
_BADGE_PADDING = 4


def render_status_badge_panel(status: Any, is_deleted: bool = False) -> Panel:
    """Reusable rounded status pill panel for dossier headers."""
    badge = format_status_badge(status, is_deleted)
    _, _, border = get_status_style_and_label(status, is_deleted)
    label = badge.plain.strip().strip("[]")
    width = max(_BADGE_MIN_WIDTH, len(label) + _BADGE_PADDING)
    return Panel(
        Text(f" {label} ", style=badge.style, justify="center"),
        box=box.ROUNDED,
        border_style=border,
        padding=(0, 0),
        width=width,
        expand=False,
    )
