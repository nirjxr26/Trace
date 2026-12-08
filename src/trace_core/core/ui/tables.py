from typing import Any

from rich import box
from rich.table import Table
from rich.text import Text

from trace_core.core.ui.layout import (
    KV_WIDTH_COMPACT,
    KV_WIDTH_DEFAULT,
    MAX_TABLE_WIDTH,
    breakpoint_width,
    kv_width,
    page_rows,
    table_padding,
)
from trace_core.core.ui.terminal import console, get_rule_char
from trace_core.core.ui.theme import THEME_TOKENS


def _print_empty_message(empty_message: str) -> None:
    """Print standardized empty-collection notice shared by table renderers."""
    from rich.markup import escape

    console.print(f"\n[{THEME_TOKENS['muted']} italic]{escape(empty_message)}[/{THEME_TOKENS['muted']} italic]\n")


def _format_table_cells(row: list[Any]) -> list[Any]:
    """Coerce row cells to Text-or-string form shared by table renderers."""
    return [cell if isinstance(cell, Text) else str(cell) for cell in row]


_HEADER_BOXES: dict[str, box.Box] = {}


def _header_box(rule_char: str) -> box.Box:
    cached = _HEADER_BOXES.get(rule_char)
    if cached is None:
        cached = box.Box(f"    \n    \n{rule_char * 4}\n    \n    \n    \n    \n    \n")
        _HEADER_BOXES[rule_char] = cached
    return cached


def render_minimalist_table(
    title: str,
    columns: list[tuple[str, dict[str, Any]]],
    rows: list[list[Any]],
    empty_message: str = "No records found matching criteria.",
    total: int | None = None,
    show_count: bool = True,
    tight: bool = False,
) -> None:
    """Render streamlined table with a clean single-rule header and record count.

    tight=True hugs content instead of stretching to terminal width.
    """
    if not rows:
        _print_empty_message(empty_message)
        return

    bp, term_w = breakpoint_width()
    visible, hidden = page_rows(rows)
    shown = total if total is not None else len(rows)
    header_grid = Table.grid(expand=True)
    header_grid.add_column(justify="left")
    header_grid.add_column(justify="right")
    count_label = ""
    if show_count:
        count_label = f"{shown} records  " if bp != "XS" else f"{shown}  "
    header_grid.add_row(
        Text(f"  {title}", style=THEME_TOKENS["title"]),
        Text(count_label, style=THEME_TOKENS["muted"]),
    )

    header_box = _header_box(get_rule_char())

    table_kwargs: dict[str, Any] = {
        "box": header_box,
        "show_edge": False,
        "pad_edge": False,
        "padding": table_padding(bp),
        "border_style": THEME_TOKENS["border"],
        "expand": False,
    }
    if not tight:
        table_kwargs["width"] = max(20, min(term_w - 2, MAX_TABLE_WIDTH))
    table = Table(**table_kwargs)  # type: ignore[arg-type]
    for col_name, col_opts in columns:
        table.add_column(col_name, **col_opts)

    for row in visible:
        table.add_row(*_format_table_cells(row))

    console.print("")
    console.print(header_grid, width=max(20, min(term_w, MAX_TABLE_WIDTH + 2)))
    console.print("")
    console.print(table)
    if hidden:
        console.print(Text(f"  … {hidden} more (short screen — use --limit to page)", style=THEME_TOKENS["muted"]))
    console.print("")


def create_key_value_grid(
    rows: list[tuple[str, Any]],
    width: int = KV_WIDTH_DEFAULT,
    padding: tuple[int, int] = (0, 2),
) -> Table:
    """Construct a clean frameless key-value Table grid for layout assembly."""
    grid = Table.grid(padding=padding)
    grid.add_column(style=THEME_TOKENS["label"], width=width)
    grid.add_column(style=THEME_TOKENS["value"])
    for label, val in rows:
        if label == "":
            grid.add_row("", "")
        else:
            val_text = val if isinstance(val, Text) else Text(str(val))
            grid.add_row(f"  {label}", val_text)
    return grid


def create_dual_key_value_grid(
    rows: list[tuple[str, Any]],
    width: int = KV_WIDTH_COMPACT,
    padding: tuple[int, int] = (0, 3),
) -> Table:
    """Construct a 4-column balanced key-value Table grid (Key1, Val1, Key2, Val2) for wide viewports."""
    grid = Table.grid(padding=padding)
    grid.add_column(style=THEME_TOKENS["label"], width=width)
    grid.add_column(style=THEME_TOKENS["value"])
    grid.add_column(style=THEME_TOKENS["label"], width=width)
    grid.add_column(style=THEME_TOKENS["value"])

    # Clean out empty separator rows when laying out dual column
    clean_rows = [(k, v) for k, v in rows if k != ""]
    for i in range(0, len(clean_rows), 2):
        k1, v1 = clean_rows[i]
        v1_txt = v1 if isinstance(v1, Text) else Text(str(v1))
        if i + 1 < len(clean_rows):
            k2, v2 = clean_rows[i + 1]
            v2_txt = v2 if isinstance(v2, Text) else Text(str(v2))
            grid.add_row(f"  {k1}", v1_txt, f"  {k2}", v2_txt)
        else:
            grid.add_row(f"  {k1}", v1_txt, "", "")
    return grid


def render_key_value_grid(title: str | None, rows: list[tuple[str, Any]], width: int | None = None) -> None:
    """Render a clean frameless key-value grid with optional title."""
    bp, _ = breakpoint_width()
    w = width if width is not None else kv_width(bp)
    console.print("")
    if title:
        console.print(Text(f"  {title}\n", style=THEME_TOKENS["title"]))
    grid = create_key_value_grid(rows=rows, width=w, padding=table_padding(bp))
    console.print(grid)
    console.print("")
