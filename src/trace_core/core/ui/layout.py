import math
import textwrap
from typing import Any, Final

from trace_core.core.ui.terminal import console, get_rule_char

# 4 Responsive Breakpoints:
# XS: Compact / Extra-Small (< 80 cols) — split panes, narrow windows, vertical stacking
# MD: Standard / Medium (80 to 119 cols) — classic 80-column standard terminal
# LG: Wide / Large (120 to 159 cols) — multi-column expanded view
# XL: Ultra-Wide (160+ cols) — full workstation dashboard
BREAKPOINTS: list[tuple[str, int, float]] = [
    ("XS", 0, 79),
    ("MD", 80, 119),
    ("LG", 120, 159),
    ("XL", 160, math.inf),
]

MAX_TABLE_WIDTH = 116

COLUMN_CASE_NUMBER = "Case #"


def _width(width: int | None = None) -> int:
    w = width if width is not None else console.width
    try:
        return int(w)
    except (TypeError, ValueError):
        return 80


def get_breakpoint(width: int | None = None) -> str:
    """Return responsive breakpoint name: XS (<80), MD (80-119), LG (120-159), XL (160+)."""
    w = _width(width)
    for name, lo, hi in BREAKPOINTS:
        if lo <= w <= hi:
            return name
    return "MD"


def breakpoint_width(width: int | None = None) -> tuple[str, int]:
    """Return (breakpoint_name, actual_width)."""
    resolved = _width(width)
    return get_breakpoint(resolved), resolved


def is_compact_height(height: int | None = None) -> bool:
    """Return True if terminal height is <= 24 rows (classic VT100 / short pane)."""
    h = height if height is not None else console.height
    try:
        return int(h) <= 24
    except Exception:
        return True


def fit_text(text: str, max_width: int) -> str:
    """Truncate text to max_width with ellipsis. Single source for previews/titles.

    `textwrap.shorten` breaks on word boundaries, so a single token wider than the
    budget - a Windows path, a part number - collapsed to a bare ellipsis and lost
    every character. Fall back to a hard cut when no word boundary fits.
    """
    if len(text) <= max_width:
        return text
    if max_width < 2:
        return text[:max_width]
    try:
        shortened = textwrap.shorten(text, width=max_width, placeholder="…")
    except Exception:
        shortened = ""
    if not shortened or shortened == "…":
        return text[: max_width - 1] + "…"
    return shortened


def rule_width(term_w: int, max_len: int = 66) -> int:
    """Single source for horizontal rule length. The four TUI copies had drifted
    to two different caps (66 and 60) and two different indents."""
    return max(20, min(max_len, term_w - 4))


def rule_line(term_w: int, max_len: int = 66) -> str:
    """Single source for horizontal rule length across banner/dossier/timeline."""
    return "  " + (get_rule_char() * rule_width(term_w, max_len))


def table_padding(bp: str) -> tuple[int, int]:
    """Single source for table padding: tight except XL workstation."""
    return (0, 2) if bp == "XL" else (0, 1)


KV_WIDTH_NARROW: Final[int] = 14
KV_WIDTH_DEFAULT: Final[int] = 19
KV_WIDTH_COMPACT: Final[int] = 16


def kv_width(
    bp: str,
    narrow: int = KV_WIDTH_NARROW,
    default: int = KV_WIDTH_DEFAULT,
    min_width: int = 0,
) -> int:
    """Single source for key-value label width: narrow on XS, never below min_width.

    min_width exists because two call sites wrapped this in `max(kv_width(bp), 16)`
    and a third in the same function did not, so the floor was a per-site decision.
    """
    width = narrow if bp == "XS" else default
    return max(width, min_width)


def is_compact_view(bp: str | None = None) -> bool:
    """Single source for compact decision: short height or XS width."""
    return is_compact_height() or (bp or get_breakpoint()) == "XS"


def title_max_width(bp: str, term_w: int) -> int | None:
    """Single source for title truncation budget per breakpoint. None means full."""
    if bp == "XS":
        return max(14, term_w - 32)
    if bp == "MD":
        return max(20, min(36, term_w - 56))
    if bp == "LG":
        return max(28, min(48, term_w - 62))
    return None


def page_rows(rows: list[list[Any]], limit: int = 10) -> tuple[list[list[Any]], int]:
    """Truncate rows on short terminals. Returns (visible, hidden_count)."""
    if is_compact_height() and len(rows) > limit:
        return rows[:limit], len(rows) - limit
    return rows, 0


def split_hash(value: str, term_w: int) -> str:
    """Split 64-char hashes on narrow terminals. Single source for dossiers."""
    text = value.strip() if isinstance(value, str) else str(value)
    if term_w < 70 and len(text) == 64 and " " not in text:
        return f"{text[:32]}\n    {text[32:]}"
    return text
