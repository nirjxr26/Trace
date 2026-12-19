"""Audit tab: live ledger stream + detail + scope + raw drawer."""

from rich.text import Text
from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.widgets import DataTable, Input, Static

from trace_core.audit.dto import AuditEventDto, AuditEventSummaryDto, AuditFilterDto
from trace_core.audit.events import parse_details
from trace_core.audit.renderers import action_title, short_action_label, subject_case_label
from trace_core.audit.service import AuditService
from trace_core.core.database.session import DatabaseSessionManager
from trace_core.core.ui.renderers import sanitize_terminal
from trace_core.core.ui.theme import THEME_TOKENS
from trace_core.tui.actions import notify_error
from trace_core.tui.design.text import format_enum_label, kv_row, section_head
from trace_core.tui.design.widgets import ListDetailConfig, ListDetailPane, unknown_command
from trace_core.tui.forms import RawModal, TextInputModal
from trace_core.tui.theme import SELECT_PREFIX, UNSELECTED_PREFIX
from trace_core.tui.widgets import TablePane

TABLE_ID = "audit-table"
AUDIT_HEADER_ID = "audit-header"
AUDIT_DETAIL_ID = "audit-detail"
TABLE_COLUMNS = (("Seq", 7), ("Event", 24))
PAGE_ROWS = 200
MAX_STREAM_ROWS = PAGE_ROWS * 5
PREFETCH_LINES = 20


class AuditView(TablePane[AuditEventSummaryDto]):
    """Top: stream table. Bottom: selected event detail. Filters on top."""

    BINDINGS = [
        Binding("s", "scope", "Scope case"),
        Binding("slash", "search", "Search"),
        Binding("v", "raw", "Raw"),
        Binding("e", "export", "Export"),
        Binding("a", "anchor", "Anchor"),
    ]

    TABLE_ID = TABLE_ID
    HEADER_ID = AUDIT_HEADER_ID
    DETAIL_ID = "audit-right"
    DETAIL_PANE_ID = "audit-right"
    SEARCH_ID = "audit-search"
    COLUMNS = TABLE_COLUMNS

    def __init__(self, session_manager: DatabaseSessionManager | None = None) -> None:
        super().__init__()
        self._manager = session_manager
        self._scope: str | None = None
        self._exhausted = False
        self._capped = False
        self._total = 0
        self._detail_seq: int | None = None
        self._detail: AuditEventDto | None = None
        self._observed_cache: dict | None = None
        self._last_export: Text | None = None

    @property
    def _svc(self) -> AuditService:
        return AuditService(self._manager)

    def compose(self) -> ComposeResult:
        from trace_core.tui.widgets import PagedTable

        def build_table() -> PagedTable:
            table = PagedTable(id=TABLE_ID, cursor_type="row", show_header=False, classes="pane-table")
            table.on_scrolled = self._extend
            return table

        yield ListDetailPane(
            ListDetailConfig(
                top_id="audit-main",
                left_id="audit-left",
                right_id="audit-right",
                detail_id=AUDIT_DETAIL_ID,
                detail_text="Select an event…",
                search_id="audit-search",
                search_placeholder="Search actor, action, case, device, seq...",
                header_id=AUDIT_HEADER_ID,
                table_factory=build_table,
                left_extra=(Static("", id="audit-scope"),),
            )
        )

    def _filter(self, before_seq: int | None = None, limit: int = PAGE_ROWS) -> AuditFilterDto:
        return AuditFilterDto(
            case_number=self._scope,
            search=self.query_one(f"#{self.SEARCH_ID}", Input).value.strip() or None,
            before_seq=before_seq,
            limit=limit,
        )

    def _window(self, before_seq: int | None) -> list[AuditEventSummaryDto]:
        return self._svc.list_event_summaries(self._filter(before_seq))

    def displayed_count(self) -> int:
        return self._total

    def refresh_data(self) -> None:
        """Reload stream + detail. Called on mount, tab switch, and scope change."""
        scope_widget = self.query_one("#audit-scope", Static)
        scope_widget.update(f"Scoped: {self._scope}   (s clears)" if self._scope else "")
        scope_widget.display = bool(self._scope)
        try:
            rows = self._window(None)
        except Exception as exc:  # boundary: every service failure becomes a toast, never a crash
            notify_error(self.app, exc)
            return
        self._exhausted = len(rows) < PAGE_ROWS
        self._capped = False
        self._total = self._total_ledger(len(rows))
        self.fill_table(rows, [str(e.seq) for e in rows])

    def _total_ledger(self, fallback: int | None = None) -> int:
        try:
            return self._svc.count_events(self._filter())
        except Exception as exc:  # boundary: the stream still loads, but a wrong total is never silent
            self.app.notify(f"Audit total unavailable: {exc}", severity="warning")
            return len(self._items) if fallback is None else fallback

    def _near_stream_end(self, table: DataTable) -> bool:
        at_last_row = table.cursor_row is not None and table.cursor_row >= len(self._items) - 1
        near_end = table.max_scroll_y > 0 and table.max_scroll_y - table.scroll_offset.y <= PREFETCH_LINES
        return at_last_row or near_end

    def _report_stream_cap(self) -> None:
        if self._capped:
            return
        self._capped = True
        self.app.notify(
            f"Showing newest {MAX_STREAM_ROWS} — refine search or export for older records.",
            severity="warning",
        )

    def _extend(self) -> None:
        if self._exhausted or not self._items:
            return
        table = self._table()
        if not self._near_stream_end(table):
            return
        if len(self._items) >= MAX_STREAM_ROWS:
            self._report_stream_cap()
            return
        try:
            rows = self._window(self._items[-1].seq)
        except Exception as exc:
            notify_error(self.app, exc)
            return
        self._exhausted = len(rows) < PAGE_ROWS
        self.append_rows(rows, [str(e.seq) for e in rows])

    def _selected_event(self) -> AuditEventDto | None:
        row = self._selected()
        if row is None:
            return None
        if self._detail_seq != row.seq:
            self._detail = self._svc.get_by_seq(row.seq)
            self._detail_seq = row.seq
        return self._detail

    def row_cells(self, event: AuditEventSummaryDto, selected: bool) -> list:  # type: ignore[no-untyped-def]
        prefix = SELECT_PREFIX if selected else UNSELECTED_PREFIX
        return [f"{prefix}{event.seq}", short_action_label(event.action)]

    def _observed(self):  # type: ignore[no-untyped-def]
        """Newest observation per node, fetched once per session for this view."""
        if self._observed_cache is None:
            from trace_core.devices.helpers import do_observed_devices

            try:
                self._observed_cache = do_observed_devices(self._manager)
            except Exception:
                self._observed_cache = {}
        return self._observed_cache

    def _append_integrity(
        self, body: Text, event: AuditEventDto, intact: bool | None, hash_ok: bool | None, key_problem: str
    ) -> None:
        from trace_core.tui.theme import DOT_BAD

        section_head(body, "INTEGRITY VERIFICATION")
        if hash_ok is True:
            chain = "Valid"
        elif hash_ok is False:
            chain = "Mismatch"
        else:
            chain = "Not verified"
        kv_row(body, "Chain status", chain)
        signature = "Verified" if event.signature and intact is True and not key_problem else "Not verified"
        kv_row(body, "Signature", signature)
        if key_problem:
            signing = "Development key" if key_problem == "insecure_key" else "Key unavailable"
            kv_row(body, "Signing key", signing)
            body.append("This is a key problem, not evidence of tampering.\n", style=DOT_BAD)

    @staticmethod
    def _detail_verification(e: AuditEventDto) -> tuple[bool | None, bool | None, str]:
        from trace_core.audit.verifier import row_key_problem, verify_event

        try:
            intact = verify_event(
                e.payload_json,
                e.payload_hash,
                e.prev_chain,
                e.chain_hash,
                e.seq,
                signature=e.signature,
                key_id=e.key_id,
            )
        except Exception:
            intact = None
        try:
            hash_ok = verify_event(e.payload_json, e.payload_hash, e.prev_chain, e.chain_hash, e.seq)
        except Exception:
            hash_ok = None
        key_problem = ""
        if intact is not None:
            try:
                key_problem = (
                    row_key_problem(
                        e.payload_json,
                        e.payload_hash,
                        e.prev_chain,
                        e.chain_hash,
                        e.seq,
                        signature=e.signature,
                        key_id=e.key_id,
                    )
                    or ""
                )
            except Exception:
                key_problem = ""
        return intact, hash_ok, key_problem

    def _append_event_details(self, body: Text, e: AuditEventDto, utc: str, ist: str, unreadable: bool) -> None:
        body.append(f"#{e.seq} · {action_title(e.action.value)}\n", style=THEME_TOKENS["accent"])
        section_head(body, "EVENT DETAILS")
        kv_row(body, "Event", e.action.value)
        kv_row(body, "Case", subject_case_label(e.subject_case_number))
        kv_row(body, "Actor", e.actor)
        kv_row(body, "Timestamp", f"{utc} / {ist}")
        if unreadable:
            body.append("unreadable — details cannot be shown\n", style="dim")

    def _append_subject_device(self, body: Text, e: AuditEventDto, details: dict) -> None:
        from trace_core.devices.renderers import device_heading

        section_head(body, "SUBJECT DEVICE")
        node = str(details.get("node") or "")
        if node:
            record = self._observed().get(node)
            serial = e.subject_device_serial or str(details.get("serial") or "")
            body.append(f"  {sanitize_terminal(device_heading(node, record.model if record else None, None))}\n")
            kv_row(body, "Node", node)
            kv_row(body, "Serial", serial)
            kv_row(body, "Evidence label", str(details.get("label") or ""))
        else:
            body.append("  No subject device recorded.\n", style="dim")

    def _append_recorded_changes(self, body: Text, details: dict) -> None:
        from trace_core.audit.renderers import format_change_value
        from trace_core.core.ui.renderers import fit_text

        changed = details.get("changed", [])
        if changed:
            section_head(body, f"RECORDED CHANGES · {len(changed)}")
            before, after = details.get("before", {}), details.get("after", {})
            for field in changed:
                old = fit_text(format_change_value(before.get(field)), 42)
                new = fit_text(format_change_value(after.get(field)), 42)
                kv_row(body, format_enum_label(field), f"{old} → {new}")

    def _show_detail_placeholder(self) -> None:
        from trace_core.tui.theme import detail_placeholder

        self.query_one(f"#{AUDIT_DETAIL_ID}", Static).update(
            detail_placeholder(bool(self._items), "No audit events found — create or close a case.")
        )

    def render_detail(self) -> None:
        from datetime import UTC
        from zoneinfo import ZoneInfo

        e = self._selected_event()
        if e is None:
            self._show_detail_placeholder()
            return
        details = parse_details(e.payload_json)
        unreadable = details is None
        details = details or {}
        intact, hash_ok, key_problem = self._detail_verification(e)
        body = Text()
        utc = e.ts.astimezone(UTC).strftime("%H:%M:%S UTC")
        ist = e.ts.astimezone(ZoneInfo("Asia/Kolkata")).strftime("%H:%M:%S IST")
        self._append_event_details(body, e, utc, ist, unreadable)
        self._append_subject_device(body, e, details)
        self._append_recorded_changes(body, details)
        self._append_integrity(body, e, intact, hash_ok, key_problem)
        self.query_one(f"#{AUDIT_DETAIL_ID}", Static).update(body)

    def run_command(self, command: str) -> None:
        """Entry for the palette."""
        action = command.removeprefix("audit-")
        if action == "export":
            self.action_export()
        elif action == "anchor":
            self.action_anchor()
        else:
            unknown_command(self, command)

    def action_anchor(self) -> None:
        self.app.push_screen(
            TextInputModal("Anchor file to verify the tail against", "/path/to/anchor.json", required=True),
            self._anchor_verified,
        )

    def _anchor_verified(self, path: str | None) -> None:
        if not path:
            return
        self.run_worker(self._anchor_worker(path), name="audit-anchor", group="audit-verify", exclusive=True)

    async def _anchor_worker(self, path: str) -> None:
        import asyncio

        from trace_core.audit.anchor import verify_against_anchor
        from trace_core.audit.helpers import enforce_verify_policy

        def _run() -> str:
            svc = self._svc
            res = svc.verify()
            verify_against_anchor(svc, res, path)
            enforce_verify_policy(res)
            return f"Ledger verified; tail matches {sanitize_terminal(path)}."

        try:
            message = await asyncio.to_thread(_run)
        except Exception as exc:  # boundary: a service failure becomes a toast, never a crash
            notify_error(self.app, exc)
        else:
            self.app.notify(message)
            self.refresh_data()

    def action_scope(self) -> None:
        self.app.push_screen(TextInputModal("Scope to case (blank clears)", "2026-CR-0001"), self._scoped)

    def _scoped(self, value: str | None) -> None:
        self._scope = value or None
        self.refresh_data()

    @on(DataTable.RowHighlighted)
    def _grown(self, event: DataTable.RowHighlighted) -> None:
        if event.data_table.id == self.TABLE_ID:
            self._extend()

    def action_raw(self) -> None:
        e = self._selected_event()
        if e is None:
            self._show_detail_placeholder()
            return
        self.app.push_screen(RawModal(f"seq {e.seq} payload", e.payload_json))

    def action_export(self) -> None:
        from trace_core.tui.forms import ExportHubModal

        self.app.push_screen(
            ExportHubModal(
                last_result=self._last_export,
                session_manager=self._manager,
                on_receipt=self._remember_export,
            )
        )

    def _remember_export(self, receipt: Text) -> None:
        self._last_export = receipt
