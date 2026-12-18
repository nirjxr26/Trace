"""Renderers for plain, non-container exports."""

import csv
import html
import io
import json
import tempfile
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from typing import Any

_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def iter_jsonl(records: Iterable[Mapping[str, Any]]) -> Iterator[str]:
    for record in records:
        yield json.dumps(record, ensure_ascii=False) + "\n"


def iter_json(records: Iterable[Mapping[str, Any]]) -> Iterator[str]:
    iterator = iter(records)
    try:
        first = next(iterator)
    except StopIteration:
        yield "[]"
        return
    yield "[\n"
    yield _indent_json(first)
    for record in iterator:
        yield ",\n"
        yield _indent_json(record)
    yield "\n]"


def _indent_json(record: Mapping[str, Any]) -> str:
    text = json.dumps(record, ensure_ascii=False, indent=2)
    return "\n".join("  " + line for line in text.splitlines())


def iter_csv(rows: Iterable[Iterable[Any]], columns: Sequence[str]) -> Iterator[str]:
    yield _csv_line(columns)
    for row in rows:
        yield _csv_line(row)


def _csv_line(cells: Iterable[Any]) -> str:
    buffer = io.StringIO()
    csv.writer(buffer, lineterminator="\n").writerow([_csv_cell(cell) for cell in cells])
    return buffer.getvalue()


def render_jsonl(records: Iterable[Mapping[str, Any]]) -> str:
    return "".join(iter_jsonl(records))


def render_json(records: Iterable[Mapping[str, Any]]) -> str:
    return "".join(iter_json(records))


def render_csv(rows: Iterable[Iterable[Any]], columns: Sequence[str]) -> str:
    return "".join(iter_csv(rows, columns))


def _table(
    rows: Iterable[Mapping[str, Any]], render: Callable[[list[str], Iterator[dict[str, Any]]], Iterator[str]]
) -> Iterator[str]:
    columns: dict[str, None] = {}
    encode = json.JSONEncoder(ensure_ascii=False).encode
    decode = json.JSONDecoder().decode
    with tempfile.SpooledTemporaryFile(max_size=1024 * 1024, mode="w+t", encoding="utf-8", newline="\n") as spool:
        for row in rows:
            columns.update(dict.fromkeys(row))
            spool.write(encode(row) + "\n")
        spool.seek(0)
        yield from render(list(columns), (decode(line) for line in spool))


def iter_table_csv(rows: Iterable[Mapping[str, Any]]) -> Iterator[str]:
    return _table(
        rows, lambda columns, records: iter_csv(([row.get(key) for key in columns] for row in records), columns)
    )


def _html_table(columns: list[str], rows: Iterator[dict[str, Any]]) -> Iterator[str]:
    if columns:
        yield "<table>\n"
        yield (
            "<thead><tr>"
            + "".join(f"<th>{html.escape(column)}</th>" for column in columns)
            + "</tr></thead>\n<tbody>\n"
        )
        for row in rows:
            cells = "".join(f"<td>{html.escape(str(row.get(column, '')))}</td>" for column in columns)
            yield f"<tr>{cells}</tr>\n"
        yield "</tbody>\n</table>\n"


def iter_html(title: str, sections: Iterable[tuple[str, Iterable[Mapping[str, Any]]]]) -> Iterator[str]:
    parts = [
        "<!DOCTYPE html>",
        '<html lang="en">',
        "<head>",
        '<meta charset="utf-8">',
        f"<title>{html.escape(title)}</title>",
        "</head>",
        "<body>",
        f"<h1>{html.escape(title)}</h1>",
    ]
    yield "\n".join(parts) + "\n"
    for heading, rows in sections:
        yield f"<section>\n<h2>{html.escape(heading)}</h2>\n"
        yield from _table(rows, _html_table)
        yield "</section>\n"
    yield "</body>\n</html>"


def render_html(title: str, sections: Iterable[tuple[str, Sequence[Mapping[str, Any]]]]) -> str:
    return "".join(iter_html(title, sections))


def _csv_cell(value: Any) -> str:
    text = "" if value is None else str(value)
    if text.startswith(_FORMULA_PREFIXES):
        return "'" + text
    return text
