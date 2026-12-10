"""Renderers for plain, non-container exports."""

import csv
import html
import io
import json
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def render_jsonl(records: Iterable[Mapping[str, Any]]) -> str:
    return "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records)


def render_json(records: Iterable[Mapping[str, Any]]) -> str:
    return json.dumps(list(records), ensure_ascii=False, indent=2)


def render_csv(rows: Iterable[Iterable[Any]], columns: Sequence[str]) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow([_csv_cell(column) for column in columns])
    for row in rows:
        writer.writerow([_csv_cell(cell) for cell in row])
    return buffer.getvalue()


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
