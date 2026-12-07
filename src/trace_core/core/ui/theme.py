"""Forensic workstation TUI theme tokens."""

from typing import Final

THEME_HEX: Final[dict[str, str]] = {
    # Surfaces
    "background": "#0C0C0C",
    "surface": "#0C0C0C",
    "surface_elevated": "#1C1C1E",
    "surface_active": "#252527",
    # Structural borders
    "border": "#303033",
    "border_card": "#262628",
    # Semantic accents
    "blue": "#60A5FA",
    "blue_deep": "#3B82F6",
    "green": "#4ADE80",
    "amber": "#FBBF24",
    "violet": "#A78BFA",
    "slate": "#A1A1AA",
    "red": "#FB7185",
    # Text — three whites, four muted, disabled
    "title": "#EEEEEE",
    "title_hero": "#EEEEEE",
    "value": "#EEEEEE",
    "label": "#C5CDD6",
    "muted": "#C5CDD6",
    "metadata": "#C5CDD6",
    "tag": "#C5CDD6",
    "disabled": "#535D6A",
    # Interaction
    "scrollbar": "#424247",
    "form_bg": "#111111",
}


def _bold(name: str) -> str:
    return f"bold {THEME_HEX[name]}"


THEME_TOKENS: Final[dict[str, str]] = {
    **THEME_HEX,
    "border_primary": THEME_HEX["blue_deep"],
    "title": _bold("title"),
    "title_hero": _bold("title_hero"),
    "accent": _bold("blue"),
    "section_title": _bold("blue"),
    "status_open": _bold("green"),
    "status_review": _bold("amber"),
    "status_closed": _bold("violet"),
    "status_archived": _bold("slate"),
    "border_open": THEME_HEX["green"],
    "border_review": THEME_HEX["amber"],
    "border_closed": THEME_HEX["violet"],
    "border_archived": THEME_HEX["slate"],
    "success": _bold("green"),
    "warning": _bold("amber"),
    "danger": _bold("red"),
    "record_active": _bold("green"),
}
