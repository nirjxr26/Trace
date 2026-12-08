from typing import Any

from rich.text import Text

from trace_core.core.ui.terminal import console
from trace_core.core.ui.theme import THEME_HEX, THEME_TOKENS

GUTTER = "│ "


def step_line(status: Any, label: str, glyph: str | None = None) -> Text:
    """One step row: left gutter, status glyph, label. Shared by the CLI and the TUI.

    `status` is the state, and the colour is resolved from it. `glyph` exists only so an
    animating surface can supply the next spinner frame; every other caller leaves it
    None and gets the shared glyph for the status.

    This used to take a *glyph* and recover the state by searching the glyph table for a
    match. Two of the three call sites passed the state instead, so those rows rendered
    the literal enum name, and the reverse lookup could not tell FAILED from PENDING
    because they share a glyph.
    """
    from trace_core.updates.stages import stage_glyph, stage_token

    body = Text()
    body.append(GUTTER, style=THEME_HEX["muted"])
    body.append(f"{glyph or stage_glyph(status)} ", style=THEME_HEX[stage_token(status)])
    body.append(label)
    return body


def done_line() -> Text:
    """Closing line of a completed multi-step operation."""
    body = Text()
    body.append(GUTTER, style=THEME_HEX["muted"])
    body.append("Done", style="dim")
    return body


CLOSING_INDENT = "  "


def closing_line(glyph: str, message: str, token: str = "success") -> None:
    """One tinted closing line, indented to line up with the step rows above it."""
    from rich.markup import escape

    console.print(f"{CLOSING_INDENT}[{THEME_TOKENS[token]}]{glyph} {escape(message)}[/{THEME_TOKENS[token]}]")


def closing_block(glyph: str, message: str, hint: str | None = None, token: str = "success") -> None:
    """Closing line, an optional next action, and the blank line either surface ends on.

    The installers print this same shape by hand; this is the Python copy of it, so the
    update module and the installer cannot drift apart on spacing again.
    """
    closing_line(glyph, message, token)
    if hint:
        from rich.markup import escape

        console.print("")
        console.print(f"{CLOSING_INDENT}[{THEME_TOKENS['muted']}]{escape(hint)}[/{THEME_TOKENS['muted']}]")
    console.print("")
