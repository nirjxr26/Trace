from typing import Any

from rich import box
from rich.console import Group
from rich.panel import Panel
from rich.rule import Rule
from rich.table import Table
from rich.text import Text

from trace_core.core.ui.layout import (
    breakpoint_width,
    fit_text,
    kv_width,
    rule_line,
    split_hash,
    table_padding,
)
from trace_core.core.ui.tables import create_dual_key_value_grid, create_key_value_grid
from trace_core.core.ui.terminal import console
from trace_core.core.ui.theme import THEME_TOKENS


def _dossier_heading(
    header_prefix: str,
    identifier: str,
    title: str,
    subtitle: str | None,
    status_badge: Panel | Text | None,
    bp: str,
    term_w: int,
) -> Text:
    """Identity block: PREFIX id + badge / title / subtitle. Truncates on XS."""
    shown_title = fit_text(title, max(20, term_w - 6)) if bp == "XS" else title
    shown_sub = fit_text(subtitle, max(20, term_w - 4)) if subtitle and bp == "XS" else subtitle
    left_text = Text()
    left_text.append(f"  {header_prefix} ", style=THEME_TOKENS["title"])
    left_text.append(f"{identifier}  ", style=THEME_TOKENS["accent"])
    if status_badge:
        if isinstance(status_badge, Panel) and isinstance(status_badge.renderable, Text):
            raw = status_badge.renderable.plain.strip()
            style = status_badge.renderable.style or THEME_TOKENS["value"]
            left_text.append(f"[{raw}]", style=style)
        elif isinstance(status_badge, Text):
            left_text.append_text(status_badge)
        else:
            left_text.append(str(status_badge))
    left_text.append(f"\n  {shown_title}\n\n", style=THEME_TOKENS["value"])
    if shown_sub:
        left_text.append(f"  {shown_sub}", style=THEME_TOKENS["muted"])
    return left_text


def _render_dossier_sections(sections: list[tuple[str, str | None]], term_w: int) -> None:
    """Section blocks with narrow-terminal hash splitting."""
    for sec_title, sec_content in sections:
        console.print(Text(f"  {sec_title}", style=THEME_TOKENS["accent"]))
        if sec_content:
            # Break 64-char hashes cleanly into two 32-char lines on narrow terminals
            display_content = split_hash(sec_content, term_w)
        else:
            display_content = "--"
        console.print(
            Text(
                f"    {display_content}\n",
                style=THEME_TOKENS["value"] if sec_content else THEME_TOKENS["muted"],
            )
        )


def render_dossier(
    header_prefix: str,
    identifier: str,
    title: str,
    subtitle: str | None,
    status_badge: Panel | Text | None,
    fields: list[tuple[str, Any]],
    sections: list[tuple[str, str | None]] | None = None,
) -> None:
    """Render streamlined forensic dossier with clean whitespace and responsive layout."""
    bp, term_w = breakpoint_width()
    rule_str = rule_line(term_w)

    console.print("")
    console.print(_dossier_heading(header_prefix, identifier, title, subtitle, status_badge, bp, term_w))
    console.print("")
    console.print(Text(rule_str, style=THEME_TOKENS["border"]))

    if bp in ("LG", "XL"):
        details_grid = create_dual_key_value_grid(fields, width=16, padding=table_padding(bp))
    else:
        details_grid = create_key_value_grid(fields, width=kv_width(bp), padding=table_padding(bp))

    console.print(details_grid)
    console.print(Text(rule_str, style=THEME_TOKENS["border"]))

    if sections:
        _render_dossier_sections(sections, term_w)


def render_detail_header(prefix: str, identifier: str, title: str, meta: str | Text) -> None:
    """Single identity block shared by case/audit dossiers: PREFIX id / title / meta."""
    header = Text()
    header.append(f"  {prefix} ", style=THEME_TOKENS["title"])
    header.append(f"{identifier}  ", style=THEME_TOKENS["accent"])
    header.append(f"\n  {title}", style=THEME_TOKENS["value"])
    if isinstance(meta, Text):
        header.append("\n")
        header.append_text(meta)
    else:
        header.append(f"\n  {meta}", style=THEME_TOKENS["muted"])
    console.print("")
    console.print(header)
    console.print("")


def render_section_title(title: str, style: str | None = None) -> None:
    """Uppercase section header shared by dossier proof blocks (CHANGES/SELF-CHECK/…)."""
    console.print(Text(f"  {title}", style=style or THEME_TOKENS["accent"]))


def render_raw_tip(tip: str) -> None:
    """Closing pointer shared by detail views. Caller passes the full tip text."""
    console.print(f"[dim]Tip: {tip}[/dim]\n")


def render_entity_panel(
    title: str,
    fields: list[tuple[str, Any]],
    sections: list[tuple[str, str]] | None = None,
    border_style: str | None = None,
) -> None:
    """Generic reusable card/panel renderer with clean visual separation and breathing room."""
    bp, term_w = breakpoint_width()
    border = border_style or THEME_TOKENS["border_card"]
    grid = Table.grid(expand=True, padding=table_padding(bp))
    grid.add_column(style=THEME_TOKENS["label"], width=kv_width(bp))
    grid.add_column(style=THEME_TOKENS["value"], overflow="fold", max_width=max(20, term_w - 30))

    for label, val in fields:
        val_text = val if isinstance(val, Text) else Text(str(val))
        grid.add_row(f"{label}:", val_text)

    elements: list[Any] = [grid]

    if sections:
        for sec_title, sec_content in sections:
            if sec_content:
                elements.extend(
                    [
                        Text(""),
                        Rule(
                            title=f"[{THEME_TOKENS['section_title']}] {sec_title} [/{THEME_TOKENS['section_title']}]",
                            characters="-",
                            style=THEME_TOKENS["border_primary"],
                        ),
                    ]
                )
                elements.append(Text(sec_content, style=THEME_TOKENS["value"]))

    panel = Panel(
        Group(*elements),
        title=f"[{THEME_TOKENS['title_hero']}] {fit_text(title, max(20, term_w - 10))} [/{THEME_TOKENS['title_hero']}]",
        border_style=border,
        box=box.ROUNDED,
        padding=(0, 1) if bp == "XS" else (1, 3),
        expand=False,
        width=max(20, term_w - 2),
    )
    console.print("")
    console.print(panel)
    console.print("")
