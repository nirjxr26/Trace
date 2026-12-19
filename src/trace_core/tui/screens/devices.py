"""Devices tab: enumeration, fingerprint detail, and the write-protection gate.

Every service call goes through the same `helpers.do_*` cores the Typer CLI and the
REPL use, so the three surfaces cannot drift. Hardware strings are attacker-controlled
bytes, so every value reaching the terminal goes through `sanitize_terminal`.
"""

import asyncio
from collections.abc import Callable
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.timer import Timer
from textual.widgets import DataTable, Input, Static
from textual.worker import Worker

from trace_core.core.database.session import DatabaseSessionManager
from trace_core.core.ui.renderers import fit_text, format_india_datetime, sanitize_terminal
from trace_core.core.ui.theme import THEME_HEX, THEME_TOKENS
from trace_core.devices.domain import WpVerdict
from trace_core.devices.dto import DeviceInfoDto, InspectionDto, ObservationDto, WpCheckDto
from trace_core.devices.renderers import display_node, format_bytes, readable_model
from trace_core.tui.actions import confirm_overwrite, notify_error, run_guarded
from trace_core.tui.design.text import NO_SELECTION_DEVICE, format_enum_label, kv_row, section_head, state_label
from trace_core.tui.design.tokens import LABEL_MD
from trace_core.tui.design.widgets import ListDetailConfig, ListDetailPane, unknown_command
from trace_core.tui.theme import SELECT_PREFIX, UNSELECTED_PREFIX
from trace_core.tui.widgets import TablePane, active_tab, matches_query

TABLE_ID = "device-table"
DEVICE_HEADER_ID = "device-header"
DEVICE_DETAIL_ID = "device-detail"
DEVICE_SUMMARY_ID = "device-summary"
TABLE_COLUMNS = (("Device", 15), ("Size", 9))
MAX_PICKER_ROWS = 200
POLL_SECONDS = 1.0
_IMAGING_ROWS_SHOWN = 2
_KIND_CYCLE = {"all": "file", "file": "os", "os": "all"}
_KIND_LABELS = {"all": "All device types", "file": "Image-backed devices", "os": "Physical devices"}
_VERDICT_LABELS = {
    WpVerdict.READ_ONLY: "Software read-only",
    WpVerdict.WRITABLE: "Writable",
    WpVerdict.UNKNOWN: "Unknown",
}


def _device_prompt(prefix: str, node: str, suffix: str) -> Text:
    prompt = Text(prefix)
    prompt.append(sanitize_terminal(node), style=THEME_HEX["blue"])
    prompt.append(suffix)
    return prompt


def _display_name(device: DeviceInfoDto) -> str:
    if device.model_hint:
        return readable_model(device.model_hint)
    return display_node(device.node)


class DevicesView(TablePane[DeviceInfoDto]):
    """Left: enumerated devices. Right: fingerprint, then the write-protection gate."""

    BINDINGS = [
        Binding("i", "inspect", "Inspect"),
        Binding("c", "check", "Check"),
        Binding("a", "acknowledge", "Acknowledge"),
        Binding("k", "kind", "Kind"),
        Binding("l", "link", "Link case"),
        Binding("u", "unlink", "Unlink case"),
    ]

    TABLE_ID = TABLE_ID
    HEADER_ID = DEVICE_HEADER_ID
    DETAIL_ID = "device-right"
    DETAIL_PANE_ID = "device-right"
    SEARCH_ID = "device-search"
    COLUMNS = TABLE_COLUMNS

    def __init__(self, session_manager: DatabaseSessionManager | None = None) -> None:
        super().__init__()
        self._manager = session_manager
        self._kind = "all"
        self._gate: WpCheckDto | None = None
        self._gate_node: str | None = None
        self._inspected: InspectionDto | None = None
        self._refresh_timer: Timer | None = None
        self._scan_worker: Worker[None] | None = None
        self._last_token: tuple[str, ...] | None = None
        self._scan_token: tuple[str, ...] | None = None
        self._scanning = False
        self._scan_pending = False
        self._scan_generation = 0
        self._all_devices: list[DeviceInfoDto] = []
        self._cases_cache: dict[str, list[str]] = {}
        self._imaging_cache: dict[str, list | None] = {}
        self._audit_refs_cache: dict[str, list | None] = {}
        self._summary_widget: Static | None = None
        self._serials: dict[str, str] = {}
        self._history: list[ObservationDto] = []
        self._busy: set[str] = set()

    def on_mount(self) -> None:
        super().on_mount()
        self._refresh_timer = self.set_interval(POLL_SECONDS, self._poll_devices)

    def on_unmount(self) -> None:
        self._scan_generation += 1
        self._scanning = False
        self._scan_pending = False
        self._scan_token = None
        self._last_token = None
        if self._scan_worker is not None:
            self._scan_worker.cancel()
            self._scan_worker = None
        if self._refresh_timer is not None:
            self._refresh_timer.stop()
            self._refresh_timer = None
        super().on_unmount()

    def compose(self) -> ComposeResult:
        yield ListDetailPane(
            ListDetailConfig(
                top_id="device-main",
                left_id="device-left",
                right_id="device-right",
                detail_id=DEVICE_DETAIL_ID,
                detail_text="Select a device…",
                search_id="device-search",
                search_placeholder="Search node or model...",
                header_id=DEVICE_HEADER_ID,
                table_factory=lambda: DataTable(
                    id=TABLE_ID, cursor_type="row", show_header=False, classes="pane-table"
                ),
                left_extra=(Static("", id=DEVICE_SUMMARY_ID, classes="muted"),),
            )
        )

    def activate(self) -> None:
        self._cases_cache.clear()
        self._imaging_cache.clear()
        self._audit_refs_cache.clear()
        self._refresh_if_changed()

    def refresh_data(self) -> None:
        self._start_scan(force=True)

    def _poll_devices(self) -> None:
        if active_tab(self) != "devices":
            return
        self._refresh_if_changed(quiet=True)

    def _refresh_if_changed(self, *, quiet: bool = False) -> None:
        token = self._token()
        if self._scanning:
            if token is not None and self._scan_token is not None and token != self._scan_token:
                self._scan_pending = True
            return
        if token is not None and token == self._last_token:
            return
        self._start_scan(token, quiet=quiet)

    def _start_scan(
        self,
        token: tuple[str, ...] | None = None,
        *,
        force: bool = False,
        quiet: bool = False,
    ) -> None:
        if self._scanning:
            if force:
                self._scan_pending = True
            return
        if token is None:
            token = self._token()
        self._scanning = True
        self._scan_pending = False
        self._scan_token = token
        self._scan_generation += 1
        self._render_summary()
        self._scan_worker = self.run_worker(
            self._scan(self._scan_generation, self._kind, token, quiet),
            name="device-scan",
            group="device-scan",
        )

    async def _scan(self, generation: int, kind: str, token: tuple[str, ...] | None, quiet: bool) -> None:
        import asyncio

        from trace_core.devices.helpers import do_enumerate

        error: Exception | None = None
        devices: list[DeviceInfoDto] = []
        try:
            devices = await asyncio.to_thread(do_enumerate, self._manager, kind)
        except Exception as exc:  # boundary: a service failure becomes a toast, never a crash
            error = exc
        if generation != self._scan_generation or not self.is_attached:
            return
        self._scan_worker = None
        self._scanning = False
        if error is not None:
            if not quiet:
                self.app.notify(str(error), severity="error")
            self._render_summary()
        elif kind != self._kind:
            self._scan_pending = True
            self._render_summary()
        else:
            self._last_token = token
            self._all_devices = devices
            self._serials = {d.node: d.serial for d in devices if d.serial}
            self._render_devices()
        if self._scan_pending:
            self._scan_pending = False
            self._start_scan(quiet=True)

    def search_changed(self) -> None:
        self._render_devices()

    def _token(self) -> tuple[str, ...] | None:
        from trace_core.devices.helpers import do_change_token

        try:
            return do_change_token(self._manager)
        except Exception:
            return None

    def _render_devices(self) -> None:
        query = self.query_one("#device-search", Input).value.strip().lower()
        devices = self._all_devices
        if query:
            devices = [d for d in devices if matches_query(query, d.node, d.model_hint, d.serial)]
        self._render_list(devices)

    def _render_list(self, devices: list[DeviceInfoDto]) -> None:
        self._render_summary()
        self.fill_table(devices, [d.node for d in devices])

    def _render_summary(self) -> None:
        if self._summary_widget is None:
            self._summary_widget = self.query_one(f"#{DEVICE_SUMMARY_ID}", Static)
        self._summary_widget.update(_KIND_LABELS.get(self._kind, self._kind))

    def row_cells(self, device: DeviceInfoDto, selected: bool) -> list:  # type: ignore[no-untyped-def]
        prefix = SELECT_PREFIX if selected else UNSELECTED_PREFIX
        width = TABLE_COLUMNS[0][1] - len(prefix)
        name = fit_text(sanitize_terminal(_display_name(device)), width)
        return [f"{prefix}{name}", format_bytes(device.size_bytes)]

    def render_detail(self) -> None:
        from trace_core.tui.theme import detail_placeholder

        device = self._selected()
        if device is None:
            self.query_one(f"#{DEVICE_DETAIL_ID}", Static).update(
                detail_placeholder(bool(self._items), "No devices visible to this adapter.")
            )
            return
        body = Text()
        device_type = "Physical device" if device.requires_real_hardware_opt_in else "Image-backed device"
        capacity = format_bytes(device.size_bytes) if device.size_bytes is not None else "—"
        body.append(f"{sanitize_terminal(_display_name(device))}\n", style=THEME_TOKENS["accent"])
        body.append(f"{device_type} · {capacity}\n", style="dim")
        section_head(body, "DEVICE DETAILS")
        self._dossier_row(body, "Node", device.node)
        self._dossier_row(body, "Access", "Not confirmed" if device.requires_real_hardware_opt_in else "Confirmed")
        section_head(body, "IDENTITY")
        self._append_fingerprint(body, device)
        section_head(body, "LINKED CASES")
        cases = self._cases_for(device.node)
        if cases is None:
            body.append("  Linked cases unavailable.\n", style="dim")
        elif cases:
            for number in cases:
                body.append(f"  {sanitize_terminal(number)}  Current\n", style=THEME_HEX["value"])
        else:
            body.append("  No linked cases.\n", style="dim")
        section_head(body, "IMAGING")
        self._append_imaging(body, device.node)
        body.append(f"\nINSPECTION HISTORY · {len(self._history)}\n", style=THEME_TOKENS["accent"])
        self._append_history(body)
        if self._gate is not None and self._gate_node == device.node:
            section_head(body, "WRITE PROTECTION")
            self._append_gate(body)
        section_head(body, "AUDIT REFERENCES")
        self._append_audit_refs(body, device)
        self.query_one(f"#{DEVICE_DETAIL_ID}", Static).update(body)

    @staticmethod
    def _dossier_row(body: Text, label: str, value: str) -> None:
        kv_row(body, label, value, LABEL_MD)

    def _refresh_node(self, node: str) -> None:
        """Drop one node's cached cases and repaint. Every mutation that can change which
        cases a device is filed under ends here."""
        self._cases_cache.pop(node, None)
        self._imaging_cache.pop(node, None)
        self._audit_refs_cache.clear()
        self.render_detail()

    def _cases_for(self, node: str) -> list[str] | None:
        """Cases this device is filed under. Cached per node so a dossier repaint never
        hits the database."""
        if node in self._cases_cache:
            return self._cases_cache[node]
        from trace_core.devices.helpers import do_node_case_labels

        try:
            cases = do_node_case_labels(self._manager, node)
        except Exception:
            return None
        self._cases_cache[node] = cases
        return cases

    def _append_fingerprint(self, body: Text, device: DeviceInfoDto) -> None:
        inspection = self._inspected
        if inspection is not None and inspection.device.node == device.node:
            fingerprint = inspection.fingerprint
            serial = fingerprint.serial
            interface = fingerprint.interface.value
            adapter: str = fingerprint.source
            firmware = fingerprint.firmware or ""
            wwn = fingerprint.wwn or ""
            observed = format_india_datetime(inspection.inspected_at)
        else:
            serial = device.serial or ""
            interface = ""
            adapter = ""
            firmware = ""
            wwn = ""
            observed = ""
        self._dossier_row(body, "Serial", serial)
        self._dossier_row(body, "Interface", interface)
        self._dossier_row(body, "Adapter", adapter)
        if firmware:
            self._dossier_row(body, "Firmware", firmware)
        if wwn:
            self._dossier_row(body, "WWN", wwn)
        self._dossier_row(body, "Observed", observed)

    def _append_imaging(self, body: Text, node: str) -> None:
        from trace_core.imaging.service import ImagingService

        inspection = self._inspected
        serial = inspection.fingerprint.serial if inspection and inspection.device.node == node else None
        if node not in self._imaging_cache:
            try:
                self._imaging_cache[node] = ImagingService(self._manager).list_recent_for_node(
                    node, _IMAGING_ROWS_SHOWN, serial=serial
                )
            except Exception:
                self._imaging_cache[node] = None
        operations = self._imaging_cache[node]
        if operations is None:
            body.append("  Imaging records unavailable.\n", style="dim")
            return
        if not operations:
            body.append("  No imaging operations recorded.\n", style="dim")
            return
        if not serial:
            body.append("  Node match only. Device identity is unconfirmed.\n", style="dim")
        for operation in operations:
            state = state_label(operation.state.value)
            copied = format_bytes(operation.copied_bytes) if operation.copied_bytes is not None else "—"
            digest = (operation.acquisition_sha256 or "")[:12]
            line = f"  {state} · {copied}"
            if digest:
                line += f" · SHA-256 {digest}…"
            body.append(f"{line}\n")
            self._dossier_row(body, "Operation", str(operation.id))

    def _append_gate(self, body: Text) -> None:
        gate = self._gate
        if gate is None:
            return
        verdict = _VERDICT_LABELS.get(gate.verdict, format_enum_label(gate.verdict.value))
        self._dossier_row(body, "Verdict", verdict)
        self._dossier_row(body, "Checked", format_india_datetime(gate.checked_at))
        platform = "simulated" if gate.platform == "fake" else gate.platform
        self._dossier_row(body, "Platform", f"{platform} / {gate.adapter_version}")
        if gate.unknown_cause:
            self._dossier_row(body, "Cause", gate.unknown_cause)
        section_head(body, "CHECK RESULTS")
        for check in gate.checks:
            body.append(f"  {sanitize_terminal(check.name):<20}", style="dim")
            body.append(f"{sanitize_terminal(check.result)}\n")
        self._dossier_row(body, "Hardware gate", "Not verified")

    def _append_history(self, body: Text) -> None:
        if not self._history:
            body.append("  No inspections recorded.\n", style="dim")
            return
        for row in self._history:
            action = "Read-only Checked" if row.verdict is not None else "Device Inspected"
            body.append(
                f"  {format_india_datetime(row.inspected_at)}  {action}  {sanitize_terminal(row.inspected_by)}\n"
            )

    def _append_audit_refs(self, body: Text, device: DeviceInfoDto) -> None:
        from trace_core.audit.dto import AuditFilterDto
        from trace_core.audit.service import AuditService

        inspection = self._inspected
        serial = (inspection.fingerprint.serial if inspection else "") or device.serial or ""
        if not serial:
            body.append("  No device serial recorded.\n", style="dim")
            return
        if serial in self._audit_refs_cache:
            events = self._audit_refs_cache[serial]
        else:
            try:
                events = AuditService(self._manager).list_events(AuditFilterDto(device_serial=serial, limit=3))
            except Exception:
                events = None
            self._audit_refs_cache[serial] = events
        if events is None:
            body.append("  Audit references unavailable.\n", style="dim")
            return
        for event in events:
            body.append(f"  {event.action.value}  #{event.seq}\n", style="dim")

    def _selected_node(self) -> str | None:
        device = self._selected()
        return None if device is None else device.node

    def _require_node(self) -> str | None:
        node = self._selected_node()
        if node is None:
            self.app.notify(NO_SELECTION_DEVICE, severity="warning")
        return node

    def action_inspect(self) -> None:
        node = self._require_node()
        if node is None:
            return
        self._authorise(node, lambda allowed: self._do_inspect(node, allowed))

    def action_check(self) -> None:
        node = self._require_node()
        if node is None:
            return
        self._authorise(node, lambda allowed: self._do_check(node, allowed))

    def _authorise(self, node: str, then: Callable[[bool], None]) -> None:
        """Real hardware needs explicit consent, never an implied grant [D24], [D27]."""
        from trace_core.tui.forms import YesNoModal

        selected = self._selected()
        if selected is None or not selected.requires_real_hardware_opt_in:
            then(False)
            return
        self.app.push_screen(
            YesNoModal(_device_prompt("Real hardware. Allow access to ", node, "?")),
            lambda answer: then(bool(answer)) if answer else self.app.notify("Cancelled.", severity="warning"),
        )

    def _run_device_action(self, key: str, work: Callable[[], Any], done: Callable[[Any], None]) -> None:
        if key in self._busy:
            self.app.notify("That device action is already running.", severity="warning")
            return
        self._busy.add(key)

        async def run() -> None:
            try:
                result = await asyncio.to_thread(work)
            except Exception as exc:  # boundary: a service failure becomes a toast, never a crash
                notify_error(self.app, exc)
            else:
                done(result)
            finally:
                self._busy.discard(key)

        self.run_worker(run(), name=key, group="device-actions")

    def _do_inspect(self, node: str, allow_real_hardware: bool) -> None:
        from trace_core.devices.helpers import do_inspect

        def _done(inspection: InspectionDto) -> None:
            self._inspected = inspection
            self._refresh_node(node)
            self.app.notify(f"Recorded fingerprint for {sanitize_terminal(node)}.")

        self._run_device_action(
            f"inspect:{node}",
            lambda: do_inspect(self._manager, node, allow_real_hardware=allow_real_hardware),
            _done,
        )

    def _do_check(self, node: str, allow_real_hardware: bool, acknowledge: bool = False) -> None:
        from trace_core.devices.helpers import do_check

        def _done(check: WpCheckDto) -> None:
            self._gate = check
            self._gate_node = node
            self._refresh_node(node)
            if acknowledge and check.verdict == WpVerdict.UNKNOWN:
                self.app.notify(
                    "Source is UNKNOWN - accepted unverified; the override is in the ledger.",
                    severity="warning",
                )
            else:
                self.app.notify(f"Write protection: {check.verdict.value}.")

        self._run_device_action(
            f"check:{node}",
            lambda: do_check(
                self._manager,
                node,
                allow_real_hardware=allow_real_hardware,
                acknowledge_unverified_source=acknowledge,
            ),
            _done,
        )

    def action_acknowledge(self) -> None:
        node = self._require_node()
        if node is None:
            return
        from trace_core.devices.helpers import OVERRIDE_TOKEN
        from trace_core.tui.forms import TextInputModal

        self.app.push_screen(
            TextInputModal(f"Accept an unverified source (type {OVERRIDE_TOKEN})", OVERRIDE_TOKEN, required=True),
            lambda value: self._do_acknowledged(node, value),
        )

    def _do_acknowledged(self, node: str, value: str | None) -> None:
        from trace_core.devices.helpers import OVERRIDE_TOKEN

        if value is None:
            return
        if value != OVERRIDE_TOKEN:
            self.app.notify(f"Type {OVERRIDE_TOKEN} exactly to accept an unverified source.", severity="warning")
            return
        self._authorise(node, lambda allowed: self._do_check(node, allowed, acknowledge=True))

    def action_kind(self) -> None:
        self._kind = _KIND_CYCLE.get(self._kind, "all")
        self.refresh_data()

    def _open_cases(self, term: str) -> list[tuple[str, str]]:
        """Rows for the picker. Search is the service's, not the modal's, so it matches
        lead_examiner and notes too and is not capped at one page."""
        from trace_core.cases.dto import CaseFilterDto
        from trace_core.cases.service import CaseService

        listed = CaseService(self._manager).list_cases(
            CaseFilterDto(search=term or None, include_deleted=False, limit=MAX_PICKER_ROWS)
        )
        return [(c.number, c.title or "") for c in listed]

    def action_link(self) -> None:
        node = self._require_node()
        if node is None:
            return
        from trace_core.tui.forms import CasePicker

        try:
            if not self._open_cases(""):
                self.app.notify("No open case to file this device under.", severity="warning")
                return
        except Exception as exc:
            notify_error(self.app, exc)
            return
        self.app.push_screen(
            CasePicker(self._open_cases, title="File under case"),
            lambda number: self._linked(node, number),
        )

    def _apply_filing(self, node: str, case_number: str, change: Callable[[], str]) -> None:
        def _run() -> str:
            from trace_core.tui.screens.cases import CasesView

            message = change()
            self._refresh_node(node)
            for cases_view in self.app.query(CasesView):
                cases_view.drop_dossier(case_number)
            return message

        run_guarded(self, _run)

    def _linked(self, node: str, case_number: str | None) -> None:
        if not case_number:
            return
        from trace_core.devices.helpers import do_link

        def _link() -> str:
            link = do_link(self._manager, node, case_number)
            identity = "" if link.serial else " No observation matched; identity is unverified."
            return f"Filed {sanitize_terminal(link.node)} under {link.case_number}.{identity}"

        self._apply_filing(node, case_number, _link)

    def action_unlink(self) -> None:
        node = self._require_node()
        if node is None:
            return
        from trace_core.devices.helpers import do_node_links

        try:
            links = do_node_links(self._manager, node)
        except Exception as exc:
            self.app.notify(f"Could not read filed cases: {sanitize_terminal(str(exc))}", severity="error")
            return
        if not links:
            self.app.notify(f"{sanitize_terminal(node)} is not filed under any case.", severity="warning")
            return
        if len(links) == 1:
            self._confirm_unlink(node, links[0].case_number)
            return
        choices = [(link.case_number, "") for link in links]

        def load(term: str) -> list[tuple[str, str]]:
            wanted = term.strip().lower()
            return [row for row in choices if wanted in row[0].lower()]

        from trace_core.tui.forms import CasePicker

        self.app.push_screen(
            CasePicker(load, title="Remove from which case?"),
            lambda number: self._confirm_unlink(node, number) if number else None,
        )

    def _confirm_unlink(self, node: str, case_number: str) -> None:
        from trace_core.tui.forms import YesNoModal

        self.app.push_screen(
            YesNoModal(_device_prompt("Remove ", node, f" from {case_number}?")),
            lambda answer: self._unlinked(node, case_number, answer),
        )

    def _unlinked(self, node: str, case_number: str, answer: bool | None) -> None:
        if not answer:
            return
        from trace_core.devices.helpers import do_unlink

        def _unlink() -> str:
            do_unlink(self._manager, node, case_number)
            return f"Removed {sanitize_terminal(node)} from {case_number}."

        self._apply_filing(node, case_number, _unlink)

    def run_command(self, command: str) -> None:
        action = command.removeprefix("device-")
        if action == "inspect":
            self.action_inspect()
        elif action == "check":
            self.action_check()
        elif action == "history":
            self._show_history()
        elif action == "link":
            self.action_link()
        elif action == "unlink":
            self.action_unlink()
        elif action == "export":
            self.action_export()
        else:
            unknown_command(self, command)

    def _show_history(self) -> None:
        """Every prior observation of the selected device, newest first."""
        node = self._require_node()
        if node is None:
            return
        serial = self._history_key(node)
        if not serial:
            return

        from trace_core.devices.helpers import do_history

        def _history() -> str:
            rows = do_history(self._manager, serial, 50)
            self._history = rows
            self.render_detail()
            return f"{len(rows)} observation(s) for {sanitize_terminal(node)}."

        run_guarded(self, _history)

    def _history_key(self, node: str) -> str:
        """History is keyed by serial, which the listing now carries.

        The current session's inspection is authoritative; otherwise the serial the
        device list already shows is used, so history is reachable without inspecting.
        A device never seen before has no history yet.
        """
        inspection = self._inspected
        if inspection is not None and inspection.device.node == node:
            return inspection.fingerprint.serial
        serial = self._serials.get(node)
        if serial:
            return serial
        self.app.notify(
            f"No recorded observation for {sanitize_terminal(node)} yet. Press i to inspect it.",
            severity="warning",
        )
        return ""

    def action_export(self) -> None:
        from trace_core.tui.forms import TextInputModal

        self.app.push_screen(TextInputModal("Export device observations to", "devices.jsonl"), self._exported)

    def _exported(self, path: str | None) -> None:
        if not path:
            return
        confirm_overwrite(self, path, lambda: self._do_export(path))

    def _do_export(self, path: str) -> None:
        from trace_core.core.database.session import db_manager
        from trace_core.devices.exporter import export_observations

        def _work() -> object:
            with (self._manager or db_manager).session() as session:
                return export_observations(session, path)

        self._run_device_action(
            f"export:{path}",
            _work,
            lambda out: self.app.notify(f"Exported device observations to {out}."),
        )
