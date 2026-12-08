"""Shared TUI widget behavior: scroll panes, table headers, cursor repaints.

One rule engine per behavior: dividers, header mounting, O(1) selection
repaint, cursor-to-item resolution.
"""

from __future__ import annotations

import io
from collections.abc import Callable, Sequence
from typing import Any

from rich.console import Console
from rich.text import Text
from textual import on
from textual.containers import Vertical, VerticalScroll
from textual.content import Content
from textual.coordinate import Coordinate
from textual.events import Resize
from textual.timer import Timer
from textual.widget import Widget
from textual.widgets import DataTable, Input, Static, TabbedContent
from thothspinner import MessageComponent, SpinnerComponent

from trace_core.core.ui.theme import THEME_HEX, THEME_TOKENS
from trace_core.tui.theme import table_head_text
from trace_core.updates.renderers import SHIMMER_HIGHLIGHT, SHIMMER_SPEED, SHIMMER_WIDTH


class SearchDebounce:
    def __init__(self, widget: Widget, delay: float = 0.25) -> None:
        self._widget = widget
        self._delay = delay
        self._timer: Timer | None = None
        self._callback: Callable[[], None] | None = None

    def schedule(self, callback: Callable[[], None]) -> None:
        self.cancel()
        self._callback = callback
        self._timer = self._widget.set_timer(self._delay, self._fire)

    def _fire(self) -> None:
        self._timer = None
        if self._callback is not None:
            self._callback()

    def flush(self) -> None:
        if self._timer is None:
            return
        self._timer.stop()
        self._timer = None
        self._fire()

    def cancel(self) -> None:
        if self._timer is not None:
            self._timer.stop()
            self._timer = None


class DossierScroll(VerticalScroll):
    """Scrollable dossier pane with live-width muted dividers. Single source."""

    def rule_width(self) -> int:
        from trace_core.core.ui.renderers import rule_width

        try:
            width = self.scrollable_content_region.width
        except Exception:
            width = 60
        return min(width, rule_width(width, 66))

    def divider(self) -> Text:
        """Muted rule sized to this pane. Recalculated on every render."""
        return Text("─" * self.rule_width(), style=THEME_TOKENS["border"])


def active_tab(view: Widget) -> str | None:
    tabs = list(view.app.query(TabbedContent))
    return tabs[0].active if tabs else None


def mount_header_table(view: Widget, table_id: str, header_id: str, columns: Sequence[tuple[str, int]]) -> DataTable:
    """Set the manual header row and fixed columns from one constant.

    Single source for the Cases/Audit left tables (header text lives outside
    the DataTable next to a full-width Rule, because box borders on
    .datatable--header are ignored by Textual).
    """
    view.query_one(f"#{header_id}", Static).update(table_head_text(list(columns)))
    table = view.query_one(f"#{table_id}", DataTable)
    if table.columns:
        return table
    for label, width in columns:
        table.add_column(label, width=width)
    return table


def repaint_selection(
    table: DataTable,
    old: int | None,
    new: int,
    row_cells: Callable[[int, bool], Sequence[Any]],
) -> None:
    """O(1) › repaint: touch the old and new rows only, so the arrow tracks the cursor.

    Single source for the Cases/Audit tables. Callers own the cursor state and
    pass a per-row cell builder; coordinates that are no longer valid are
    skipped, so a stale cursor never crashes the view.
    """
    if old == new:
        return
    count = table.row_count
    if old is not None and 0 <= old < count:
        for col, value in enumerate(row_cells(old, False)):
            coordinate = Coordinate(old, col)
            if table.is_valid_coordinate(coordinate):
                table.update_cell_at(coordinate, value)
    if 0 <= new < count:
        for col, value in enumerate(row_cells(new, True)):
            coordinate = Coordinate(new, col)
            if table.is_valid_coordinate(coordinate):
                table.update_cell_at(coordinate, value)


def selected_item[T](table: DataTable, items: Sequence[T]) -> T | None:
    """Cursor row to item, or None when nothing is selected. Single source."""
    idx = table.cursor_row
    if idx is None or idx >= len(items):
        return None
    return items[idx]


def matches_query(query: str, *values: str | None) -> bool:
    return any(query in (value or "").lower() for value in values)


class PagedTable(DataTable):
    """DataTable that reports vertical scrolling to a callback."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.on_scrolled: Callable[[], None] | None = None

    def watch_scroll_y(self, old_value: float, new_value: float) -> None:
        super().watch_scroll_y(old_value, new_value)
        if round(old_value) == round(new_value):
            return
        if self.on_scrolled is not None:
            self.on_scrolled()


_SPIN_RICH = Console(file=io.StringIO(), width=120, force_terminal=True, color_system="truecolor", legacy_windows=False)


def _thoth_parts(renderable: Any) -> list[str | tuple[str, str]]:
    parts: list[str | tuple[str, str]] = []
    for seg in _SPIN_RICH.render(renderable):
        style = seg.style
        color = style.color if style is not None else None
        if color is None or not isinstance(color.triplet, tuple):
            parts.append(seg.text)
            continue
        r, g, b = color.triplet
        parts.append((seg.text, f"#{r:02X}{g:02X}{b:02X}"))
    return parts


def _flat(parts: list[str | tuple[str, str]]) -> list[str | tuple[str, str]]:
    """Drop the newlines Rich puts at the end of each renderable so they share one line."""
    out: list[str | tuple[str, str]] = []
    for part in parts:
        if isinstance(part, tuple):
            text = part[0].replace("\n", "")
            if text:
                out.append((text, part[1]))
        else:
            text = part.replace("\n", "")
            if text:
                out.append(text)
    return out


class ThothSpinner(Static):
    """thothspinner's npm_dots glyph and shimmer band on one line, in a Textual widget.

    Textual cannot render Rich and does not interpret ANSI escapes, so each frame is taken
    from the component as Segments and rebuilt as Textual Content in a single assemble call.
    The base is the dim token and the band that sweeps through it is the title token.
    """

    def __init__(self, text: str = "", *, interval: float = 0.08, id: str | None = None) -> None:
        super().__init__(id=id)
        self._tick_timer: Timer | None = None
        self._interval = interval
        self._spinner = SpinnerComponent(color=THEME_HEX["muted"], interval=interval, speed=SHIMMER_SPEED)
        self._message = MessageComponent(
            action_words=[text],
            color=THEME_HEX["muted"],
            pinned_text=text,
            shimmer={"light_color": SHIMMER_HIGHLIGHT, "width": SHIMMER_WIDTH, "speed": SHIMMER_SPEED},
            suffix="",
        )

    def on_mount(self) -> None:
        self._tick_timer = self.set_interval(self._interval, self.tick)
        self.tick()

    def on_unmount(self) -> None:
        if self._tick_timer is not None:
            self._tick_timer.stop()
            self._tick_timer = None

    def tick(self) -> None:
        if not self.display:
            return
        parts = _flat(_thoth_parts(self._spinner)) + [" "] + _flat(_thoth_parts(self._message))
        self.update(Content.assemble(*parts, end=""))


class TablePane[T](Vertical):
    """Filterable list pane shared by the Cases/Audit tabs. Single source for the table.

    Subclasses declare the four ids and the column widths, then supply the item list,
    the per-row cells, and the detail render. Everything else — header mount, cursor
    repaint, selection, focus, and the search debounce — lives here so the two tabs
    cannot drift apart again.
    """

    TABLE_ID: str = ""
    HEADER_ID: str = ""
    DETAIL_ID: str = ""
    DETAIL_PANE_ID: str = ""
    SEARCH_ID: str = ""
    COLUMNS: Sequence[tuple[str, int]] = ()
    _detail_width: int | None = None

    def __init__(self) -> None:
        super().__init__()
        self._items: list[T] = []
        self._keys: list[str] = []
        self._search = SearchDebounce(self)
        self._last_cursor: int | None = None

    def row_cells(self, item: T, selected: bool) -> Sequence[Any]:
        raise NotImplementedError

    def render_detail(self) -> None:
        raise NotImplementedError

    def _table(self) -> DataTable:
        return self.query_one(f"#{self.TABLE_ID}", DataTable)

    def on_mount(self) -> None:
        mount_header_table(self, self.TABLE_ID, self.HEADER_ID, self.COLUMNS)
        active = active_tab(self)
        parent_id = getattr(self.parent, "id", None)
        if parent_id is None or active is None or parent_id == active:
            self.activate()

    def on_unmount(self) -> None:
        self._search.cancel()

    def activate(self) -> None:
        self.refresh_data()

    def search_changed(self) -> None:
        self.refresh_data()

    def focus_default(self) -> None:
        self._table().focus()

    def on_resize(self, event: Resize) -> None:
        if not self.DETAIL_PANE_ID:
            return
        width = self.query_one(f"#{self.DETAIL_PANE_ID}", DossierScroll).content_region.width
        if width == self._detail_width:
            return
        self._detail_width = width
        self.render_detail()

    def displayed_count(self) -> int:
        return len(self._items)

    def _update_header(self) -> None:
        from trace_core.tui.theme import header_with_count

        self.query_one(f"#{self.HEADER_ID}", Static).update(header_with_count(self.COLUMNS, self.displayed_count()))

    def fill_table(self, rows: Sequence[T], keys: Sequence[str]) -> None:
        """Replace the table body and restore the cursor onto the same row index.

        Same rows in the same order patch in place: clearing flashes an empty table
        and drops the cursor, which every unchanged refresh would then replay.
        """
        self._apply_rows(rows, keys)

    def _apply_rows(self, rows: Sequence[T], keys: Sequence[str], *, extend: bool = False) -> None:
        table = self._table()
        new_items = list(rows)
        new_keys = list(keys)
        patch = not extend and bool(new_keys) and new_keys == self._keys
        if extend:
            start = len(self._items)
            self._items.extend(new_items)
            self._keys.extend(new_keys)
        else:
            start = 0
            if not patch:
                self._items = new_items
                self._keys = new_keys
                table.clear()
        cursor = table.cursor_row if table.cursor_row is not None else 0
        for offset, item in enumerate(new_items):
            index = start + offset
            if patch:
                self._items[index] = item
            self._write_row(table, index, item, index == cursor)
        if not extend and self._items:
            table.move_cursor(row=min(cursor, len(self._items) - 1))
        self._last_cursor = table.cursor_row if table.cursor_row is not None else 0
        self._update_header()
        if not extend:
            self.render_detail()

    def _write_row(self, table: DataTable, index: int, item: T, selected: bool) -> None:
        cells = self.row_cells(item, selected)
        if index < table.row_count:
            for col, value in enumerate(cells):
                coordinate = Coordinate(index, col)
                if table.is_valid_coordinate(coordinate):
                    table.update_cell_at(coordinate, value)
            return
        table.add_row(*cells, key=self._keys[index])

    def clear_rows(self) -> None:
        self._apply_rows((), ())

    def refresh_data(self) -> None:
        raise NotImplementedError

    def append_rows(self, rows: Sequence[T], keys: Sequence[str]) -> None:
        """Extend the table body without clearing or moving the cursor."""
        if rows:
            self._apply_rows(rows, keys, extend=True)

    def _repaint_selection(self) -> None:
        table = self._table()
        if not self._items:
            return
        cursor = table.cursor_row if table.cursor_row is not None else 0
        repaint_selection(table, self._last_cursor, cursor, lambda idx, sel: self.row_cells(self._items[idx], sel))
        self._last_cursor = cursor

    def _selected(self) -> T | None:
        return selected_item(self._table(), self._items)

    @on(DataTable.RowHighlighted)
    def _highlighted(self, event: DataTable.RowHighlighted) -> None:
        if event.data_table.id == self.TABLE_ID:
            self._repaint_selection()
            self.render_detail()

    @on(DataTable.RowSelected)
    def _opened(self, event: DataTable.RowSelected) -> None:
        if event.data_table.id == self.TABLE_ID:
            self.query_one(f"#{self.DETAIL_ID}").focus()

    @on(Input.Changed)
    def _searched(self, event: Input.Changed) -> None:
        if event.input.id == self.SEARCH_ID:
            self._search.schedule(self.search_changed)

    def action_search(self) -> None:
        self.query_one(f"#{self.SEARCH_ID}", Input).focus()
