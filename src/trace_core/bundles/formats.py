"""Renderers for plain, non-container exports."""

import csv
import html
import io
import json
from collections.abc import Iterable, Iterator, Mapping, Sequence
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


def render_html(title: str, sections: Iterable[tuple[str, Sequence[Mapping[str, Any]]]]) -> str:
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
    for heading, raw_rows in sections:
        rows = list(raw_rows)
        parts.append("<section>")
        parts.append(f"<h2>{html.escape(heading)}</h2>")
        if rows:
            columns = list(dict.fromkeys(key for row in rows for key in row))
            parts.append("<table>")
            parts.append(
                "<thead><tr>" + "".join(f"<th>{html.escape(str(column))}</th>" for column in columns) + "</tr></thead>"
            )
            parts.append("<tbody>")
            for row in rows:
                cells = "".join(f"<td>{html.escape(str(row.get(column, '')))}</td>" for column in columns)
                parts.append(f"<tr>{cells}</tr>")
            parts.append("</tbody>")
            parts.append("</table>")
        parts.append("</section>")
    parts.extend(["</body>", "</html>"])
    return "\n".join(parts)


def _csv_cell(value: Any) -> str:
    text = "" if value is None else str(value)
    if text.startswith(_FORMULA_PREFIXES):
        return "'" + text
    return text
