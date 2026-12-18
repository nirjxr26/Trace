"""Modal forms for case mutations. Same confirms as CLI: typed number for destructive.

Every modal backs out on Esc with cancel semantics. Scrollable bodies keep buttons
reachable on short terminals.
"""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from rich.text import Text
from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.events import Click, Key
from textual.message import Message
from textual.screen import ModalScreen
from textual.widgets import Button, Checkbox, Input, Label, ListItem, ListView, Static

from trace_core.core.ui.renderers import sanitize_terminal
from trace_core.tui.design.css import MODAL_CSS_PREFIX, PALETTE_CSS, PALETTE_LIST_SELECTOR
from trace_core.tui.design.text import kv_row
from trace_core.tui.design.tokens import LABEL_SM
from trace_core.tui.design.widgets import FlatButton, ModalFrame
from trace_core.tui.theme import DOT_BAD, DOT_OK, SELECT_PREFIX
from trace_core.tui.widgets import SearchDebounce

if TYPE_CHECKING:
    from trace_core.bundles.receipt import BundleReceipt, BundleVerdict
    from trace_core.bundles.selection import BundleQuery
    from trace_core.core.database.session import DatabaseSessionManager

ESCAPES: list[Binding | tuple[str, str] | tuple[str, str, str]] = [("escape", "dismiss_cancel", "Back")]
CASE_PICK_LIST_SELECTOR = "#case-pick-list"
_FILTER_FIELDS: tuple[tuple[str, str], ...] = (
    ("action", "Action"),
    ("actor", "Actor"),
    ("device_serial", "Device serial"),
    ("since", "Since (ISO 8601)"),
    ("until", "Until (ISO 8601)"),
    ("from_seq", "From seq"),
    ("to_seq", "To seq"),
)


class _BaseModal(ModalScreen):
    """Centered, Esc-dismissable, round-bordered. Single source for all modals."""

    # Copied per class: assigning the shared list by reference meant an append on one
    # subclass mutated every other modal's bindings.
    BINDINGS = list(ESCAPES)

    def action_dismiss_cancel(self) -> None:
        self.dismiss(None)


@dataclass(frozen=True)
class _Field:
    key: str
    label: str
    create: bool = True
    edit: bool = True
    required: bool = False


CASE_FIELDS: tuple[_Field, ...] = (
    _Field("title", "Title *", required=True),
    _Field("examiner", "Lead examiner *", required=True),
    _Field("number", "Number (blank = auto)", edit=False),
    _Field("tags", "Tags (comma-separated)"),
    _Field("reason", "Reason (why)", create=False),
    _Field("description", "Description"),
    _Field("notes", "Notes"),
)


class CaseForm(_BaseModal):
    """Create/edit form. Returns field values or None on cancel."""

    CSS = (
        MODAL_CSS_PREFIX
        + """
    CaseForm { align: center middle; }
    #case-form { width: 76; height: auto; max-height: 90%; border: none; background: $elevated; padding: 0; }
    #case-form #case-heading { width: 1fr; height: auto; padding: 1 3; color: $accent; text-style: bold; background: $form-bg; content-align: left middle; margin-bottom: 1; }
    #case-fields { height: auto; max-height: 18; padding: 1 3; scrollbar-gutter: stable; }
    #case-form Input { width: 1fr; height: 1; border: none; background: transparent; padding: 0 1; }
    #case-form Input:focus { border: none; background: transparent; background-tint: transparent; }
    #case-buttons { align: center middle; height: auto; padding-bottom: 1; }
    #case-buttons Button { border: none; background: $panel; background-tint: transparent; color: $text; min-width: 20; height: 3; padding: 0 4; margin: 0 1; text-align: center; content-align: center middle; text-style: bold; }
    #case-buttons Button:hover, #case-buttons Button:focus { border: none; background: $panel; background-tint: transparent; color: $accent; text-style: bold; }
    """
    )

    def __init__(
        self, heading: str = "New case", initial: dict[str, str] | None = None, for_create: bool = True
    ) -> None:
        super().__init__()
        self._heading = heading
        self._initial = initial or {}
        self._for_create = for_create
        self._fields = tuple(field for field in CASE_FIELDS if (field.create if for_create else field.edit))

    def compose(self) -> ComposeResult:
        with ModalFrame(widget_id="case-form"):
            yield Label("CREATE CASE" if self._for_create else "EDIT CASE", id="case-heading")
            with VerticalScroll(id="case-fields"):
                for field in self._fields:
                    label = field.label
                    with Horizontal(classes="modal-field-row"):
                        yield Static(f"{label:<23}:", classes="modal-field-label")
                        yield Input(
                            value=self._initial.get(field.key, ""),
                            id=f"field-{field.key}",
                            classes="modal-input",
                        )
            with Horizontal(id="case-buttons"):
                yield FlatButton("Save", id="save", classes="modal-button")
                yield FlatButton("Cancel", id="cancel", classes="modal-button")

    def on_mount(self) -> None:
        self.query_one("#field-title", Input).focus()

    @on(Input.Submitted)
    def _next_field(self, event: Input.Submitted) -> None:
        """Enter moves to the next field; on the last field it saves."""
        event.stop()
        keys = [field.key for field in self._fields]
        try:
            current = (event.input.id or "").removeprefix("field-")
            nxt = keys[keys.index(current) + 1]
        except (ValueError, IndexError):
            nxt = ""
        if nxt:
            self.query_one(f"#field-{nxt}", Input).focus()
        else:
            self._save()

    @on(Button.Pressed, "#save")
    def _save(self) -> None:
        values = {field.key: "" for field in CASE_FIELDS}
        values.update({field.key: self.query_one(f"#field-{field.key}", Input).value.strip() for field in self._fields})
        if any(field.required and not values[field.key] for field in self._fields):
            self.app.notify("Title and examiner are required.", severity="error")
            return
        self.dismiss(values)

    @on(Button.Pressed, "#cancel")
    def _cancel(self) -> None:
        self.dismiss(None)


def _pretty_json(body: str) -> str:
    import json

    try:
        return json.dumps(json.loads(body), indent=2, ensure_ascii=False)
    except (TypeError, ValueError):
        return body


class RawModal(_BaseModal):
    """Scrollable raw JSON drawer. Esc backs out."""

    CSS = (
        MODAL_CSS_PREFIX
        + """
    RawModal { align: center middle; }
    #raw-box { width: 90%; height: 90%; }
    #raw-body { height: 1fr; }
    """
    )

    def __init__(self, title: str, body: str) -> None:
        super().__init__()
        self._title = title
        self._body = body

    def compose(self) -> ComposeResult:
        with ModalFrame(widget_id="raw-box"):
            yield Label(self._title)
            with VerticalScroll(id="raw-body"):
                yield Static(_pretty_json(self._body))


class TextInputModal(_BaseModal):
    """Single path/value prompt. Returns stripped text or None on cancel."""

    CSS = (
        MODAL_CSS_PREFIX
        + """
    TextInputModal { align: center middle; }
    #text-box { width: 64; height: auto; border: none; background: $elevated; padding: 2 3; }
    #text-box Label { height: 1; color: $text; text-style: bold; }
    .text-input-row { height: 1; align: center middle; margin-top: 1; }
    .input-caret { width: 2; color: $accent; }
    .text-note { height: 1; color: $muted; }
    #text-box Input { height: 1; border: none; background: transparent; padding: 0 1; }
    #text-box Input:focus { border: none; background: transparent; background-tint: transparent; }
    #text-box Input.second { margin-top: 1; }
    .text-buttons { height: 3; align: center middle; margin-top: 1; }
    #text-box Button { width: 18; min-width: 18; }
    #text-box .modal-button { margin: 0 1; }
    #reveal { height: 1; margin-top: 1; }
    #text-error { height: 1; color: $error; }
    """
    )

    def __init__(
        self,
        title: str,
        placeholder: str = "",
        required: bool = False,
        password: bool = False,
        confirm: bool = False,
        note: str = "",
    ) -> None:
        super().__init__()
        self._title = title if not required else f"{title}*"
        self._placeholder = placeholder
        self._required = required
        self._password = password
        self._confirm = confirm
        self._note = note

    def compose(self) -> ComposeResult:
        with ModalFrame(widget_id="text-box"):
            yield Label(self._title)
            if self._note:
                yield Static(self._note, classes="text-note")
            with Horizontal(classes="text-input-row"):
                yield Static(SELECT_PREFIX, classes="input-caret")
                yield Input(
                    placeholder=self._placeholder,
                    id="text-input",
                    password=self._password,
                    classes="modal-input",
                )
            if self._confirm:
                with Horizontal(classes="text-input-row"):
                    yield Static(SELECT_PREFIX, classes="input-caret")
                    yield Input(
                        placeholder="Confirm passphrase",
                        id="text-confirm",
                        password=True,
                        classes="second modal-input",
                    )
            if self._password:
                yield Checkbox("Show passphrase", id="reveal")
            yield Static("", id="text-error")
            with Horizontal(classes="text-buttons"):
                yield FlatButton("Continue", id="ok", classes="modal-button")
                yield FlatButton("Cancel", id="cancel", classes="modal-button")

    def on_mount(self) -> None:
        self.query_one("#text-input", Input).focus()

    @on(Input.Submitted, "#text-input")
    def _advance(self) -> None:
        if self._confirm:
            if self._required and not self.query_one("#text-input", Input).value:
                self._show_error("A value is required.")
                return
            self.query_one("#text-confirm", Input).focus()
            return
        self._ok()

    def _show_error(self, message: str, focus: str = "#text-input") -> None:
        self.query_one("#text-error", Static).update(message)
        self.query_one(focus, Input).focus()

    @on(Checkbox.Changed, "#reveal")
    def _toggle_reveal(self, event: Checkbox.Changed) -> None:
        hidden = not event.value
        self.query_one("#text-input", Input).password = hidden
        if self._confirm:
            self.query_one("#text-confirm", Input).password = hidden

    @on(Input.Changed)
    def _clear_error(self) -> None:
        self.query_one("#text-error", Static).update("")

    @on(Button.Pressed, "#ok")
    @on(Input.Submitted, "#text-confirm")
    def _ok(self) -> None:
        value = self.query_one("#text-input", Input).value
        if not self._password:
            value = value.strip()
        if self._required and not value:
            self._show_error("A value is required.")
            return
        if self._confirm:
            repeated = self.query_one("#text-confirm", Input).value
            if not self._password:
                repeated = repeated.strip()
            if value != repeated:
                self._show_error("Passphrases do not match.", "#text-confirm")
                return
        self.dismiss(value or None)

    @on(Button.Pressed, "#cancel")
    def _cancel(self) -> None:
        self.dismiss(None)


class _OptionValue(Static):
    """A switcher value that consumes its own click, so the ListItem never drills in."""

    class Changed(Message):
        def __init__(self, index: int) -> None:
            super().__init__()
            self.index = index

    def __init__(self, value: str, index: int, *, id: str) -> None:
        super().__init__(value, classes="cmd-value", id=id)
        self._index = index

    def on_click(self, event: Click) -> None:
        event.stop()
        self.post_message(self.Changed(self._index))


@dataclass(frozen=True)
class _HubRow:
    key: str
    label: str
    value: str = ""
    disabled: bool = False


def _format_bytes(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / (1024 * 1024):.1f} MB"


def _records_label(records: dict[str, int]) -> str:
    total = sum(records.values())
    if len(records) <= 1:
        return str(total)
    kinds = ", ".join(f"{name} {count}" for name, count in records.items())
    return f"{total} ({kinds})"


def _receipt_text(receipt: "BundleReceipt") -> Text:
    body = Text()
    kv_row(body, "Output", str(receipt.path), LABEL_SM)
    kv_row(body, "Records", _records_label(receipt.records), LABEL_SM)
    kv_row(body, "Sealed", "yes" if receipt.sealed else "no", LABEL_SM)
    if receipt.omitted_artifacts:
        kv_row(body, "Omitted", ", ".join(receipt.omitted_artifacts), LABEL_SM)
    if receipt.first_seq is not None or receipt.last_seq is not None:
        first = "?" if receipt.first_seq is None else str(receipt.first_seq)
        last = "?" if receipt.last_seq is None else str(receipt.last_seq)
        kv_row(body, "Sequence", f"{first}–{last}", LABEL_SM)
    body.append("\n")
    kv_row(body, "Profile", receipt.profile, LABEL_SM)
    kv_row(body, "Format", receipt.format, LABEL_SM)
    kv_row(body, "Hash", receipt.sha256, LABEL_SM)
    if receipt.key_id:
        kv_row(body, "Key id", receipt.key_id, LABEL_SM)
    if receipt.kdf_iterations:
        kv_row(body, "KDF rounds", f"{receipt.kdf_iterations:,}", LABEL_SM)
    kv_row(body, "Elapsed", f"{receipt.elapsed_seconds:.2f} s", LABEL_SM)
    return body


def _verdict_text(verdict: "BundleVerdict") -> Text:
    body = Text()
    if verdict.ok:
        body.append("✓ Bundle intact\n", style=DOT_OK)
        body.append("All integrity checks passed.\n")
    else:
        body.append("✗ Verification failed\n", style=DOT_BAD)
        body.append("The bundle did not pass verification.\n")
    kv_row(body, "Records", str(verdict.records_checked), LABEL_SM)
    if verdict.profile:
        kv_row(body, "Profile", verdict.profile, LABEL_SM)
    if verdict.subset:
        kv_row(body, "Bundle", "Partial", LABEL_SM)
    if verdict.first_problem:
        kv_row(body, "Problem", verdict.first_problem, LABEL_SM)
    if verdict.key_problem:
        kv_row(body, "Signing key", verdict.key_problem, LABEL_SM)
    return body


class ExportHubModal(_BaseModal):
    """In-place export hub: create, open, verify, last receipt."""

    CSS = (
        PALETTE_CSS
        + """
    ExportHubModal { align: center middle; }
    ExportHubModal #palette-box { width: 72; }
    #export-title { width: 1fr; color: $accent; padding-left: 1; }
    #export-subtitle { height: 1; color: $muted; padding-left: 1; }
    #export-detail-scroll { height: auto; max-height: 16; padding-left: 1; display: none; }
    #export-detail { color: $muted; }
    ExportHubModal .cmd-value { width: 1fr; text-align: right; color: $muted; }
    """
    )

    BINDINGS = [
        Binding("escape", "back_or_cancel", "Back"),
        Binding("down", "list_down", "Next", priority=True),
        Binding("up", "list_up", "Prev", priority=True),
        Binding("left", "option_left", "Change", priority=True),
        Binding("right", "option_right", "Change", priority=True),
        Binding("c", "copy_detail", "Copy", show=False),
    ]

    FORMATS = ("bundle", "jsonl", "json", "csv", "html")
    PROFILE_LABELS = {
        "audit-full": "Audit ledger (full)",
        "audit-extract": "Audit extract",
        "case-dossier": "Case dossier",
        "device-export": "Device export",
        "imaging-export": "Imaging export",
    }
    PROFILE_NOTES = {
        "audit-full": "all audit records",
        "audit-extract": "filtered audit records",
        "case-dossier": "one case",
        "device-export": "device records",
        "imaging-export": "images and manifests",
    }
    FORMAT_LABELS = {
        "bundle": "Signed bundle (.trcb)",
        "legacy": "Legacy JSONL",
        "jsonl": "JSON Lines (.jsonl)",
        "json": "JSON (.json)",
        "csv": "CSV (.csv)",
        "html": "HTML (.html)",
    }
    FORMAT_NOTES = {
        "bundle": "recommended",
        "legacy": "audit-full only",
        "jsonl": "one record per line",
        "json": "one array",
        "csv": "spreadsheet",
        "html": "readable report",
    }
    TITLES = {
        "root": "Export",
        "create": "Export bundle",
        "profile": "Profile",
        "format": "Format",
        "filters": "Advanced filters",
        "filters-expert": "Expert range",
        "open": "Decrypt sealed bundle",
        "verify": "Verify bundle",
    }

    def __init__(
        self,
        last_result: str | Text | None = None,
        session_manager: "DatabaseSessionManager | None" = None,
        on_receipt: Callable[[Text], None] | None = None,
    ) -> None:
        super().__init__()
        self._last_result = last_result
        self._manager = session_manager
        self._on_receipt = on_receipt
        self._stack: list[str] = ["root"]
        self._rows: list[_HubRow] = []
        self._files: list[tuple[str, Path, bool, int, str]] = []
        self._profile = "audit-full"
        self._format = "bundle"
        self._encrypt = False
        self._passphrase: str | None = None
        self._case: str | None = None
        self._gzip = False
        self._include_artifacts = False
        self._filters: dict[str, str] = {}
        self._detail_open = False
        self._detail_copy = ""
        self._remembered: dict[str, int] = {}
        self._working = False
        self._job = 0

    @property
    def _level(self) -> str:
        return self._stack[-1]

    def compose(self) -> ComposeResult:
        with ModalFrame(widget_id="palette-box"):
            with Horizontal(id="palette-head"):
                yield Static("Export", id="export-title")
                yield Static("esc", id="palette-esc")
            yield Static("", id="export-subtitle")
            yield ListView(id="palette-list")
            with VerticalScroll(id="export-detail-scroll"):
                yield Static("", id="export-detail")

    def on_mount(self) -> None:
        self._render_current()

    def _option(self, value: str) -> str:
        return f"◀ {value} ▶"

    def _formats(self) -> list[str]:
        formats = list(self.FORMATS)
        if self._profile == "audit-full":
            formats.append("legacy")
        return formats

    def _update_row(self, key: str, *, value: str, disabled: bool | None = None) -> None:
        index = next((i for i, row in enumerate(self._rows) if row.key == key), None)
        if index is None:
            return
        row = self._rows[index]
        updated = _HubRow(row.key, row.label, value, row.disabled if disabled is None else disabled)
        self._rows[index] = updated
        item = self.query_one(PALETTE_LIST_SELECTOR, ListView).children[index]
        item.query_one(".cmd-value", Static).update(updated.value)
        item.disabled = updated.disabled

    def _profile_label(self, name: str) -> str:
        return self.PROFILE_LABELS.get(name, name)

    def _format_label(self, name: str) -> str:
        return self.FORMAT_LABELS.get(name, name)

    def _title(self) -> str:
        return " › ".join(self.TITLES[level] for level in self._stack)

    def _subtitle(self) -> str:
        if self._level in ("open", "verify"):
            return f"{self._exports_root()} · {len(self._files)} listed"
        if self._level == "root":
            return "Choose an action"
        if self._level == "create":
            return "Configure, then start"
        if self._level == "filters":
            return "Common filters"
        if self._level == "filters-expert":
            return "Technical range filters"
        return ""

    def _remember_index(self) -> None:
        view = self.query_one(PALETTE_LIST_SELECTOR, ListView)
        if view.index is not None:
            self._remembered[self._level] = view.index

    def _summary(self) -> str:
        parts = [self._profile_label(self._profile), self._format_label(self._format)]
        if self._format == "bundle":
            if self._encrypt:
                parts.append("encrypted")
            if self._gzip:
                parts.append("compressed")
            if self._include_artifacts:
                parts.append("attachments")
        if self._case:
            parts.append(self._case)
        if self._filters:
            parts.append(f"{len(self._filters)} filter(s)")
        return " · ".join(parts)

    def _filters_summary(self) -> str:
        return f"{len(self._filters)} active" if self._filters else "None"

    def _rows_for(self, level: str) -> list[_HubRow]:
        if level == "root":
            rows = [
                _HubRow("create", "Export bundle", "create a signed export"),
                _HubRow("open", "Decrypt sealed bundle", "unlock a sealed export"),
                _HubRow("verify", "Verify bundle", "check for tampering"),
            ]
            if self._last_result is not None:
                rows.append(_HubRow("last", "Last result", "receipt"))
            return rows
        if level == "create":
            rows = [
                _HubRow("profile", "Profile", self._profile_label(self._profile)),
                _HubRow("format", "Format", self._option(self._format_label(self._format))),
            ]
            if self._format == "bundle":
                rows.extend(
                    [
                        _HubRow("encrypt", "Encrypt", self._option("yes" if self._encrypt else "no")),
                        _HubRow("gzip", "Compress", self._option("yes" if self._gzip else "no")),
                        _HubRow(
                            "artifacts", "Attached files", self._option("yes" if self._include_artifacts else "no")
                        ),
                    ]
                )
            rows.extend(
                [
                    _HubRow("case", "Case", self._case or "All cases"),
                    _HubRow("filters", "Advanced filters", self._filters_summary()),
                    _HubRow("create", "Export bundle", self._summary()),
                ]
            )
            return rows
        if level == "profile":
            from trace_core.bundles.profiles import PROFILES

            return [_HubRow(name, self._profile_label(name), self.PROFILE_NOTES.get(name, "")) for name in PROFILES]
        if level == "format":
            return [_HubRow(name, self._format_label(name), self.FORMAT_NOTES[name]) for name in self._formats()]
        if level == "filters":
            expert = {"device_serial", "from_seq", "to_seq"}
            rows = [
                _HubRow(key, label, self._filters.get(key, "Any")) for key, label in _FILTER_FIELDS if key not in expert
            ]
            active = sum(1 for key in expert if key in self._filters)
            rows.append(_HubRow("expert", "Expert range", f"{active} active" if active else "Any"))
            rows.append(_HubRow("clear", "Clear all filters", "", disabled=not self._filters))
            return rows
        if level == "filters-expert":
            expert = {"device_serial", "from_seq", "to_seq"}
            return [
                _HubRow(key, label, self._filters.get(key, "Any")) for key, label in _FILTER_FIELDS if key in expert
            ]
        if level == "open":
            return self._file_rows(sealed_only=True, empty="No sealed bundles. Create one with Export bundle.")
        if level == "verify":
            return self._file_rows(sealed_only=False, empty="No bundles. Create one first.")
        return []

    def _exports_root(self) -> Path:
        from trace_core.core.settings import settings

        return Path(settings.storage_root) / "exports"

    def _resolve(self, name: str) -> Path:
        path = Path(name)
        return path if path.is_absolute() else self._exports_root() / path

    def _file_rows(self, *, sealed_only: bool, empty: str) -> list[_HubRow]:
        from trace_core.bundles import service as bundle_service

        try:
            entries = list(bundle_service.list_bundles())
        except Exception as exc:  # boundary: a failed listing is a toast, never a crash
            self.app.notify(f"Bundle list unavailable: {sanitize_terminal(str(exc))}", severity="error")
            entries = []
        self._files = []
        ordered = sorted(entries, key=lambda entry: str(entry.get("modified") or ""), reverse=True)
        for entry in ordered:
            sealed = bool(entry.get("sealed"))
            if sealed_only and not sealed:
                continue
            name = str(entry.get("name") or "")
            size = int(entry.get("size") or 0)
            modified = str(entry.get("modified") or "")[:10]
            self._files.append((name, self._resolve(name), sealed, size, modified))
        if not self._files:
            return [_HubRow("empty", empty, "", disabled=True)]
        return [
            _HubRow(
                f"file-{index}",
                name,
                " · ".join(part for part in ("sealed" if sealed else "plain", _format_bytes(size), modified) if part),
            )
            for index, (name, _path, sealed, size, modified) in enumerate(self._files)
        ]

    def _render_current(self) -> None:
        level = self._level
        self._detail_open = False
        self._detail_copy = ""
        self.query_one("#export-detail-scroll").display = False
        self.query_one("#export-title", Static).update(self._title())
        rows = self._rows_for(level)
        self._rows = rows
        self.query_one("#export-subtitle", Static).update(self._subtitle())
        view = self.query_one(PALETTE_LIST_SELECTOR, ListView)
        view.display = True
        view.clear()
        for index, row in enumerate(rows):
            switchable = level == "create" and row.key in ("encrypt", "gzip", "artifacts", "format")
            value = (
                _OptionValue(row.value, index, id=f"value-{index}")
                if switchable
                else Static(row.value, classes="cmd-value", id=f"value-{index}")
            )
            view.append(
                ListItem(
                    Horizontal(
                        Static(row.label, classes="cmd-label"),
                        value,
                        classes="cmd-columns",
                    ),
                    disabled=row.disabled,
                )
            )
        remembered = self._remembered.get(level)
        if remembered is not None and remembered < len(rows) and not rows[remembered].disabled:
            view.index = remembered
        else:
            view.index = next((index for index, row in enumerate(rows) if not row.disabled), None)
        view.focus()

    def _push(self, level: str) -> None:
        self._remember_index()
        self._stack.append(level)
        self._render_current()

    def _pop(self) -> None:
        self._remember_index()
        if len(self._stack) > 1:
            self._stack.pop()
        self._render_current()

    def _show_detail(self, title: str, body: str | Text, copy: str = "") -> None:
        self._detail_open = True
        self._detail_copy = copy
        self.query_one("#export-subtitle", Static).update("")
        self.query_one("#export-title", Static).update(title)
        self.query_one(PALETTE_LIST_SELECTOR, ListView).display = False
        target = self.query_one("#export-detail", Static)
        target.update(body)
        self.query_one("#export-detail-scroll").display = True

    def _hide_detail(self) -> None:
        self._detail_open = False
        self._detail_copy = ""
        self.query_one("#export-detail-scroll").display = False
        self.query_one("#export-title", Static).update(self._title())
        self.query_one("#export-subtitle", Static).update(self._subtitle())
        view = self.query_one(PALETTE_LIST_SELECTOR, ListView)
        view.display = True
        view.focus()

    @on(_OptionValue.Changed)
    def _value_changed(self, event: _OptionValue.Changed) -> None:
        if self._working or self._detail_open or self._level != "create":
            return
        index = event.index
        if not 0 <= index < len(self._rows):
            return
        if self._rows[index].key not in ("encrypt", "gzip", "artifacts", "format"):
            return
        self.query_one(PALETTE_LIST_SELECTOR, ListView).index = index
        self._step_option(1)

    @on(ListView.Selected, PALETTE_LIST_SELECTOR)
    def _selected(self, event: ListView.Selected) -> None:
        if self._working:
            return
        index = event.list_view.index
        if index is None or not 0 <= index < len(self._rows):
            return
        row = self._rows[index]
        if not row.disabled:
            self._chosen(row.key)

    def _chosen(self, key: str) -> None:
        level = self._level
        if level == "root":
            self._root_chosen(key)
        elif level == "create":
            self._create_chosen(key)
        elif level == "profile":
            self._choose_profile(key)
        elif level == "format":
            self._format = key
            if key != "bundle":
                dropped = self._encrypt or self._gzip or self._include_artifacts
                self._encrypt = False
                self._passphrase = None
                self._gzip = False
                self._include_artifacts = False
                if dropped:
                    self.app.notify("Bundle options cleared for this format.", severity="information")
            self._pop()
        elif level in ("filters", "filters-expert"):
            if key == "expert":
                self._push("filters-expert")
            elif key == "clear":
                self._filters.clear()
                self._render_current()
            else:
                self._ask_filter(key)
        else:
            self._file_chosen(level, key)

    def _root_chosen(self, key: str) -> None:
        if key == "last" and self._last_result is not None:
            self._show_detail("Last result", self._last_result)
        elif key in ("create", "open", "verify"):
            self._push(key)

    def _create_chosen(self, key: str) -> None:
        if key == "create":
            self._begin_export()
        elif key == "case":
            self._ask_case()
        elif key == "encrypt":
            self._set_encrypt(not self._encrypt)
        elif key == "gzip":
            self._gzip = not self._gzip
            self._update_row("gzip", value=self._option("yes" if self._gzip else "no"))
            self._refresh_summary()
        elif key == "artifacts":
            self._include_artifacts = not self._include_artifacts
            self._update_row("artifacts", value=self._option("yes" if self._include_artifacts else "no"))
            self._refresh_summary()
        else:
            self._push(key)

    def _choose_profile(self, key: str) -> None:
        self._profile = key
        if self._format == "legacy" and key != "audit-full":
            self._format = "bundle"
        self._pop()

    def _ask_passphrase(self) -> None:
        self.app.push_screen(
            TextInputModal(
                "Set passphrase",
                "Enter passphrase",
                required=True,
                password=True,
                confirm=True,
                note="Used to encrypt this bundle. It is not stored.",
            ),
            self._encrypt_with,
        )

    def _set_encrypt(self, enabled: bool) -> None:
        if enabled:
            self._ask_passphrase()
            return
        had = self._encrypt
        self._encrypt = False
        self._passphrase = None
        self._update_row("encrypt", value=self._option("no"))
        self._refresh_summary()
        if had:
            self.app.notify("Encryption off. Passphrase cleared.", severity="information")

    def _refresh_summary(self) -> None:
        self._update_row("create", value=self._summary())

    def _file_chosen(self, level: str, key: str) -> None:
        if not key.startswith("file-"):
            return
        index = int(key.removeprefix("file-"))
        if not 0 <= index < len(self._files):
            return
        path = self._files[index][1]
        sealed = self._files[index][2]
        name = self._files[index][0]
        if level == "open":
            self.app.push_screen(
                TextInputModal(
                    f"Passphrase for {name}",
                    "Enter passphrase",
                    required=True,
                    password=True,
                    note="Use the passphrase this bundle was sealed with.",
                ),
                lambda value: self._decrypt(path, value) if value else None,
            )
        elif sealed:
            self.app.push_screen(
                TextInputModal(
                    f"Passphrase for {name}",
                    "Enter passphrase",
                    required=True,
                    password=True,
                    note="Use the passphrase this bundle was sealed with.",
                ),
                lambda value: self._begin_verify(path, value) if value else None,
            )
        else:
            self._begin_verify(path)

    def _ask_case(self) -> None:
        self.app.push_screen(
            TextInputModal("Case (blank clears)", self._case or "All cases"),
            self._case_filtered,
        )

    def _case_filtered(self, value: str | None) -> None:
        self._case = value or None
        self._remember_index()
        self._render_current()

    FILTER_EXAMPLES = {
        "action": "case.created",
        "actor": "examiner@example.com",
        "device_serial": "SN123456",
        "since": "2026-01-31T00:00:00+00:00",
        "until": "2026-02-01T00:00:00+00:00",
        "from_seq": "1",
        "to_seq": "100",
    }

    def _ask_filter(self, key: str) -> None:
        label = dict(_FILTER_FIELDS)[key]
        placeholder = self._filters.get(key) or self.FILTER_EXAMPLES.get(key, "Any")
        self.app.push_screen(
            TextInputModal(f"{label} (blank clears)", placeholder),
            lambda value: self._filter_set(key, value),
        )

    def _filter_set(self, key: str, value: str | None) -> None:
        if value:
            if key in ("since", "until"):
                from datetime import datetime

                try:
                    if datetime.fromisoformat(value).tzinfo is None:
                        raise ValueError
                except ValueError:
                    self.app.notify("Use ISO 8601 with a timezone offset.", severity="warning")
                    return
            elif key in ("from_seq", "to_seq"):
                try:
                    if int(value) < 1:
                        raise ValueError
                except ValueError:
                    self.app.notify("Sequence filters must be positive integers.", severity="warning")
                    return
            self._filters[key] = value
        else:
            self._filters.pop(key, None)
        self._remember_index()
        self._render_current()

    def _query(self) -> "BundleQuery | None":
        from datetime import datetime

        from trace_core.bundles.selection import BundleQuery

        def when(name: str) -> datetime | None:
            raw = self._filters.get(name)
            return datetime.fromisoformat(raw) if raw else None

        def seq(name: str) -> int | None:
            raw = self._filters.get(name)
            return int(raw) if raw else None

        query = BundleQuery(
            case_number=self._case,
            action=self._filters.get("action"),
            actor=self._filters.get("actor"),
            device_serial=self._filters.get("device_serial"),
            since=when("since"),
            until=when("until"),
            from_seq=seq("from_seq"),
            to_seq=seq("to_seq"),
        )
        return query if query.to_dict() else None

    def _encrypt_with(self, value: str | None) -> None:
        if not value:
            return
        self._encrypt = True
        self._passphrase = value
        self._update_row("encrypt", value=self._option("yes"))
        self._refresh_summary()

    def _cycle_format(self, step: int) -> None:
        was_container = self._format == "bundle"
        formats = self._formats()
        current = self._format if self._format in formats else formats[0]
        self._format = formats[(formats.index(current) + step) % len(formats)]
        container = self._format == "bundle"
        if not container:
            dropped = self._encrypt or self._gzip or self._include_artifacts
            self._encrypt = False
            self._passphrase = None
            self._gzip = False
            self._include_artifacts = False
            if dropped:
                self.app.notify("Bundle options cleared for this format.", severity="information")
        if container != was_container:
            self._remember_index()
            self._render_current()
            return
        self._update_row("format", value=self._option(self._format_label(self._format)))
        self._refresh_summary()

    def _begin_job(self, title: str) -> int:
        self._job += 1
        self._working = True
        self.query_one("#export-subtitle", Static).update(f"Working… {title}")
        return self._job

    def _begin_export(self) -> None:
        if self._working:
            return
        job = self._begin_job("Export bundle")
        self.app.run_worker(self._export_job(job), name=f"export-job-{job}")

    async def _export_job(self, job: int) -> None:
        from trace_core.bundles import service as bundle_service
        from trace_core.bundles.selection import BundleQuery
        from trace_core.bundles.service import ExportRequest

        manager = self._manager
        request = ExportRequest(
            profile=self._profile,
            query=BundleQuery(case_number=self._case) if self._case else None,
            format=self._format,
            encrypt=self._encrypt,
            gzip=self._gzip,
            include_artifacts=self._include_artifacts,
            passphrase=self._passphrase if self._encrypt else None,
        )
        try:
            receipt = await asyncio.to_thread(bundle_service.export_bundle, manager, request)
        except Exception as exc:  # boundary: service failure is a toast, the popup stays open
            self.call_later(self._job_failed, job, exc)
            return
        self.call_later(self._job_receipt, job, "✓ Export complete", _receipt_text(receipt), str(receipt.path))

    def _decrypt(self, path: Path, passphrase: str) -> None:
        if self._working:
            return
        job = self._begin_job("Decrypt bundle")
        self.app.run_worker(self._decrypt_job(job, path, passphrase), name=f"export-job-{job}")

    async def _decrypt_job(self, job: int, path: Path, passphrase: str) -> None:
        from trace_core.bundles import service as bundle_service

        try:
            receipt = await asyncio.to_thread(bundle_service.decrypt_bundle, path, passphrase=passphrase)
        except Exception as exc:  # boundary: service failure is a toast, the popup stays open
            self.call_later(self._job_failed, job, exc)
            return
        self.call_later(self._job_receipt, job, "✓ Bundle unlocked", _receipt_text(receipt), str(receipt.path))

    def _begin_verify(self, path: Path, passphrase: str | None = None) -> None:
        if self._working:
            return
        job = self._begin_job("Verify bundle")
        self.app.run_worker(self._verify_job(job, path, passphrase), name=f"export-job-{job}")

    async def _verify_job(self, job: int, path: Path, passphrase: str | None = None) -> None:
        from trace_core.bundles import service as bundle_service

        try:
            verdict = await asyncio.to_thread(bundle_service.verify_bundle, path, passphrase)
        except Exception as exc:  # boundary: service failure is a toast, the popup stays open
            self.call_later(self._job_failed, job, exc)
            return
        self.call_later(self._job_verdict, job, verdict)

    def _job_receipt(self, job: int, title: str, body: Text, copy: str = "") -> None:
        if job != self._job:
            return
        self._working = False
        self._last_result = body
        if self._on_receipt is not None:
            self._on_receipt(body)
        self._show_detail(title, body, copy=copy)

    def _job_verdict(self, job: int, verdict: "BundleVerdict") -> None:
        if job != self._job:
            return
        self._working = False
        self._show_detail("Bundle verdict", _verdict_text(verdict))

    def _job_failed(self, job: int, exc: Exception) -> None:
        if job != self._job:
            return
        self._working = False
        body = Text(sanitize_terminal(str(exc))[:500], style=DOT_BAD)
        self._show_detail("Export failed", body)

    def action_back_or_cancel(self) -> None:
        if self._working:
            self.app.notify("Export in progress. Please wait.", severity="warning")
            return
        if self._detail_open:
            self._hide_detail()
            return
        if len(self._stack) > 1:
            self._stack.pop()
            self._render_current()
            return
        self.dismiss(None)

    def action_copy_detail(self) -> None:
        if not self._detail_copy:
            return
        self.app.copy_to_clipboard(self._detail_copy)
        self.app.notify("Path copied.")

    def action_list_down(self) -> None:
        if not self._detail_open:
            self.query_one(PALETTE_LIST_SELECTOR, ListView).action_cursor_down()

    def action_list_up(self) -> None:
        if not self._detail_open:
            self.query_one(PALETTE_LIST_SELECTOR, ListView).action_cursor_up()

    def action_option_left(self) -> None:
        self._step_option(-1)

    def action_option_right(self) -> None:
        self._step_option(1)

    def _step_option(self, step: int) -> None:
        if self._detail_open or self._level != "create":
            return
        view = self.query_one(PALETTE_LIST_SELECTOR, ListView)
        index = view.index
        if index is None or not 0 <= index < len(self._rows):
            return
        row = self._rows[index]
        if row.disabled:
            return
        if row.key == "encrypt":
            if step > 0:
                if not self._encrypt:
                    self._ask_passphrase()
            else:
                self._set_encrypt(False)
        elif row.key == "gzip":
            self._gzip = step > 0
            self._update_row("gzip", value=self._option("yes" if self._gzip else "no"))
            self._refresh_summary()
        elif row.key == "artifacts":
            self._include_artifacts = step > 0
            self._update_row("artifacts", value=self._option("yes" if self._include_artifacts else "no"))
            self._refresh_summary()
        elif row.key == "format":
            self._cycle_format(step)


class TypedConfirmModal(_BaseModal):
    """Type-the-number confirm for close/purge. Returns True only on exact match."""

    CSS = (
        MODAL_CSS_PREFIX
        + """
    TypedConfirmModal { align: center middle; }
    #confirm-box { width: 50; height: auto; border: none; background: $elevated; padding: 1 3 0 3; }
    #confirm-box Horizontal { align: center middle; height: auto; margin-top: 1; }
    #confirm-box Input { height: 3; margin: 1 0; border: none; }
    #confirm-box Input:focus { border: none; background: transparent; background-tint: transparent; }
    """
    )

    def __init__(self, prompt: str, expected: str, note: str = "") -> None:
        super().__init__()
        self._prompt = prompt
        self._expected = expected
        self._note = note

    def action_dismiss_cancel(self) -> None:
        self.dismiss(False)

    def compose(self) -> ComposeResult:
        with ModalFrame(widget_id="confirm-box"):
            yield Static(self._prompt, classes="confirm-prompt")
            if self._note:
                yield Static(self._note, classes="muted")
            yield Input(placeholder=self._expected, id="confirm-input", classes="confirm-input")
            with Horizontal():
                yield FlatButton("Yes", id="ok", classes="confirm-button")
                yield FlatButton("No", id="cancel", classes="confirm-button")

    def on_mount(self) -> None:
        self.query_one("#confirm-input", Input).focus()

    @on(Button.Pressed, "#ok")
    @on(Input.Submitted)
    def _confirm(self) -> None:
        typed = self.query_one("#confirm-input", Input).value.strip()
        if typed != self._expected.strip():
            self.app.notify("Mismatch — cancelled.", severity="warning")
            self.dismiss(False)
            return
        self.dismiss(True)

    @on(Button.Pressed, "#cancel")
    def _cancel(self) -> None:
        self.dismiss(False)


class YesNoModal(_BaseModal):
    """y/N confirm for archive/restore. Returns True on yes."""

    CSS = (
        MODAL_CSS_PREFIX
        + """
    YesNoModal { align: center middle; }
    #yesno-box { width: 50; height: auto; border: none; background: $elevated; padding: 1 3; align: center middle; }
    #yesno-box Horizontal { align: center middle; height: auto; margin-top: 1; }
    """
    )

    def __init__(self, prompt: str | Text) -> None:
        super().__init__()
        self._prompt = prompt

    def action_dismiss_cancel(self) -> None:
        self.dismiss(False)

    def compose(self) -> ComposeResult:
        with ModalFrame(widget_id="yesno-box"):
            yield Static(self._prompt, classes="confirm-prompt")
            with Horizontal():
                yield FlatButton("Yes", id="yes", classes="confirm-button")
                yield FlatButton("No", id="no", classes="confirm-button")

    def on_mount(self) -> None:
        # Default to No. Without this, focus lands on the first focusable widget
        # (#yes), so Enter immediately confirmed an archive or restore.
        self.query_one("#no", Button).focus()

    @on(Button.Pressed, "#yes")
    def _yes(self) -> None:
        self.dismiss(True)

    @on(Button.Pressed, "#no")
    def _no(self) -> None:
        self.dismiss(False)


class CasePicker(_BaseModal):
    """Searchable chooser over a caller-supplied loader. Returns the chosen key, or None.

    A text box was rejected: an operator standing at a bagged drive knows the case, not
    its number, and the number is a lookup. Rows carry the title so the choice is made
    by name. Composed from the ListView + Input the Cases tab already uses.
    """

    CSS = (
        MODAL_CSS_PREFIX
        + """
    CasePicker { align: center middle; }
    #case-pick-box { width: 70; height: auto; border: none; background: $elevated; padding: 0; }
    #case-pick-head { height: auto; background: $form-bg; padding: 1 3; }
    #case-pick-box #case-pick-title { height: 1; color: $accent; text-style: bold; }
    #case-pick-search { height: 1; align: center middle; margin: 1 3 0 3; }
    #case-pick-caret { width: 2; color: $accent; }
    #case-pick-box Input { border: none; height: 1; background: transparent; padding: 0; }
    #case-pick-box Input:focus { border: none; background: transparent; background-tint: transparent; }
    #case-pick-list { height: 10; background: transparent; padding: 1 3; scrollbar-size-vertical: 0; scrollbar-size-horizontal: 0; }
    #case-pick-list > ListItem { background: transparent; }
    #case-pick-list > ListItem.-highlight { background: $surface-active; }
    #case-pick-empty { color: $muted; height: 1; padding: 0 3; }
    """
    )

    def __init__(self, load: Callable[[str], list[tuple[str, str]]], title: str = "Choose an item") -> None:
        super().__init__()
        self._load = load
        self._title = title
        self._rows: list[tuple[str, str]] = []
        self._rendered_rows: list[tuple[str, str]] | None = None
        self._pending = ""
        self._search = SearchDebounce(self)

    def compose(self) -> ComposeResult:
        with ModalFrame(widget_id="case-pick-box"):
            with Vertical(id="case-pick-head"):
                yield Label(self._title, id="case-pick-title")
            with Horizontal(id="case-pick-search"):
                yield Static("› ", id="case-pick-caret")
                yield Input(placeholder="search or filter case", id="case-pick-filter", classes="modal-input")
            yield ListView(id="case-pick-list")
            yield Static("", id="case-pick-empty")

    def on_mount(self) -> None:
        self._rebuild("")
        self.query_one("#case-pick-filter", Input).focus()

    def _rebuild(self, term: str) -> None:
        from textual.widgets import ListItem

        try:
            self._rows = self._load(term.strip())
        except Exception as exc:  # boundary: a failed lookup must not kill the modal
            self._rows = []
            self._rendered_rows = None
            self.query_one(CASE_PICK_LIST_SELECTOR, ListView).clear()
            self.query_one("#case-pick-empty", Static).update(f"  {exc}")
            return
        listing = self.query_one(CASE_PICK_LIST_SELECTOR, ListView)
        if self._rows == self._rendered_rows:
            listing.index = 0 if self._rows else None
            return
        self._rendered_rows = list(self._rows)
        listing.clear()
        for number, title in self._rows:
            listing.append(ListItem(Label(f"{number:<22}{title}".rstrip())))
        listing.index = 0 if self._rows else None
        self.query_one("#case-pick-empty", Static).update("" if self._rows else "  no case matches")

    @on(Input.Changed, "#case-pick-filter")
    def _filtered(self, event: Input.Changed) -> None:
        self._pending = event.value
        self._search.schedule(self._apply_pending)

    def _apply_pending(self) -> None:
        self._rebuild(self._pending)

    @on(Input.Submitted, "#case-pick-filter")
    def _submitted(self, event: Input.Submitted) -> None:
        self._search.flush()
        if self._rows:
            self.dismiss(self._rows[0][0])

    @on(ListView.Selected, CASE_PICK_LIST_SELECTOR)
    def _chosen(self, event: ListView.Selected) -> None:
        self._search.flush()
        if event.list_view.index is not None and 0 <= event.list_view.index < len(self._rows):
            self.dismiss(self._rows[event.list_view.index][0])

    def on_key(self, event: Key) -> None:
        """Hand the first Down to the list, then let the list own the arrow keys.

        Stopping every "down" swallowed the event before ListView could move its cursor,
        so the list could be focused but never traversed.
        """
        if event.key == "down" and self.query_one("#case-pick-filter", Input).has_focus:
            self.query_one(CASE_PICK_LIST_SELECTOR, ListView).focus()
            event.stop()
