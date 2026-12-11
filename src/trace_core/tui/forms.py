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
from textual.events import Key
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Label, ListItem, ListView, Static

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
    #text-box Input { border: none; background: transparent; padding: 0 1; }
    #text-box Input:focus { border: none; background: transparent; background-tint: transparent; }
    #text-box Input.second { margin-top: 1; }
    .text-buttons { height: 3; align: center middle; margin-top: 1; }
    #text-box Button { width: 18; min-width: 18; }
    #text-box .modal-button { margin: 0 1; }
    """
    )

    def __init__(
        self,
        title: str,
        placeholder: str = "",
        required: bool = False,
        password: bool = False,
        confirm: bool = False,
    ) -> None:
        super().__init__()
        self._title = title if not required else f"{title}*"
        self._placeholder = placeholder
        self._required = required
        self._password = password
        self._confirm = confirm

    def compose(self) -> ComposeResult:
        with ModalFrame(widget_id="text-box"):
            yield Label(self._title)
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
                        placeholder="Repeat passphrase",
                        id="text-confirm",
                        password=True,
                        classes="second modal-input",
                    )
            with Horizontal(classes="text-buttons"):
                yield FlatButton("Ok", id="ok", classes="modal-button")
                yield FlatButton("Cancel", id="cancel", classes="modal-button")

    def on_mount(self) -> None:
        self.query_one("#text-input", Input).focus()

    @on(Input.Submitted, "#text-input")
    def _advance(self) -> None:
        if self._confirm:
            self.query_one("#text-confirm", Input).focus()
            return
        self._ok()

    @on(Button.Pressed, "#ok")
    @on(Input.Submitted, "#text-confirm")
    def _ok(self) -> None:
        value = self.query_one("#text-input", Input).value
        if not self._password:
            value = value.strip()
        if self._required and not value:
            self.app.notify("A value is required.", severity="warning")
            return
        if self._confirm:
            repeated = self.query_one("#text-confirm", Input).value
            if not self._password:
                repeated = repeated.strip()
            if value != repeated:
                self.app.notify("Passphrases do not match.", severity="warning")
                return
        self.dismiss(value or None)

    @on(Button.Pressed, "#cancel")
    def _cancel(self) -> None:
        self.dismiss(None)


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
    kv_row(body, "Path", str(receipt.path), LABEL_SM)
    kv_row(body, "Profile", receipt.profile, LABEL_SM)
    kv_row(body, "Format", receipt.format, LABEL_SM)
    kv_row(body, "Records", _records_label(receipt.records), LABEL_SM)
    kv_row(body, "First seq", "" if receipt.first_seq is None else str(receipt.first_seq), LABEL_SM)
    kv_row(body, "Last seq", "" if receipt.last_seq is None else str(receipt.last_seq), LABEL_SM)
    kv_row(body, "SHA-256", receipt.sha256[:12], LABEL_SM)
    kv_row(body, "Sealed", "yes" if receipt.sealed else "no", LABEL_SM)
    kv_row(body, "Key id", receipt.key_id, LABEL_SM)
    kv_row(body, "Elapsed", f"{receipt.elapsed_seconds:.2f} s", LABEL_SM)
    return body


def _verdict_text(verdict: "BundleVerdict") -> Text:
    body = Text()
    body.append(
        "Verification passed\n" if verdict.ok else "Verification FAILED\n", style=DOT_OK if verdict.ok else DOT_BAD
    )
    kv_row(body, "Ok", "yes" if verdict.ok else "no", LABEL_SM)
    kv_row(body, "Profile", verdict.profile or "", LABEL_SM)
    kv_row(body, "Subset", "yes" if verdict.subset else "no", LABEL_SM)
    kv_row(body, "Records", str(verdict.records_checked), LABEL_SM)
    kv_row(body, "First problem", verdict.first_problem or "", LABEL_SM)
    kv_row(body, "Key problem", verdict.key_problem or "", LABEL_SM)
    return body


class ExportHubModal(_BaseModal):
    """In-place export hub: create, open, verify, last receipt."""

    CSS = (
        PALETTE_CSS
        + """
    ExportHubModal { align: center middle; }
    ExportHubModal #palette-box { width: 72; }
    #export-title { width: 1fr; color: $accent; padding-left: 1; }
    #export-scope { color: $muted; }
    #export-detail { height: auto; max-height: 16; color: $muted; padding-left: 1; display: none; }
    ExportHubModal .cmd-value { width: auto; max-width: 40; text-align: right; color: $muted; }
    """
    )

    BINDINGS = [
        Binding("escape", "back_or_cancel", "Back"),
        Binding("down", "list_down", "Next", priority=True),
        Binding("up", "list_up", "Prev", priority=True),
    ]

    FORMATS = ("bundle", "jsonl", "json", "csv", "html")
    FORMAT_NOTES = {
        "bundle": "container",
        "legacy": "jsonl (audit-full)",
        "jsonl": "json lines",
        "json": "json array",
        "csv": "table",
        "html": "report",
    }
    TITLES = {
        "root": "Export",
        "create": "Create bundle",
        "profile": "Profile",
        "format": "Format",
        "encrypt": "Encrypt",
        "filters": "Filters",
        "open": "Open a sealed bundle",
        "verify": "Verify a bundle",
    }

    def __init__(
        self,
        scope: str = "",
        last_result: str | Text | None = None,
        session_manager: "DatabaseSessionManager | None" = None,
        on_receipt: Callable[[Text], None] | None = None,
    ) -> None:
        super().__init__()
        self._scope = scope
        self._last_result = last_result
        self._manager = session_manager
        self._on_receipt = on_receipt
        self._stack: list[str] = ["root"]
        self._rows: list[_HubRow] = []
        self._files: list[tuple[str, Path, bool, int]] = []
        self._profile = "audit-full"
        self._format = "bundle"
        self._encrypt = False
        self._passphrase: str | None = None
        self._case: str | None = None
        self._gzip = False
        self._include_artifacts = False
        self._filters: dict[str, str] = {}
        self._detail_open = False
        self._job = 0

    @property
    def _level(self) -> str:
        return self._stack[-1]

    def compose(self) -> ComposeResult:
        with ModalFrame(widget_id="palette-box"):
            with Horizontal(id="palette-head"):
                yield Static("Export", id="export-title")
                yield Static("esc", id="palette-esc")
            if self._scope:
                yield Static(self._scope, id="export-scope")
            yield ListView(id="palette-list")
            yield Static("", id="export-detail")

    def on_mount(self) -> None:
        self._render_current()

    def _summary(self) -> str:
        parts = [self._profile, self._format, "encrypted" if self._encrypt else "plain"]
        if self._gzip:
            parts.append("gzip")
        if self._include_artifacts:
            parts.append("artifacts")
        if self._case:
            parts.append(self._case)
        if self._filters:
            parts.append(f"{len(self._filters)} filter(s)")
        return " · ".join(parts)

    def _filters_summary(self) -> str:
        if not self._filters:
            return "none"
        return ", ".join(f"{key}={value}" for key, value in self._filters.items())

    def _rows_for(self, level: str) -> list[_HubRow]:
        if level == "root":
            return [
                _HubRow("create", "Create bundle", "profile · format · filter"),
                _HubRow("open", "Open a sealed bundle", "decrypt"),
                _HubRow("verify", "Verify a bundle", "check"),
                _HubRow(
                    "last",
                    "Last export",
                    "receipt" if self._last_result is not None else "none",
                    disabled=self._last_result is None,
                ),
            ]
        if level == "create":
            container = self._format == "bundle"
            return [
                _HubRow("profile", "Profile", self._profile),
                _HubRow("format", "Format", self._format),
                _HubRow("encrypt", "Encrypt", "yes" if self._encrypt else "no", disabled=not container),
                _HubRow("gzip", "Gzip records", "yes" if self._gzip else "no", disabled=not container),
                _HubRow(
                    "artifacts",
                    "Include artifacts",
                    "yes" if self._include_artifacts else "no",
                    disabled=not container,
                ),
                _HubRow("case", "Case filter", self._case or "all cases"),
                _HubRow("filters", "More filters", self._filters_summary()),
                _HubRow("create", "Create bundle", self._summary()),
            ]
        if level == "profile":
            from trace_core.bundles.profiles import PROFILES

            return [_HubRow(name, name, "subset" if profile.subset else "full") for name, profile in PROFILES.items()]
        if level == "format":
            formats = list(self.FORMATS)
            if self._profile == "audit-full":
                formats.append("legacy")
            return [_HubRow(name, name, self.FORMAT_NOTES[name]) for name in formats]
        if level == "encrypt":
            return [_HubRow("no", "No", "plain bundle"), _HubRow("yes", "Yes", "passphrase")]
        if level == "filters":
            return [_HubRow(key, label, self._filters.get(key, "any")) for key, label in _FILTER_FIELDS]
        if level == "open":
            return self._file_rows(sealed_only=True, empty="No sealed bundles found")
        if level == "verify":
            return self._file_rows(sealed_only=False, empty="No bundles found")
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
        for entry in entries:
            sealed = bool(entry.get("sealed"))
            if sealed_only and not sealed:
                continue
            name = str(entry.get("name") or "")
            size = int(entry.get("size") or 0)
            self._files.append((name, self._resolve(name), sealed, size))
        if not self._files:
            return [_HubRow("empty", empty, "", disabled=True)]
        return [
            _HubRow(f"file-{index}", name, f"{'sealed' if sealed else 'plain'} · {_format_bytes(size)}")
            for index, (name, _path, sealed, size) in enumerate(self._files)
        ]

    def _render_current(self) -> None:
        level = self._level
        self._detail_open = False
        self.query_one("#export-detail", Static).display = False
        self.query_one("#export-title", Static).update(self.TITLES[level])
        rows = self._rows_for(level)
        self._rows = rows
        view = self.query_one(PALETTE_LIST_SELECTOR, ListView)
        view.display = True
        view.clear()
        for row in rows:
            view.append(
                ListItem(
                    Horizontal(
                        Static(row.label, classes="cmd-label"),
                        Static(row.value, classes="cmd-value"),
                        classes="cmd-columns",
                    ),
                    disabled=row.disabled,
                )
            )
        view.index = next((index for index, row in enumerate(rows) if not row.disabled), None)
        view.focus()

    def _push(self, level: str) -> None:
        self._stack.append(level)
        self._render_current()

    def _pop(self) -> None:
        if len(self._stack) > 1:
            self._stack.pop()
        self._render_current()

    def _show_detail(self, title: str, body: str | Text) -> None:
        self._detail_open = True
        self.query_one("#export-title", Static).update(title)
        self.query_one(PALETTE_LIST_SELECTOR, ListView).display = False
        target = self.query_one("#export-detail", Static)
        target.update(body)
        target.display = True

    def _hide_detail(self) -> None:
        self._detail_open = False
        self.query_one("#export-detail", Static).display = False
        self.query_one("#export-title", Static).update(self.TITLES[self._level])
        view = self.query_one(PALETTE_LIST_SELECTOR, ListView)
        view.display = True
        view.focus()

    @on(ListView.Selected, PALETTE_LIST_SELECTOR)
    def _selected(self, event: ListView.Selected) -> None:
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
                self._encrypt = False
                self._passphrase = None
                self._gzip = False
                self._include_artifacts = False
            self._pop()
        elif level == "encrypt":
            self._encrypt_chosen(key)
        elif level == "filters":
            self._ask_filter(key)
        else:
            self._file_chosen(level, key)

    def _root_chosen(self, key: str) -> None:
        if key == "last" and self._last_result is not None:
            self._show_detail("Last export", self._last_result)
        elif key in ("create", "open", "verify"):
            self._push(key)

    def _create_chosen(self, key: str) -> None:
        if key == "create":
            self._begin_export()
        elif key == "case":
            self._ask_case()
        elif key == "gzip":
            self._gzip = not self._gzip
            self._render_current()
        elif key == "artifacts":
            self._include_artifacts = not self._include_artifacts
            self._render_current()
        else:
            self._push(key)

    def _choose_profile(self, key: str) -> None:
        self._profile = key
        if self._format == "legacy" and key != "audit-full":
            self._format = "bundle"
        self._pop()

    def _encrypt_chosen(self, key: str) -> None:
        if key == "no":
            self._encrypt = False
            self._passphrase = None
            self._pop()
            return
        self.app.push_screen(
            TextInputModal("Passphrase", "not stored, never logged", required=True, password=True, confirm=True),
            self._encrypt_with,
        )

    def _file_chosen(self, level: str, key: str) -> None:
        if not key.startswith("file-"):
            return
        index = int(key.removeprefix("file-"))
        if not 0 <= index < len(self._files):
            return
        path = self._files[index][1]
        sealed = self._files[index][2]
        if level == "open":
            self.app.push_screen(
                TextInputModal("Passphrase", "exact passphrase used when sealing", required=True, password=True),
                lambda value: self._decrypt(path, value) if value else None,
            )
        elif sealed:
            self.app.push_screen(
                TextInputModal("Passphrase", "exact passphrase used when sealing", required=True, password=True),
                lambda value: self._begin_verify(path, value) if value else None,
            )
        else:
            self._begin_verify(path)

    def _ask_case(self) -> None:
        self.app.push_screen(
            TextInputModal("Case filter (blank clears)", self._case or "all cases"),
            self._case_filtered,
        )

    def _case_filtered(self, value: str | None) -> None:
        self._case = value or None
        self._render_current()

    def _ask_filter(self, key: str) -> None:
        label = dict(_FILTER_FIELDS)[key]
        self.app.push_screen(
            TextInputModal(f"{label} filter (blank clears)", self._filters.get(key, "")),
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
        self._pop()

    def _begin_job(self, title: str) -> int:
        self._job += 1
        self._show_detail(title, "Working…")
        return self._job

    def _begin_export(self) -> None:
        job = self._begin_job("Export receipt")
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
            passphrase=self._passphrase if self._encrypt else None,
        )
        try:
            receipt = await asyncio.to_thread(bundle_service.export_bundle, manager, request)
        except Exception as exc:  # boundary: service failure is a toast, the popup stays open
            self.call_later(self._job_failed, job, exc)
            return
        self.call_later(self._job_receipt, job, "Export receipt", _receipt_text(receipt))

    def _decrypt(self, path: Path, passphrase: str) -> None:
        job = self._begin_job("Open receipt")
        self.app.run_worker(self._decrypt_job(job, path, passphrase), name=f"export-job-{job}")

    async def _decrypt_job(self, job: int, path: Path, passphrase: str) -> None:
        from trace_core.bundles import service as bundle_service

        try:
            receipt = await asyncio.to_thread(bundle_service.decrypt_bundle, path, passphrase=passphrase)
        except Exception as exc:  # boundary: service failure is a toast, the popup stays open
            self.call_later(self._job_failed, job, exc)
            return
        self.call_later(self._job_receipt, job, "Open receipt", _receipt_text(receipt))

    def _begin_verify(self, path: Path, passphrase: str | None = None) -> None:
        job = self._begin_job("Bundle verdict")
        self.app.run_worker(self._verify_job(job, path, passphrase), name=f"export-job-{job}")

    async def _verify_job(self, job: int, path: Path, passphrase: str | None = None) -> None:
        from trace_core.bundles import service as bundle_service

        try:
            verdict = await asyncio.to_thread(bundle_service.verify_bundle, path, passphrase)
        except Exception as exc:  # boundary: service failure is a toast, the popup stays open
            self.call_later(self._job_failed, job, exc)
            return
        self.call_later(self._job_verdict, job, verdict)

    def _job_receipt(self, job: int, title: str, body: Text) -> None:
        if job != self._job:
            return
        self._last_result = body
        if self._on_receipt is not None:
            self._on_receipt(body)
        self._show_detail(title, body)

    def _job_verdict(self, job: int, verdict: "BundleVerdict") -> None:
        if job != self._job:
            return
        self._show_detail("Bundle verdict", _verdict_text(verdict))

    def _job_failed(self, job: int, exc: Exception) -> None:
        if job != self._job:
            return
        self._hide_detail()
        self.app.notify(sanitize_terminal(str(exc))[:500], severity="error")

    def action_back_or_cancel(self) -> None:
        if self._detail_open:
            self._hide_detail()
            return
        if len(self._stack) > 1:
            self._stack.pop()
            self._render_current()
            return
        self.dismiss(None)

    def action_list_down(self) -> None:
        if not self._detail_open:
            self.query_one(PALETTE_LIST_SELECTOR, ListView).action_cursor_down()

    def action_list_up(self) -> None:
        if not self._detail_open:
            self.query_one(PALETTE_LIST_SELECTOR, ListView).action_cursor_up()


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
