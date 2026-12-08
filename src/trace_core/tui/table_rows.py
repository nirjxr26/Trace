from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

from textual.coordinate import Coordinate
from textual.widgets import DataTable


def write_row(table: DataTable, index: int, key: str, cells: Sequence[Any]) -> None:
    if index < table.row_count:
        for col, value in enumerate(cells):
            coordinate = Coordinate(index, col)
            if table.is_valid_coordinate(coordinate):
                table.update_cell_at(coordinate, value)
        return
    table.add_row(*cells, key=key)


def apply_rows[T](
    table: DataTable,
    items: list[T],
    keys: list[str],
    rows: Sequence[T],
    new_keys: Sequence[str],
    write: Callable[[int, T, bool], None],
    *,
    extend: bool = False,
) -> int:
    incoming = list(rows)
    incoming_keys = list(new_keys)
    patch = not extend and bool(incoming_keys) and incoming_keys == keys
    if extend:
        start = len(items)
        items.extend(incoming)
        keys.extend(incoming_keys)
    else:
        start = 0
        if not patch:
            items[:] = incoming
            keys[:] = incoming_keys
            table.clear()
    cursor = table.cursor_row if table.cursor_row is not None else 0
    for offset, item in enumerate(incoming):
        index = start + offset
        if patch:
            unchanged = items[index] == item
            items[index] = item
            if unchanged and index != cursor:
                continue
        write(index, item, index == cursor)
    if not extend and items:
        table.move_cursor(row=min(cursor, len(items) - 1))
    return table.cursor_row if table.cursor_row is not None else 0
