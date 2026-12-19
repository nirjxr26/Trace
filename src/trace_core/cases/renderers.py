"""Case-specific presentation and TUI formatting components."""

from collections.abc import Callable
from typing import Any

from rich.text import Text

from trace_core.cases.domain import CaseStatus
from trace_core.cases.dto import CaseResponseDto
from trace_core.core.ui.renderers import (
    COLUMN_CASE_NUMBER,
    breakpoint_width,
    console,
    format_india_datetime,
    format_india_table_time,
    get_status_style_and_label,
    plural,
    render_minimalist_table,
    render_output,
    render_success,
    rule_line,
    safe_text,
    sanitize_terminal,
)
from trace_core.core.ui.theme import THEME_TOKENS

_CASE_NUMBER_COL = (COLUMN_CASE_NUMBER, {"style": THEME_TOKENS["accent"], "no_wrap": True, "max_width": 16})
_STATUS_COL = ("Status", {"justify": "left", "no_wrap": True, "max_width": 10})
_EXAMINER_COL = ("Examiner", {"style": THEME_TOKENS["label"], "overflow": "ellipsis", "max_width": 14})
_EXAMINER_WIDE_COL = ("Examiner", {**_EXAMINER_COL[1], "max_width": 16})
_OPENED_COL = ("Opened", {"style": THEME_TOKENS["muted"], "no_wrap": True, "max_width": 14})
_TAGS_COL = ("Tags", {"style": THEME_TOKENS["tag"], "overflow": "ellipsis", "max_width": 20})


def _case_number_cell(c: CaseResponseDto, active_number: str | None) -> Text:
    is_active = bool(active_number) and c.number == active_number
    cell = Text(f"{'● ' if is_active else '  '}{sanitize_terminal(c.number)}", style=THEME_TOKENS["accent"])
    if is_active:
        cell.stylize("bold")
    return cell


def _case_status_cell(c: CaseResponseDto) -> Text:
    label, style, _ = get_status_style_and_label(c.status, c.is_deleted)
    return Text(label, style=style)


def _case_tags_cell(c: CaseResponseDto) -> Text:
    tags = " ".join(f"#{t}" for t in c.tags[:2]) if c.tags else "-"
    return Text(sanitize_terminal(tags), style=THEME_TOKENS["tag"])


def _case_table_specs(
    bp: str, term_w: int, active_number: str | None
) -> list[tuple[str, dict[str, Any], Callable[[CaseResponseDto], Any]]]:
    """Single source for case columns and cells. XS 3-col, narrow MD 4-col, wide 5-col, XL 6-col."""
    from trace_core.core.ui.renderers import title_max_width

    title_opts: dict[str, Any] = {"style": THEME_TOKENS["value"], "overflow": "ellipsis"}
    title_width = title_max_width(bp, term_w)
    if title_width is not None:
        title_opts["max_width"] = title_width

    number = (_CASE_NUMBER_COL[0], _CASE_NUMBER_COL[1], lambda c: _case_number_cell(c, active_number))
    title = ("Title", title_opts, lambda c: safe_text(c.title or "Untitled"))
    examiner_col = _EXAMINER_WIDE_COL if bp == "XL" else _EXAMINER_COL
    examiner = (examiner_col[0], examiner_col[1], lambda c: safe_text(c.lead_examiner or "-"))
    status = (_STATUS_COL[0], _STATUS_COL[1], _case_status_cell)
    opened = (_OPENED_COL[0], _OPENED_COL[1], lambda c: format_india_table_time(c.opened_at))
    tags = (_TAGS_COL[0], _TAGS_COL[1], _case_tags_cell)

    if bp == "XS":
        return [number, title, status]
    specs = [number, title, examiner, status]
    if bp in ("MD", "LG") and term_w < 100:
        return specs
    specs.append(opened)
    if bp == "XL":
        specs.append(tags)
    return specs


def _group_cases(cases: list[CaseResponseDto]) -> tuple[dict[str, list[CaseResponseDto]], list[str]]:
    """Group by middle code CR/NR/CLI, original order inside group, CR first then alphabetical."""
    from trace_core.core.cli.completion import group_by_prefix

    grouped, order = group_by_prefix(cases)
    order.sort(key=lambda p: (0 if p == "CR" else 1, p))
    return grouped, order


def render_case_table(cases: list[CaseResponseDto], active_number: str | None = None) -> None:
    """Render streamlined table grouped by middle code CR/NR/CLI with space between groups. Responsive XS-XL."""
    bp, term_w = breakpoint_width()
    specs = _case_table_specs(bp, term_w, active_number)
    columns = [(header, opts) for header, opts, _ in specs]
    grouped, order = _group_cases(cases)
    rows: list[list[Any]] = []
    for idx, pref in enumerate(order):
        if idx > 0:
            # blank separator — width matches columns
            rows.append(["" for _ in columns])  # type: ignore[list-item]
        for c in grouped[pref]:
            rows.append([cell(c) for _, _, cell in specs])

    render_minimalist_table(
        title="Forensic Cases",
        columns=columns,
        rows=rows,
        empty_message="No cases found. Run 'case create' to add one.",
        total=len(cases),
    )


def _local_only(dt: Any) -> str:
    """Dossier timestamp: local time only, date and time separated by a middle dot.

    RULE 05 — the UTC duplicate told the examiner nothing they could act on, and every
    forensic timestamp arrived doubled. UTC is still the stored value (§14.4) and is still
    in `--output json`, which is where an examiner verifies a record rather than reads one.

    The separator is added here rather than in `format_india_datetime` because that
    formatter is shared with the audit dossier and both TUI screens; the owner asked for
    this in the case dossier only, so the shared formatter is left alone.
    """
    formatted = format_india_datetime(dt)
    if formatted == "-":
        return formatted
    date_part, _, time_part = formatted.partition(" ")
    return f"{date_part} · {time_part}"


def _case_dossier_fields(case: CaseResponseDto) -> list[tuple[str, Any]]:
    """Metadata rows for the dossier grid. Optional closure/archive rows appended when present."""

    tags = "  ".join(f"#{t}" for t in case.tags) if case.tags else "—"
    fields: list[tuple[str, Any]] = [
        ("Lead Examiner", sanitize_terminal(case.lead_examiner or "None")),
        ("Opened", _local_only(case.opened_at)),
        ("Updated", _local_only(case.updated_at)),
        ("Closed", _closed_value(case)),
    ]
    if case.closed_by:
        fields.append(("Closed By", sanitize_terminal(case.closed_by)))
    if case.closure_reason:
        fields.append(("Closure Reason", sanitize_terminal(case.closure_reason)))
    if case.archived_at:
        fields.append(("Archived At", format_india_datetime(case.archived_at)))
    if case.archived_by:
        fields.append(("Archived By", sanitize_terminal(case.archived_by)))
    # RULE 04 — tags close the block; the blank separator before them was a group break
    # where there was only one group left.
    fields.append(
        ("Tags", Text(sanitize_terminal(tags), style=THEME_TOKENS["tag"] if case.tags else THEME_TOKENS["muted"]))
    )
    return fields


def _render_case_devices(device_rows: list[dict[str, Any]] | None, divider: Text) -> None:
    """LINKED DEVICE block mirroring the TUI dossier: current links plus dimmed
    ledger-surviving history. None means unreadable (already announced), [] means none."""
    if not device_rows:
        return
    from trace_core.core.ui.renderers import console, render_section_title

    render_section_title("LINKED DEVICE")
    for row in device_rows:
        style = "" if row["current"] else THEME_TOKENS["muted"]
        console.print(Text(f"    {sanitize_terminal(str(row['heading']))}", style=style))
        if row["label"]:
            console.print(
                Text.assemble(
                    (f"    {'Label':<10}", THEME_TOKENS["muted"]), (sanitize_terminal(str(row["label"])), style)
                )
            )
    console.print(divider)


def _history_device_name(event: Any, device_names: dict[str, str]) -> str | None:
    from trace_core.audit.events import parse_details
    from trace_core.devices.renderers import display_node

    details = parse_details(getattr(event, "payload_json", "") or "")
    if not details:
        return None
    label = details.get("label")
    if label:
        return sanitize_terminal(str(label))
    node = details.get("node")
    if not node:
        return None
    return device_names.get(str(node)) or sanitize_terminal(display_node(str(node)))


def _render_case_history(
    case: CaseResponseDto,
    events: list[Any] | None,
    divider: Text,
    device_names: dict[str, str] | None = None,
) -> None:
    """HISTORY proof block: newest 5 ledger events with a pointer to the full timeline."""
    if not events:
        return
    from trace_core.audit.renderers import short_action_label
    from trace_core.core.ui.renderers import console, format_ledger_time, render_section_title

    names = device_names or {}
    count = plural(len(events), "event")
    render_section_title(f"HISTORY · {count}")
    for e in events[:5]:
        device = _history_device_name(e, names)
        suffix = f" · {device}" if device else ""
        console.print(
            Text(
                f"    {format_ledger_time(e.ts)}  {short_action_label(e.action)}{suffix} · {sanitize_terminal(e.actor)}"
            )
        )
    if len(events) > 5:
        console.print(
            Text(
                f"    … and older in `audit show --case {sanitize_terminal(case.number)}`", style=THEME_TOKENS["muted"]
            )
        )
    console.print(divider)


def render_case_detail(
    case: CaseResponseDto, events: list[Any] | None = None, device_rows: list[dict[str, Any]] | None = None
) -> None:
    """Forensic case dossier in the audit-detail language: identity block, grouped
    metadata, DESCRIPTION/NOTES sections, and a HISTORY proof block."""
    from trace_core.core.ui.renderers import (
        console,
        create_key_value_grid,
        kv_width,
        render_detail_header,
        render_section_title,
        table_padding,
    )

    label, style, _ = get_status_style_and_label(case.status, case.is_deleted)

    render_detail_header(
        "CASE",
        sanitize_terminal(case.number),
        sanitize_terminal(case.title or "Untitled Case"),
        Text.assemble((f"  {label} · ", style), (f"Opened {_local_only(case.opened_at)}", THEME_TOKENS["muted"])),
    )

    fields = _case_dossier_fields(case)
    bp, term_w = breakpoint_width()
    # One rhythm for the whole dossier: divider, section title, its rows, divider. The
    # blank line that used to sit between a divider and the title below it meant every
    # section started a row late, so the stack read as loose rather than grouped; the
    # divider alone already separates the sections, so the gap is redundant padding.
    divider = Text(rule_line(term_w), style=THEME_TOKENS["border"])
    console.print(divider)

    console.print(create_key_value_grid(fields, width=kv_width(bp, min_width=16), padding=table_padding(bp)))
    console.print(divider)

    for section_title, section_body in (("DESCRIPTION", case.description), ("NOTES", case.notes)):
        if not (section_body and section_body.strip()):
            continue
        render_section_title(section_title)
        console.print(Text(f"    {sanitize_terminal(section_body.strip())}", style=THEME_TOKENS["value"]))
        console.print(divider)

    _render_case_devices(device_rows, divider)
    device_names = {str(row["node"]): str(row["heading"]) for row in device_rows or []}
    _render_case_history(case, events, divider, device_names)
    _render_case_next(case)


def _render_case_next(case: CaseResponseDto) -> None:
    """NEXT ACTIONS block: one copy-pasteable command per line, each legal for this case.

    RULE 10 — a dossier that ends in silence leaves the user guessing. But a next-step
    line is worse than silence if it advertises a command that raises: `update_case`
    rejects a CLOSED case outright and `_VALID_TRANSITIONS[CLOSED]` is empty (§14.3), so a
    sealed case gets the read-only evidence path only, never the mutation paths.

    Vertical rather than `a → b → c` on one line: the arrow chain ran past the right edge
    on a narrow pane and truncated mid-command, and stacking keeps each command intact and
    individually selectable. The `--output json` step moved here from the old `Tip:` line —
    it is the same class of command as the others, and splitting raw access into a separate
    dim sentence was what made the ending feel arbitrary.
    """
    from trace_core.core.ui.renderers import console, render_section_title

    number = sanitize_terminal(case.number)
    read_steps = [f"audit show --case {number}", f"case show {number} --output json"]
    steps = (
        read_steps if case.status == CaseStatus.CLOSED else [f"case edit {number}", f"case close {number}", *read_steps]
    )

    render_section_title("NEXT ACTIONS")
    for step in steps:
        console.print(Text(f"    → {step}", style=THEME_TOKENS["muted"]))
    console.print("")


def _closed_value(case: CaseResponseDto) -> Any:
    """Closed timestamp, or an active marker. Single source for the dossier."""
    if not case.closed_at:
        return Text("—  (case is active)", style=THEME_TOKENS["muted"])
    return _local_only(case.closed_at)


def render_case(
    case: CaseResponseDto,
    output: str = "table",
    events: list[Any] | None = None,
    device_rows: list[dict[str, Any]] | None = None,
) -> None:
    """Render a single case in table dossier or raw JSON form."""
    render_output(output, case, lambda: render_case_detail(case, events, device_rows))


def render_cases(cases: list[CaseResponseDto], output: str = "table", active_number: str | None = None) -> None:
    """Render a case collection in minimalist table or raw JSON form."""
    render_output(output, cases, lambda: render_case_table(cases, active_number=active_number))


def render_acquired_image(operation: Any, manifest: dict[str, Any] | None = None) -> None:
    """Success block shared by the CLI and shell acquisition paths."""
    from trace_core.imaging.paths import bad_regions_from_payload

    regions = bad_regions_from_payload(manifest) if manifest else ()
    if regions:
        damaged = sum(region.length for region in regions)
        render_success(f"Image readback matched for operation {operation.id}; {damaged} bytes were unreadable.")
        console.print(f"  Damage    {len(regions)} region(s), {damaged} bytes zero-filled")
    else:
        render_success(f"Image byte-verified for operation {operation.id}.")
    mode = operation.blocker_mode.value
    label = {
        "DIRECT": "DIRECT · NOT EVIDENTIARY · live source may change",
        "HARDWARE": "HARDWARE ATTESTED",
        "SOFTWARE": "SOFTWARE ONLY · NOT EVIDENTIARY",
    }.get(mode, "No hardware attestation")
    console.print(f"  Blocker   {label}")
    console.print(f"  Gate      {getattr(operation, 'source_protection', None) or 'Unavailable'}")
    if not manifest:
        console.print("  Damage    Unavailable")
    console.print(f"  SHA-256   {operation.acquisition_sha256}")
    console.print(f"  Bytes     {operation.copied_bytes}")
    console.print(f"  Image     {operation.image_relpath}")
    console.print(f"  Manifest  {operation.manifest_relpath}")
