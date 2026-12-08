import json
from typing import Any

from trace_core.core.ui.layout import breakpoint_width, fit_text
from trace_core.core.ui.terminal import console, get_arrow_char, get_error_icon, get_success_icon
from trace_core.core.ui.theme import THEME_TOKENS


def render_output(output: str, json_data: Any, table_fn: Any) -> None:
    """JSON-vs-table dispatch single source. table_fn is a zero-arg closure."""
    if output.lower() == "json":
        render_json(json_data)
    else:
        table_fn()


def render_json(data: Any) -> None:
    """Print clean formatted JSON to console with breathing room.

    `soft_wrap` is required, not cosmetic: Rich hard-wraps at the console width, which
    inserts a newline inside a JSON string and makes `--output json` unparseable for any
    line longer than the terminal. That mode exists so a record can be machine-verified.
    """
    console.print("")
    if hasattr(data, "model_dump_json"):
        console.print(data.model_dump_json(indent=2), soft_wrap=True)
    elif isinstance(data, list) and data and hasattr(data[0], "model_dump"):
        payload = [item.model_dump(mode="json") if hasattr(item, "model_dump") else item for item in data]
        console.print(json.dumps(payload, indent=2, default=str), soft_wrap=True)
    else:
        console.print(json.dumps(data, indent=2, default=str), soft_wrap=True)
    console.print("")


def render_success(message: str) -> None:
    """Single source for success confirmations. Caller passes plain text only."""
    from rich.markup import escape

    console.print("")
    console.print(f"  [{THEME_TOKENS['success']}]{get_success_icon()} {escape(message)}[/{THEME_TOKENS['success']}]")
    console.print("")


def render_error_card(title: str, message: str, remediation: str | None = None) -> None:
    """Render a clean, frameless error notice with immediate focal point and actionable tip."""
    from rich.markup import escape

    bp, term_w = breakpoint_width()
    icon = get_error_icon()
    arrow = get_arrow_char()
    pad = "  " if bp == "XS" else "    "
    shown_title = fit_text(title, max(20, term_w - 6)) if bp == "XS" else title

    console.print("")
    console.print(f"  [{THEME_TOKENS['danger']}]{icon} {escape(shown_title)}[/{THEME_TOKENS['danger']}]")
    console.print("")
    console.print(f"{pad}[{THEME_TOKENS['value']}]{escape(message)}[/{THEME_TOKENS['value']}]")
    if remediation:
        console.print(
            f"{pad}[{THEME_TOKENS['muted']}]{arrow}[/{THEME_TOKENS['muted']}] [{THEME_TOKENS['warning']}]{escape(remediation)}[/{THEME_TOKENS['warning']}]"
        )
    console.print("")
