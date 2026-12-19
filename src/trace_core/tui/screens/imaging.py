import asyncio
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import PurePath
from time import monotonic
from typing import NamedTuple
from uuid import UUID

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.notifications import SeverityLevel
from textual.timer import Timer
from textual.widgets import DataTable, Input, Static

from trace_core.cases.dto import CaseFilterDto
from trace_core.cases.service import CaseService
from trace_core.core.database.session import DatabaseSessionManager
from trace_core.core.sealed import ALGORITHM
from trace_core.core.sealed import KDF_ITERATIONS as ITERATIONS
from trace_core.core.ui.theme import THEME_HEX, THEME_TOKENS
from trace_core.devices.renderers import format_bytes
from trace_core.imaging.domain import ImagingInterruptedError, ImagingOperation, ImagingSourceKind, ImagingState
from trace_core.imaging.paths import bad_regions_from_payload, operation_paths
from trace_core.imaging.service import ImagingInspection, ImagingService
from trace_core.tui.actions import notify_error, run_guarded
from trace_core.tui.design.text import format_enum_label, kv_row, section_head, state_label
from trace_core.tui.design.tokens import LABEL_LG
from trace_core.tui.design.widgets import ListDetailConfig, ListDetailPane, ModalFrame, SegmentedProgress
from trace_core.tui.forms import CasePicker, TextInputModal, YesNoModal, _BaseModal
from trace_core.tui.palette import PALETTE_CSS, PALETTE_TITLE_CSS
from trace_core.tui.theme import SELECT_PREFIX, UNSELECTED_PREFIX, detail_placeholder
from trace_core.tui.widgets import TablePane

TABLE_ID = "imaging-table"
HEADER_ID = "imaging-header"
DETAIL_ID = "imaging-dossier"
TABLE_COLUMNS = (("Case", 14), ("Status", 12))
UTC_TIMESTAMP_FORMAT = "%d %b %Y, %H:%M UTC"
BYTE_VERIFIED_REQUIRED = "Select a byte-verified image first."
PIECE_HASHES = "Piece hashes"
_PROGRESS_THROTTLE = 0.25
_PAGE_LIMIT = 100
_LATEST_UNAVAILABLE = object()


class _Stage(NamedTuple):
    tone: str
    status: str = ""


_STAGES = {
    "preflight": _Stage(THEME_HEX["blue"], "0% | checking"),
    "validating": _Stage(THEME_HEX["blue"], "{percent}% | validating saved bytes"),
    "acquiring": _Stage(THEME_HEX["green"]),
    "publishing": _Stage(THEME_HEX["blue"], "{percent}% | publishing"),
    "committing": _Stage(THEME_HEX["blue"], "Saving audit record"),
    "verifying": _Stage(THEME_HEX["amber"], "{percent}% | verifying"),
    "success": _Stage(THEME_HEX["green"], "100% | verified"),
    "sealed": _Stage(THEME_HEX["violet"], "100% | sealed"),
    "failed": _Stage(THEME_HEX["red"], "{percent}% | failed"),
    "cancelled": _Stage(THEME_HEX["amber"], "{percent}% | stopped"),
    "quarantined": _Stage(THEME_HEX["red"], "{percent}% | quarantined"),
}


class _InspectModal(_BaseModal):
    CSS = (
        PALETTE_CSS
        + PALETTE_TITLE_CSS
        + """
#inspect-scroll { height: 14; }
#inspect-page { height: 1; color: $muted; }
"""
    )

    def _head(self, title: str) -> ComposeResult:
        with Vertical(id="palette-box"), Horizontal(id="palette-head"):
            yield Static(title, id="status-title")
            yield Static("esc", id="palette-esc")


class _PagedInspectModal(_InspectModal):
    PAGE_ROWS = 100
    BINDINGS = [
        *_InspectModal.BINDINGS,
        Binding("pageup", "previous_page", "Previous", show=False),
        Binding("pagedown", "next_page", "Next", show=False),
    ]
    heading = ""

    def __init__(self) -> None:
        super().__init__()
        self._start = 0

    def _row_count(self) -> int:
        raise NotImplementedError

    def _row_text(self, index: int) -> str:
        raise NotImplementedError

    def compose(self) -> ComposeResult:
        yield from self._head(self.heading)
        with VerticalScroll(id="inspect-scroll"):
            yield Static(id="inspect-body")
        yield Static(id="inspect-page")

    def on_mount(self) -> None:
        self._paint()

    def _paint(self) -> None:
        total = self._row_count()
        end = min(self._start + self.PAGE_ROWS, total)
        body = "\n".join(self._row_text(index) for index in range(self._start, end))
        self.query_one("#inspect-body", Static).update(body or "No entries.")
        pages = max((total - 1) // self.PAGE_ROWS + 1, 1)
        self.query_one("#inspect-page", Static).update(
            f"{self._start + 1}-{end} of {total} · PgUp/PgDn · page {self._start // self.PAGE_ROWS + 1}/{pages}"
        )

    def action_next_page(self) -> None:
        if self._start + self.PAGE_ROWS < self._row_count():
            self._start += self.PAGE_ROWS
            self._paint()

    def action_previous_page(self) -> None:
        if self._start:
            self._start = max(self._start - self.PAGE_ROWS, 0)
            self._paint()


class PieceHashesModal(_PagedInspectModal):
    heading = PIECE_HASHES

    def __init__(self, hashes: list) -> None:
        super().__init__()
        self._hashes = hashes

    def _row_count(self) -> int:
        return len(self._hashes)

    def _row_text(self, index: int) -> str:
        return f"{index + 1}: {self._hashes[index]}"


class BadRegionsModal(_PagedInspectModal):
    heading = "Bad regions"

    def __init__(self, regions: list[dict]) -> None:
        super().__init__()
        self._regions = regions

    def _row_count(self) -> int:
        return len(self._regions)

    def _row_text(self, index: int) -> str:
        region = self._regions[index]
        return (
            f"Offset {int(region.get('offset', 0)):,} · Length {int(region.get('length', 0)):,} "
            "· Zero-filled · Original data not recovered"
        )


class ImagingProgressModal(_BaseModal):
    """Closeable progress popup. Closing it never cancels the acquisition."""

    CSS = """
    ImagingProgressModal { align: center middle; }
    #progress-box { width: 78; max-width: 100%; height: auto; border: none; background: $surface-elevated; padding: 0; }
    #progress-head { height: auto; align: center middle; background: $form-bg; padding: 1 3; }
    #progress-title { width: 1fr; height: 1; color: $accent; text-style: bold; }
    #progress-esc { width: auto; height: 1; color: $muted; text-align: right; }
    #progress-software, #progress-no-blocker { height: 1; color: $error; text-style: bold; }
    .progress-body { height: auto; padding: 1 3 1 3; }
    #progress-device { height: 1; color: $text; text-style: bold; text-wrap: nowrap; }
    #progress-case { height: 1; color: $accent; }
    #progress-bytes { height: 1; color: $text; text-style: bold; text-wrap: nowrap; margin-top: 1; }
    #progress-track { height: 1; align: center middle; margin-top: 1; }
    #progress-bar { width: 44; height: 1; }
    #progress-status { width: auto; height: 1; color: $muted; margin-left: 2; text-align: left; }
    #progress-metrics { height: 3; margin-top: 1; }
    .metric { width: 1fr; }
    .metric-label { height: 1; color: $muted; }
    .metric-value { height: 1; color: $text; }
    #progress-destination-label { height: 1; color: $muted; }
    #progress-destination { height: 1; color: $text; }
    #progress-note { height: auto; color: $muted; margin-top: 1; }
    """

    def __init__(
        self,
        preview: bool = False,
        *,
        device: str = "—",
        case: str = "—",
        destination: str = "—",
        stage: str = "acquiring",
        software_only: bool = False,
        no_blocker: bool = False,
        resume_offset: int = 0,
    ) -> None:
        super().__init__()
        self._preview = preview
        self._device = device
        self._case = case
        self._destination = destination
        self._stage = stage
        self._software_only = software_only
        self._no_blocker = no_blocker
        self._resume_offset = resume_offset
        self._note = ""
        self._timer: Timer | None = None
        self._done = 0
        self._total = 0
        self._started = monotonic()
        self._preview_target = 4_992_899_481
        self._preview_total = 8_053_063_680
        self._note_widget: Static
        self._bytes_widget: Static
        self._bar_widget: SegmentedProgress
        self._status_widget: Static
        self._elapsed_widget: Static
        self._speed_widget: Static
        self._bad_widget: Static

    def compose(self) -> ComposeResult:
        with ModalFrame(widget_id="progress-box", elevated=True):
            with Horizontal(id="progress-head"):
                yield Static("Evidence Acquisition", id="progress-title")
                yield Static("Esc", id="progress-esc")
            with Vertical(id="progress-body", classes="progress-body"):
                if self._software_only:
                    yield Static("SOFTWARE-ONLY · NOT EVIDENTIARY", id="progress-software")
                if self._no_blocker:
                    yield Static("NO WRITE BLOCKER · NOT EVIDENTIARY", id="progress-no-blocker")
                yield Static(self._device, id="progress-device")
                yield Static(self._case, id="progress-case")
                yield Static("", id="progress-bytes")
                with Horizontal(id="progress-track"):
                    yield SegmentedProgress(id="progress-bar")
                    yield Static("", id="progress-status")
                with Horizontal(id="progress-metrics"):
                    for label, value_id in (
                        ("Read Speed", "progress-speed"),
                        ("Elapsed", "progress-elapsed"),
                        ("Bad regions", "progress-bad"),
                    ):
                        with Vertical(classes="metric"):
                            yield Static(label, classes="metric-label")
                            yield Static("—", id=value_id, classes="metric-value")
                yield Static("Destination", id="progress-destination-label")
                yield Static(self._destination, id="progress-destination")
                yield Static("", id="progress-note")

    def on_mount(self) -> None:
        self._note_widget = self.query_one("#progress-note", Static)
        self._bytes_widget = self.query_one("#progress-bytes", Static)
        self._bar_widget = self.query_one("#progress-bar", SegmentedProgress)
        self._status_widget = self.query_one("#progress-status", Static)
        self._elapsed_widget = self.query_one("#progress-elapsed", Static)
        self._speed_widget = self.query_one("#progress-speed", Static)
        self._bad_widget = self.query_one("#progress-bad", Static)
        self._note_widget.display = False
        self.update_progress(0, self._preview_total if self._preview else 1)
        if self._preview:
            self._timer = self.set_interval(0.02, self._preview_tick)

    def on_unmount(self) -> None:
        if self._timer is not None:
            self._timer.stop()
            self._timer = None

    def _preview_tick(self) -> None:
        step = self._preview_target / 60
        done = min(self._preview_target, self._done + step)
        self.update_progress(int(done), self._preview_total)
        if done >= self._preview_target and self._timer is not None:
            self._timer.stop()
            self._timer = None

    def set_stage(self, stage: str, note: str = "") -> None:
        if stage != self._stage and stage in {"acquiring", "validating", "publishing", "verifying"}:
            self._started = monotonic()
            self._total = self._done = self._resume_offset = 0
        self._stage = stage if stage in _STAGES else "acquiring"
        self._note = note
        self._note_widget.update(note)
        self._note_widget.display = bool(note)
        self.update_progress(self._done, self._total)

    def update_progress(self, done: int, total: int) -> None:
        if self._stage == "acquiring" and self._total == 0:
            self._resume_offset = done
        self._done = done
        self._total = total
        elapsed = max(0, int(monotonic() - self._started))
        if self._preview:
            ratio = min(1.0, done / self._preview_target) if self._preview_target else 0.0
            elapsed = round(38 * ratio)
            eta = round(62 - 38 * ratio)
            speed = "124 MB/s"
            bad = "0"
        else:
            rate = max(0, done - self._resume_offset) / elapsed if elapsed > 0 else 0.0
            speed = f"{format_bytes(int(rate))}/s" if rate > 0 else "—"
            eta = int(max(0, total - done) / rate) if rate > 0 else 0
            bad = "—"
        percent = round(done * 100 / total) if total else 0
        stage = _STAGES.get(self._stage, _STAGES["acquiring"])
        status = stage.status.format(percent=percent) if stage.status else f"{percent}% | ETA: {eta}s"
        color = stage.tone
        self._bytes_widget.update(f"{format_bytes(done)} / {format_bytes(total)}")
        self._bar_widget.set_progress(done / total if total else 0.0, color)
        self._status_widget.update(status)
        self._status_widget.styles.color = color
        self._elapsed_widget.update(f"{elapsed // 60:02d}:{elapsed % 60:02d}")
        self._speed_widget.update(speed)
        self._bad_widget.update(bad)


class _Verdicts(NamedTuple):
    acquisition: str
    acquisition_style: str
    integrity: str
    integrity_style: str
    evidence: str
    evidence_style: str
    evidence_class: str


class _DossierFacts(NamedTuple):
    piece: dict
    encryption: dict
    digest: str
    readback: str
    verified: bool
    image_path: str
    manifest_path: str
    sealed: str
    stopped: str
    zero_filled: int
    expected: int
    copied: int


def _acquisition_verdict(state: ImagingState, expected: int, copied: int, bad_regions: list[dict]) -> tuple[str, str]:
    if state is ImagingState.PREPARING:
        return "PREPARING", THEME_TOKENS["muted"]
    if state is ImagingState.ACQUIRING:
        return "ACQUIRING", THEME_HEX["blue"]
    if state is ImagingState.VERIFYING:
        return "VERIFYING", THEME_HEX["amber"]
    if state is ImagingState.FAILED or state is ImagingState.QUARANTINED:
        return "FAILED", THEME_HEX["red"]
    if state is ImagingState.INTERRUPTED or copied < expected or bad_regions:
        return "PARTIAL", THEME_HEX["amber"]
    return "COMPLETE", THEME_HEX["green"]


def _integrity_verdict(
    state: ImagingState,
    digest: str,
    readback: str,
    latest_verified: bool | None = None,
    latest_unavailable: bool = False,
) -> tuple[str, str]:
    if state is ImagingState.QUARANTINED:
        return "VERIFICATION FAILED", THEME_HEX["red"]
    if latest_unavailable:
        return "CHECK UNAVAILABLE", THEME_HEX["amber"]
    if latest_verified is False:
        return "LATEST CHECK FAILED", THEME_HEX["red"]
    if state is ImagingState.VERIFYING:
        return "VERIFYING", THEME_HEX["amber"]
    if not digest or not readback or state is not ImagingState.BYTE_VERIFIED:
        return "NOT VERIFIED", THEME_TOKENS["muted"]
    if digest == readback:
        return "HASH MATCH", THEME_HEX["green"]
    return "HASH MISMATCH", THEME_HEX["red"]


def _evidence_warning(operation: ImagingOperation, verdicts: _Verdicts) -> str | None:
    if operation.blocker_mode.value == "DIRECT":
        return "Direct capture. Protection was not checked. Other software may have changed the drive."
    if verdicts.evidence_class == "SOFTWARE_ONLY":
        return "Software-only write blocking. Not evidentiary."
    if operation.blocker_mode.value == "NONE" and operation.source_kind is not ImagingSourceKind.FILE:
        return "No hardware write blocker was used. Not evidentiary."
    if verdicts.evidence_class == "UNVERIFIED_WRITE_PROTECTION":
        return "Write protection unverified."
    return None


def _evidence_verdict(operation: ImagingOperation, manifest: dict[str, object]) -> tuple[str, str, str]:
    evidence_class = str(manifest.get("evidence_class") or "")
    if operation.blocker_mode.value == "DIRECT":
        return "DIRECT · NOT EVIDENTIARY", THEME_HEX["red"], "DIRECT"
    source = manifest.get("source")
    if (
        evidence_class == "HARDWARE_WRITE_BLOCK"
        and operation.blocker_mode.value == manifest.get("blocker_mode") == "HARDWARE"
        and isinstance(source, dict)
        and source.get("hardware_write_block") is True
        and source.get("protection") == operation.source_protection == "READ_ONLY"
        and operation.source_kind is ImagingSourceKind.OS
    ):
        return "HARDWARE ATTESTED", THEME_HEX["green"], evidence_class
    if evidence_class == "SOFTWARE_ONLY":
        return "SOFTWARE-ONLY", THEME_HEX["amber"], evidence_class
    if operation.source_kind is ImagingSourceKind.FILE:
        return "NOT APPLICABLE", THEME_TOKENS["muted"], evidence_class
    if evidence_class == "UNVERIFIED_WRITE_PROTECTION":
        return "UNVERIFIED", THEME_HEX["amber"], evidence_class
    if operation.source_protection == "WRITABLE":
        return "NOT PROTECTED", THEME_HEX["red"], evidence_class
    return "UNKNOWN", THEME_HEX["amber"], evidence_class


def _synthetic_source(operation: ImagingOperation, manifest: dict[str, object]) -> bool:
    synthetic = manifest.get("synthetic")
    if isinstance(synthetic, bool):
        return synthetic
    return (operation.source_serial or "").startswith("SYNTH-")


def _failure_label(operation: ImagingOperation) -> str:
    return format_enum_label(operation.failure_category.value) if operation.failure_category else ""


class ImagingView(TablePane[ImagingOperation]):
    BINDINGS = [
        Binding("n", "reserve", "Reserve"),
        Binding("a", "acquire", "Acquire"),
        Binding("p", "acquire_physical", "Protected physical"),
        Binding("b", "acquire_no_blocker", "No blocker (NOT EVIDENTIARY)"),
        Binding("v", "verify", "Verify"),
        Binding("s", "seal", "Seal"),
        Binding("u", "unseal", "Unseal"),
        Binding("x", "cancel", "Cancel"),
        Binding("c", "change_case", "Case"),
        Binding("slash", "search", "Search"),
        Binding("ctrl+d", "toggle_preview", "Preview data", show=False),
        Binding("ctrl+a", "toggle_advanced", "Advanced details", show=False),
        Binding("ctrl+g", "preview_progress", "Progress popup preview", show=False),
        Binding("ctrl+h", "bad_regions", "All bad regions", show=False),
        Binding("ctrl+k", "piece_hashes", PIECE_HASHES, show=False),
        Binding("alt+s", "acquire_software", "Software-block acquire", show=False),
    ]

    TABLE_ID = TABLE_ID
    HEADER_ID = HEADER_ID
    DETAIL_ID = DETAIL_ID
    SEARCH_ID = "imaging-search"
    COLUMNS = TABLE_COLUMNS

    def __init__(self, session_manager: DatabaseSessionManager | None = None) -> None:
        super().__init__()
        self._manager = session_manager
        self._case_number: str | None = None
        self._cancel: threading.Event | None = None
        self._progress: tuple[int, int] | None = None
        self._progress_modal: ImagingProgressModal | None = None
        self._active_token: object | None = None
        self._closing = False
        self._preview = False
        self._advanced = False
        self._manifest_error_id: UUID | None = None
        self._dossier_manifest: dict[str, object] = {}
        self._inspection_cache: dict[UUID, ImagingInspection] = {}
        self._inspection_unavailable: set[UUID] = set()
        self._latest_cache: dict[UUID, object] = {}
        self._total: int | None = None

    @property
    def _service(self) -> ImagingService:
        return ImagingService(self._manager)

    def compose(self) -> ComposeResult:
        yield ListDetailPane(
            ListDetailConfig(
                top_id="imaging-top",
                left_id="imaging-left",
                right_id="imaging-right",
                detail_id=DETAIL_ID,
                detail_text="Select an operation…",
                search_id="imaging-search",
                search_placeholder="Search case, node, serial...",
                header_id=HEADER_ID,
                table_factory=lambda: DataTable(
                    id=TABLE_ID, cursor_type="row", show_header=False, classes="pane-table"
                ),
            )
        )

    def on_unmount(self) -> None:
        self._closing = True
        if self._cancel is not None:
            self._cancel.set()
        self.workers.cancel_group(self, "imaging")
        self.workers.cancel_group(self, "imaging-actions")
        super().on_unmount()

    def _if_live(self, action: Callable[[], None]) -> None:
        if not self._closing and self.is_mounted:
            action()

    def set_case(self, case_number: str) -> None:
        self._case_number = case_number
        self._preview = False
        self._progress = None
        self.clear_rows()
        self.refresh_data()

    def focus_default(self) -> None:
        self._table().focus()

    def displayed_count(self) -> int:
        return len(self._items)

    def total_count(self) -> int | None:
        return self._total

    def refresh_data(self) -> None:
        self._inspection_cache.clear()
        self._inspection_unavailable.clear()
        self._latest_cache = {}
        query = self.query_one("#imaging-search", Input).value.strip() or None
        try:
            if self._case_number:
                operations = self._service.list_for_case(self._case_number, search=query)
                total = (
                    None
                    if len(operations) < _PAGE_LIMIT
                    else self._service.count_for_case(self._case_number, search=query)
                )
            else:
                operations = self._service.list_recent(search=query)
                total = None if len(operations) < _PAGE_LIMIT else self._service.count_recent(search=query)
            self._total = len(operations) if total is None else total
            try:
                self._latest_cache.update(self._service.latest_verifications(operations))
            except Exception:
                self._latest_cache = {}
        except Exception as exc:
            notify_error(self.app, exc)
            return
        self.fill_table(operations, [str(operation.id) for operation in operations])

    def row_cells(self, operation: ImagingOperation, selected: bool) -> list[str]:
        prefix = SELECT_PREFIX if selected else UNSELECTED_PREFIX
        state = state_label(operation.state.value)
        return [
            f"{prefix}{operation.case_number}",
            state,
        ]

    def _selected_operation(self) -> ImagingOperation | None:
        return self._selected()

    def render_detail(self) -> None:
        operation = self._selected_operation()
        if operation is None and not self._preview:
            self.query_one(f"#{DETAIL_ID}", Static).update(
                detail_placeholder(bool(self._items), "No imaging operations.")
            )
            return
        body = Text()
        if self._preview:
            sample = self._sample_operation()
            manifest = self._sample_manifest()
            body.append("SAMPLE — NOT EVIDENCE\n", style=f"bold {THEME_HEX['amber']}")
            self._append_full_dossier(body, sample, manifest, None, self._advanced)
        else:
            assert operation is not None
            manifest = self._manifest_for_render(operation)
            self._append_full_dossier(body, operation, manifest, self._progress, self._advanced)
        self._dossier_manifest = manifest
        body.append(
            f"\nCtrl+A — {'collapse' if self._advanced else 'expand'} advanced details\n",
            style="dim",
        )
        self.query_one(f"#{DETAIL_ID}", Static).update(body)

    def action_toggle_preview(self) -> None:
        self._preview = not self._preview
        self.render_detail()

    def action_toggle_advanced(self) -> None:
        self._advanced = not self._advanced
        self.render_detail()

    def action_bad_regions(self) -> None:
        raw = self._dossier_manifest.get("bad_regions")
        regions = [region for region in raw if isinstance(region, dict)] if isinstance(raw, list) else []
        operation = self._selected_operation()
        if operation and self._dossier_manifest.get("bad_region_count", len(regions)) != len(regions):
            self.run_worker(self._piece_worker(operation.id, damage=True), group="imaging-actions", exclusive=True)
        elif regions:
            self.app.push_screen(BadRegionsModal(regions))

    def action_piece_hashes(self) -> None:
        operation = self._selected_operation()
        if operation is None:
            if self._preview:
                piece = self._dossier_manifest.get("piecewise")
                hashes = piece.get("hashes") if isinstance(piece, dict) else None
                if isinstance(hashes, list) and hashes:
                    self.app.push_screen(PieceHashesModal(hashes))
            return
        self.run_worker(
            self._piece_worker(operation.id), name="imaging-pieces", group="imaging-actions", exclusive=True
        )

    @staticmethod
    def _sample_operation() -> ImagingOperation:
        digest = "9f2c1a7b4e6d5830f1a2b3c4d5e6f708192a3b4c5d6e7f8091a2b3c4d5e6f708"
        when = datetime(2026, 11, 21, 9, 15, tzinfo=UTC)
        return ImagingOperation(
            id=UUID("c68aac89-bd30-4c73-91ca-4d878e09c370"),
            case_id=UUID("21b9a1c2-3d4e-4f50-8a61-7b2c3d4e5f60"),
            case_number="2026-CR-0001",
            state=ImagingState.BYTE_VERIFIED,
            created_at=when,
            created_by="examiner@trace.local",
            updated_at=when,
            source_node="\\\\.\\PhysicalDrive1",
            source_kind=ImagingSourceKind.OS,
            source_serial="4C530001234567891234",
            source_model="SanDisk Cruzer Blade",
            source_size_bytes=8_000_000_000,
            source_protection="READ_ONLY (hardware blocker)",
            source_adapter="win32",
            source_inspected_at=when,
            expected_bytes=8_000_000_000,
            copied_bytes=7_812_345_678,
            acquisition_sha256=digest,
            readback_sha256=digest,
            image_relpath="cases/2026-CR-0001/imaging/sample/image.raw",
            manifest_relpath="cases/2026-CR-0001/imaging/sample/manifest.json",
            started_at=when,
            finished_at=datetime(2026, 11, 21, 9, 18, 42, tzinfo=UTC),
        )

    @staticmethod
    def _sample_manifest() -> dict[str, object]:
        digest = "9f2c1a7b4e6d5830f1a2b3c4d5e6f708192a3b4c5d6e7f8091a2b3c4d5e6f708"
        return {
            "manifest_version": "trace-imaging-manifest-v1",
            "format": "RAW",
            "byte_integrity": "verified",
            "tool_version": "0.7.6",
            "expected_bytes": 8_000_000_000,
            "copied_bytes": 7_812_345_678,
            "acquisition_sha256": digest,
            "readback_sha256": digest,
            "image_relpath": "cases/2026-CR-0001/imaging/sample/image.raw",
            "created_at": "2026-11-21T09:18:42+00:00",
            "finished_at": "2026-11-21T09:18:42+00:00",
            "piecewise": {
                "algorithm": "SHA-256",
                "chunk_size": 4_194_304,
                "count": 1908,
                "hashes": [digest, digest],
            },
            "bad_regions": [{"offset": 2_145_677_312, "length": 512, "cause": "SOURCE_READ_FAILED"}],
            "encryption": {
                "algorithm": "AES-256-GCM/PBKDF2-SHA256-600k",
                "sealed_relpath": "cases/2026-CR-0001/imaging/sample/image.raw.enc",
                "plaintext_sha256": digest,
                "sealed_size_bytes": 7_812_346_192,
            },
            "limitations": [
                "Byte verification proves only that the destination matches the bytes returned by the source reader.",
                "It does not prove source authenticity, physical write protection, or admissibility.",
            ],
        }

    def _append_full_dossier(
        self,
        body: Text,
        operation: ImagingOperation,
        manifest: dict[str, object],
        progress: tuple[int, int] | None,
        advanced: bool,
    ) -> None:
        expected = operation.expected_bytes or 0
        copied = operation.copied_bytes or 0
        bad = manifest.get("bad_regions")
        bad_regions = [region for region in bad if isinstance(region, dict)] if isinstance(bad, list) else []
        size = manifest.get("bad_region_bytes")
        zero_filled = size if isinstance(size, int) else sum(int(region.get("length", 0)) for region in bad_regions)
        count = manifest.get("bad_region_count")
        piece_raw = manifest.get("piecewise")
        piece = piece_raw if isinstance(piece_raw, dict) else {}
        encryption_raw = manifest.get("encryption")
        seal = self._seal_metadata(operation) or {}
        encryption = {**(encryption_raw if isinstance(encryption_raw, dict) else {}), **seal}
        digest = str(manifest.get("acquisition_sha256") or operation.acquisition_sha256 or "")
        readback = str(manifest.get("readback_sha256") or operation.readback_sha256 or "")
        verified = bool(digest and readback and digest == readback and operation.state is ImagingState.BYTE_VERIFIED)
        image_path = str(manifest.get("image_relpath") or operation.image_relpath or "")
        manifest_path = operation.manifest_relpath or ""
        sealed = str(encryption.get("sealed_relpath", ""))
        stopped = operation.finished_at.strftime(UTC_TIMESTAMP_FORMAT) if operation.finished_at else "—"

        self._dossier_header(body, operation, manifest, progress, expected, copied, bad_regions, digest, readback)
        self._dossier_acquisition(body, operation, primary=not advanced)
        self._dossier_source(body, operation, manifest)
        if not isinstance(bad, list):
            section_head(body, "ACQUISITION RESULTS")
            kv_row(body, "Coverage", "Damage record unavailable", LABEL_LG)
        else:
            self._dossier_results(
                body,
                copied,
                expected,
                zero_filled,
                bad_regions,
                count=count if isinstance(count, int) else len(bad_regions),
                primary=not advanced,
            )
        self._dossier_artifacts(body, image_path, manifest_path, sealed, primary=not advanced)
        if advanced:
            self._dossier_advanced(
                body,
                operation,
                manifest,
                _DossierFacts(
                    piece,
                    encryption,
                    digest,
                    readback,
                    verified,
                    image_path,
                    manifest_path,
                    sealed,
                    stopped,
                    zero_filled,
                    expected,
                    copied,
                ),
            )

    @staticmethod
    def _verdicts(
        operation: ImagingOperation,
        manifest: dict[str, object],
        expected: int,
        copied: int,
        bad_regions: list[dict],
        digest: str,
        readback: str,
        latest_verified: bool | None = None,
        latest_unavailable: bool = False,
    ) -> _Verdicts:
        state = operation.state
        acquisition, acquisition_style = _acquisition_verdict(state, expected, copied, bad_regions)
        integrity, integrity_style = _integrity_verdict(state, digest, readback, latest_verified, latest_unavailable)
        evidence, evidence_style, evidence_class = _evidence_verdict(operation, manifest)
        return _Verdicts(
            acquisition,
            acquisition_style,
            integrity,
            integrity_style,
            evidence,
            evidence_style,
            evidence_class,
        )

    @staticmethod
    def _warnings(
        operation: ImagingOperation,
        manifest: dict[str, object],
        copied: int,
        expected: int,
        bad_regions: list[dict],
        verdicts: _Verdicts,
        manifest_available: bool = True,
        latest: dict[str, object] | None = None,
        latest_unavailable: bool = False,
    ) -> list[str]:
        warnings: list[str] = []
        if copied == 0:
            warnings.append("No source bytes were acquired.")
        if _synthetic_source(operation, manifest):
            warnings.append("Synthetic source. Not evidence.")
        evidence_warning = _evidence_warning(operation, verdicts)
        if evidence_warning:
            warnings.append(evidence_warning)
        if bad_regions:
            warnings.append("Unreadable source regions were zero-filled.")
        if 0 < copied < expected:
            warnings.append("Full source coverage was not achieved.")
        if operation.state is ImagingState.FAILED or operation.state is ImagingState.QUARANTINED:
            warnings.append("Acquisition failed before completion.")
        if verdicts.integrity == "HASH MISMATCH":
            warnings.append("Image bytes no longer match the recorded digest.")
        if latest_unavailable:
            warnings.append("The latest image recheck could not be read.")
        elif latest is not None and latest.get("verified") is False:
            checked = latest.get("checked_at")
            when = f" at {checked}" if checked else ""
            warnings.append(f"The latest image recheck failed{when}. Open the audit record for details.")
        if not manifest_available:
            warnings.append("Manifest unavailable; the damage record is unknown.")
        return warnings

    def _dossier_header(
        self,
        body: Text,
        operation: ImagingOperation,
        manifest: dict[str, object],
        progress: tuple[int, int] | None,
        expected: int,
        copied: int,
        bad_regions: list[dict],
        digest: str,
        readback: str,
    ) -> None:
        latest = self._latest_check(operation)
        latest_unavailable = latest is _LATEST_UNAVAILABLE
        latest_record = latest if isinstance(latest, dict) else None
        recorded = latest_record.get("verified") if latest_record is not None else None
        latest_verified = recorded if isinstance(recorded, bool) else None
        verdicts = self._verdicts(
            operation, manifest, expected, copied, bad_regions, digest, readback, latest_verified, latest_unavailable
        )
        acquisition, acquisition_style, integrity, integrity_style, evidence, evidence_style, _ = verdicts
        body.append(f"{operation.source_model or '—'}\n", style=f"bold {THEME_HEX['title']}")
        body.append(f"RAW acquisition · {operation.case_number}\n\n", style=THEME_TOKENS["accent"])
        for label, value, style in (
            ("Acquisition", acquisition, acquisition_style),
            ("Integrity", integrity, integrity_style),
            ("Evidence", evidence, evidence_style),
        ):
            kv_row(body, label, value, LABEL_LG)
        for warning in self._warnings(
            operation,
            manifest,
            copied,
            expected,
            bad_regions,
            verdicts,
            bool(manifest),
            latest_record,
            latest_unavailable,
        ):
            body.append(f"{warning}\n", style=f"bold {THEME_HEX['amber']}")
        body.append("\n")
        if progress is not None and operation.state in (ImagingState.ACQUIRING, ImagingState.VERIFYING):
            done, total = progress
            percent = done * 100 / total if total else 0
            body.append(f"Coverage   {format_bytes(done)} / {format_bytes(total)}   ({percent:.2f}%)\n\n")
        else:
            percent = copied * 100 / expected if expected else 0.0
            body.append(f"Coverage   {format_bytes(copied)} / {format_bytes(expected)}   ({percent:.2f}%)\n\n")

    def _dossier_source(self, body: Text, operation: ImagingOperation, manifest: dict[str, object]) -> None:
        section_head(body, "SOURCE EVIDENCE")
        kv_row(body, "Device", operation.source_node or "", LABEL_LG)
        kv_row(body, "Serial", operation.source_serial or "", LABEL_LG)
        kv_row(body, "Capacity", f"{(operation.source_size_bytes or 0):,} bytes", LABEL_LG)
        evidence, _, _ = _evidence_verdict(operation, manifest)
        raw = operation.source_protection or "UNKNOWN"
        protection = f"{raw} · {evidence}" if evidence != "NOT APPLICABLE" else raw
        kv_row(body, "Write protection", protection, LABEL_LG)

    @staticmethod
    def _duration(operation: ImagingOperation) -> str:
        if operation.started_at is None or operation.finished_at is None:
            return ""
        seconds = (operation.finished_at - operation.started_at).total_seconds()
        if seconds < 1:
            return "<1s"
        minutes, rest = divmod(int(seconds), 60)
        hours, minutes = divmod(minutes, 60)
        if hours:
            return f"{hours}h {minutes}m {rest}s"
        return f"{minutes}m {rest}s"

    def _dossier_acquisition(self, body: Text, operation: ImagingOperation, *, primary: bool) -> None:
        section_head(body, "ACQUISITION")
        kv_row(body, "Examiner", operation.created_by, LABEL_LG)
        kv_row(
            body,
            "Started",
            operation.started_at.strftime(UTC_TIMESTAMP_FORMAT) if operation.started_at else "",
            LABEL_LG,
        )
        kv_row(
            body,
            "Ended",
            operation.finished_at.strftime(UTC_TIMESTAMP_FORMAT) if operation.finished_at else "",
            LABEL_LG,
        )
        duration = self._duration(operation)
        if duration:
            kv_row(body, "Duration", duration, LABEL_LG)
        if primary and (
            operation.failure_category
            or operation.state in (ImagingState.FAILED, ImagingState.QUARANTINED, ImagingState.INTERRUPTED)
        ):
            reason = _failure_label(operation) or "Acquisition limit reached"
            body.append(f"{reason}\n", style=f"bold {THEME_HEX['amber']}")

    def _dossier_results(
        self,
        body: Text,
        copied: int,
        expected: int,
        zero_filled: int,
        bad_regions: list[dict],
        *,
        primary: bool,
        count: int,
    ) -> None:
        section_head(body, "ACQUISITION RESULTS")
        kv_row(body, "Source read", f"{copied - zero_filled:,} bytes", LABEL_LG)
        if not primary:
            kv_row(body, "Image written", f"{copied:,} bytes", LABEL_LG)
            kv_row(body, "Acquisition scope", "image extent / source capacity", LABEL_LG)
        unacquired = expected - copied
        if unacquired > 0:
            kv_row(body, "Unacquired", f"{unacquired:,} bytes", LABEL_LG)
        if zero_filled > 0:
            kv_row(body, "Zero-filled", f"{zero_filled:,} bytes", LABEL_LG)
        section_head(body, "ACQUISITION EXCEPTIONS")
        if not bad_regions:
            body.append("No acquisition exceptions recorded\n", style="dim")
            return
        label = "unreadable region" if count == 1 else "unreadable regions"
        body.append(f"{count} {label}\n", style=THEME_HEX["amber"])
        for region in bad_regions[:8]:
            kv_row(body, "Offset", f"{int(region.get('offset', 0)):,} bytes", LABEL_LG)
            kv_row(body, "Length", f"{int(region.get('length', 0)):,} bytes", LABEL_LG)
            body.append("Zero-filled · Original data not recovered\n")
        if count > 8:
            body.append(f"View all {count} regions  Ctrl+H\n", style=THEME_HEX["blue"])

    def _dossier_artifacts(
        self,
        body: Text,
        image_path: str,
        manifest_path: str,
        sealed: str,
        *,
        primary: bool,
    ) -> None:
        section_head(body, "EVIDENCE ARTIFACTS")
        rows = (
            (PurePath(image_path).name, self._service.artifact_status(image_path)),
            (PurePath(manifest_path).name, self._service.artifact_status(manifest_path)),
            (PurePath(sealed).name, self._service.artifact_status(sealed) if sealed else "Not present"),
        )
        for name, status in rows:
            if not primary or status != "Not present":
                kv_row(body, name, status, LABEL_LG)

    def _advanced_integrity(self, body: Text, facts: _DossierFacts) -> None:
        piece = facts.piece
        section_head(body, "Integrity & verification")
        kv_row(body, "Acquisition SHA-256", facts.digest, LABEL_LG)
        kv_row(body, "Read-back SHA-256", facts.readback, LABEL_LG)
        kv_row(
            body,
            "Verification scope",
            f"Whole image + {int(piece.get('count', 0)):,} piecewise hashes" if piece else "Whole image only",
            LABEL_LG,
        )
        kv_row(body, "Verification method", "Saved image read-back", LABEL_LG)
        kv_row(body, "Verified at", facts.stopped, LABEL_LG)
        kv_row(body, "Piece size", f"{int(piece.get('chunk_size', 0)):,} bytes" if piece else "", LABEL_LG)
        kv_row(body, "Piece count", str(piece.get("count", "")) if piece else "", LABEL_LG)
        hashes = piece.get("hashes")
        count = len(hashes) if isinstance(hashes, list) else int(piece.get("hash_count", 0))
        kv_row(body, PIECE_HASHES, f"Recorded ({count:,})  Ctrl+K", LABEL_LG)

    def _advanced_acquisition(
        self, body: Text, operation: ImagingOperation, manifest: dict[str, object], facts: _DossierFacts
    ) -> None:
        reason = _failure_label(operation)
        if not reason and facts.copied < facts.expected:
            reason = "Acquisition limit reached"
        section_head(body, "Acquisition metadata")
        kv_row(body, "Acquisition ID", str(operation.id), LABEL_LG)
        kv_row(body, "Format", str(manifest.get("format", "RAW")), LABEL_LG)
        kv_row(body, "Acquisition scope", "image extent / source capacity", LABEL_LG)
        kv_row(body, "Source bytes read", f"{facts.copied - facts.zero_filled:,} bytes", LABEL_LG)
        kv_row(body, "Image bytes written", f"{facts.copied:,} bytes", LABEL_LG)
        kv_row(body, "Unacquired bytes", f"{facts.expected - facts.copied:,} bytes", LABEL_LG)
        kv_row(body, "Zero-filled bytes", f"{facts.zero_filled:,} bytes", LABEL_LG)
        kv_row(body, "Termination reason", reason, LABEL_LG)
        kv_row(body, "Tool version", str(manifest.get("tool_version", "")), LABEL_LG)

    def _advanced_manifest(self, body: Text, manifest: dict[str, object], facts: _DossierFacts) -> None:
        encryption = facts.encryption
        section_head(body, "Manifest & encryption")
        kv_row(body, "Manifest version", str(manifest.get("manifest_version", "")), LABEL_LG)
        kv_row(body, "Manifest created", str(manifest.get("created_at", "")), LABEL_LG)
        cipher, _, kdf = ALGORITHM.partition("/")
        kv_row(body, "Cipher", cipher if encryption else "", LABEL_LG)
        kv_row(body, "Key derivation", kdf if encryption else "", LABEL_LG)
        kv_row(body, "Iterations", f"{ITERATIONS:,}" if encryption else "", LABEL_LG)
        kv_row(
            body,
            "Sealed size",
            f"{int(encryption.get('sealed_size_bytes', 0)):,} bytes" if encryption else "",
            LABEL_LG,
        )
        kv_row(body, "Image path", facts.image_path, LABEL_LG)
        kv_row(body, "Manifest path", facts.manifest_path, LABEL_LG)
        kv_row(body, "Sealed path", facts.sealed, LABEL_LG)

    def _advanced_diagnostics(self, body: Text, operation: ImagingOperation, manifest: dict[str, object]) -> None:
        section_head(body, "Diagnostics & audit")
        kv_row(body, "Source kind", operation.source_kind.value if operation.source_kind else "", LABEL_LG)
        kv_row(body, "Adapter", operation.source_adapter or "", LABEL_LG)
        kv_row(
            body,
            "Inspected at",
            operation.source_inspected_at.strftime(UTC_TIMESTAMP_FORMAT) if operation.source_inspected_at else "",
            LABEL_LG,
        )
        kv_row(body, "Synthetic source", "yes" if _synthetic_source(operation, manifest) else "no", LABEL_LG)
        kv_row(body, "Write protection", operation.source_protection or "Unknown", LABEL_LG)
        kv_row(body, "Blocker mode", str(manifest.get("blocker_mode") or operation.blocker_mode.value), LABEL_LG)
        kv_row(body, "Evidence class", str(manifest.get("evidence_class") or "UNCLASSIFIED"), LABEL_LG)
        kv_row(body, "Audit references", "Acquisition events in Audit tab", LABEL_LG)

    def _dossier_advanced(
        self,
        body: Text,
        operation: ImagingOperation,
        manifest: dict[str, object],
        facts: _DossierFacts,
    ) -> None:
        section_head(body, "ADVANCED DETAILS")
        self._advanced_integrity(body, facts)
        self._advanced_acquisition(body, operation, manifest, facts)
        self._advanced_manifest(body, manifest, facts)
        self._advanced_diagnostics(body, operation, manifest)

    def _inspection(self, operation: ImagingOperation) -> ImagingInspection | None:
        cached = self._inspection_cache.get(operation.id)
        if cached is not None:
            return cached
        if operation.id in self._inspection_unavailable:
            return None
        try:
            inspection = self._service.inspect(operation.id, include_latest=operation.id not in self._latest_cache)
        except Exception:
            self._inspection_unavailable.add(operation.id)
            return None
        self._inspection_cache.clear()
        self._inspection_cache[operation.id] = inspection
        return inspection

    def _seal_metadata(self, operation: ImagingOperation) -> dict[str, object] | None:
        inspection = self._inspection(operation)
        return None if inspection is None else inspection.seal

    def _latest_check(self, operation: ImagingOperation) -> object:
        if operation.id in self._latest_cache:
            return self._latest_cache[operation.id]
        inspection = self._inspection(operation)
        return _LATEST_UNAVAILABLE if inspection is None else inspection.latest

    def _manifest_for_render(self, operation: ImagingOperation) -> dict[str, object]:
        inspection = self._inspection(operation)
        if inspection is None:
            return {}
        if inspection.manifest_error:
            if self._manifest_error_id != operation.id:
                self._manifest_error_id = operation.id
                self.app.notify(f"Manifest unavailable: {inspection.manifest_error}", severity="error")
            return {}
        self._manifest_error_id = None
        return inspection.manifest

    async def _piece_worker(self, operation_id: UUID, *, damage: bool = False) -> None:
        try:
            inspection = await asyncio.to_thread(self._service.inspect, operation_id, include_hashes=True)
            if inspection.manifest_error:
                self.app.notify(inspection.manifest_error, severity="error")
                return
            manifest = inspection.manifest
        except Exception as exc:
            notify_error(self.app, exc)
            return
        selected = self._selected_operation()
        if selected is None or selected.id != operation_id:
            return
        if damage:
            raw = manifest.get("bad_regions")
            if isinstance(raw, list):
                self.app.push_screen(BadRegionsModal(raw))
            return
        piece = manifest.get("piecewise")
        hashes = piece.get("hashes") if isinstance(piece, dict) else None
        if not isinstance(hashes, list) or not hashes:
            self.app.notify("No piece hashes are recorded for this image.", severity="warning")
            return
        self.app.push_screen(PieceHashesModal(hashes))

    def action_change_case(self) -> None:
        def _load(term: str) -> list[tuple[str, str]]:
            cases = CaseService(self._manager).list_cases(
                CaseFilterDto(search=term or None, include_deleted=True, limit=100)
            )
            return [(case.number, case.title) for case in cases]

        self.app.push_screen(CasePicker(_load, title="Choose case for imaging"), self._case_chosen)

    def _case_chosen(self, number: str | None) -> None:
        if number:
            self.set_case(number)

    def action_reserve(self) -> None:
        if not self._case_number:
            self.action_change_case()
            self.app.notify("Choose a case first, then press n.", severity="warning")
            return
        self._reserve_for(self._case_number)

    def _reserve_for(self, case_number: str) -> None:
        def _reserve() -> str:
            self._service.reserve(case_number)
            return "Imaging reservation created."

        run_guarded(self, _reserve)

    def action_preview_progress(self) -> None:
        self.app.push_screen(
            ImagingProgressModal(
                preview=True,
                device="SanDisk Cruzer Blade",
                case="2026-CR-0001 · RAW",
                destination=r"D:\evidence\2026-CR-0001\SanDisk-Cruzer-Blade.raw",
            )
        )

    def action_acquire(self) -> None:
        self._begin_acquisition(physical=False)

    def action_acquire_physical(self) -> None:
        self._begin_acquisition(physical=True)

    def action_acquire_software(self) -> None:
        self._begin_acquisition(physical=True, software_write_block=True)

    def action_acquire_no_blocker(self) -> None:
        self._begin_acquisition(physical=True, no_write_blocker=True)

    def _begin_acquisition(
        self,
        *,
        physical: bool,
        software_write_block: bool = False,
        hardware_write_block: bool = False,
        no_write_blocker: bool = False,
    ) -> None:
        operation = self._selected_operation()
        if operation is None:
            self.app.notify("Select an imaging operation first.", severity="warning")
            return
        resumable = operation.state in {ImagingState.PREPARING, ImagingState.INTERRUPTED}
        recovered = operation.state in {ImagingState.ACQUIRING, ImagingState.VERIFYING} and self._cancel is None
        if not resumable and not recovered:
            self.app.notify(
                "Only a reservation, interrupted image or unowned in-progress operation can be acquired.",
                severity="warning",
            )
            return
        if operation.state is ImagingState.VERIFYING:
            self._start_acquisition(
                operation.id,
                operation.source_node or "verification",
                physical=False,
                no_write_blocker=operation.blocker_mode.value == "DIRECT",
                software_write_block=operation.blocker_mode.value == "SOFTWARE",
            )
            return
        title = "Physical device node" if physical else "Fixture source path"
        if physical and not software_write_block and not no_write_blocker:
            title += " · read-only check required"
        if software_write_block:
            hint = "Linux device, e.g. /dev/sdb · SOFTWARE-ONLY · NOT EVIDENTIARY"
        elif no_write_blocker:
            hint = "device node, e.g. \\\\.\\PhysicalDrive1 · DIRECT · NOT EVIDENTIARY · Source may change"
        elif physical:
            hint = "device node, e.g. \\\\.\\PhysicalDrive1"
        else:
            hint = "file to acquire"
        self.app.push_screen(
            TextInputModal(title, hint, required=True),
            lambda path: self._start_acquisition(
                operation.id,
                path,
                physical=physical,
                software_write_block=software_write_block,
                hardware_write_block=hardware_write_block,
                no_write_blocker=no_write_blocker,
            ),
        )

    def _start_acquisition(
        self,
        operation_id: UUID,
        path: str | None,
        *,
        physical: bool,
        software_write_block: bool = False,
        hardware_write_block: bool = False,
        no_write_blocker: bool = False,
    ) -> None:
        if not path:
            return
        if self._cancel is not None:
            self.app.notify("An imaging operation is already active.", severity="warning")
            return
        prior_modal = self._progress_modal
        if prior_modal is not None and prior_modal.is_mounted:
            prior_modal.dismiss(None)
        self._progress = None
        token = object()
        self._active_token = token
        self._cancel = threading.Event()
        self._preview = False
        operation = self._selected_operation()
        try:
            planned = str(operation_paths(operation.case_number, operation_id).image) if operation is not None else path
        except Exception:
            planned = path
        self._progress_modal = ImagingProgressModal(
            device=(operation.source_model if operation is not None else None) or "—",
            case=f"{operation.case_number} · RAW" if operation is not None and operation.case_number else "RAW",
            destination=planned,
            resume_offset=(operation.copied_bytes or 0) if operation is not None else 0,
            software_only=software_write_block,
            no_blocker=no_write_blocker,
        )
        self.app.push_screen(self._progress_modal)
        self.run_worker(
            self._acquire_worker(
                operation_id,
                path,
                physical,
                self._cancel,
                token,
                software_write_block,
                hardware_write_block,
                no_write_blocker,
            ),
            name="imaging-acquire",
            group="imaging",
            exclusive=True,
        )

    def _active_modal(self, token: object) -> ImagingProgressModal | None:
        if token is not self._active_token:
            return None
        modal = self._progress_modal
        return modal if modal is not None and modal.is_mounted else None

    def _set_acquire_stage(self, token: object, stage: str, note: str = "") -> None:
        modal = self._active_modal(token)
        if modal is not None:
            modal.set_stage(stage, note)

    async def _show_acquire_outcome(
        self,
        token: object,
        stage: str,
        note: str,
        message: str,
        severity: SeverityLevel,
        delay: float,
    ) -> None:
        if token is self._active_token:
            self._cancel = None
        self._set_acquire_stage(token, stage, note)
        self.app.notify(message, severity=severity)
        await asyncio.sleep(delay)

    async def _acquire_worker(
        self,
        operation_id: UUID,
        path: str,
        physical: bool,
        cancel: threading.Event,
        token: object,
        software_write_block: bool = False,
        hardware_write_block: bool = False,
        no_write_blocker: bool = False,
    ) -> None:
        last = 0.0
        current = ""

        def _phase(stage: str, done: int, total: int) -> None:
            nonlocal last, current
            now = monotonic()
            if stage != current:
                current = stage
                self.app.call_from_thread(self._set_acquire_stage, token, stage)
                last = 0.0
            if now - last >= _PROGRESS_THROTTLE or done == total:
                last = now
                self.app.call_from_thread(self._update_progress, done, total, token)

        try:
            if cancel.is_set():
                await self._show_acquire_outcome(
                    token,
                    "cancelled",
                    "Acquisition stopped before it began.",
                    "Acquisition stopped before it began.",
                    "warning",
                    1.0,
                )
                return
            operation = await asyncio.to_thread(
                self._service.acquire,
                operation_id,
                path,
                allow_real_hardware=physical,
                allow_software_write_block=software_write_block,
                attest_hardware_write_block=hardware_write_block,
                no_write_blocker=no_write_blocker,
                phase=_phase,
                cancelled=cancel.is_set,
            )
        except ImagingInterruptedError:
            message = (
                "Stopped. Artifacts retained. Partial direct copies require a fresh capture."
                if no_write_blocker
                else "Stopped. Durable progress retained."
            )
            await self._show_acquire_outcome(
                token,
                "cancelled",
                message,
                message,
                "warning",
                1.0,
            )
        except Exception as exc:
            await self._show_acquire_outcome(token, "failed", str(exc), str(exc), "error", 1.2)
        else:
            if token is self._active_token:
                self._cancel = None
            if operation.case_number:
                self._case_number = operation.case_number
            await self._show_acquire_outcome(
                token, "success", "", self._completion_message(operation), "information", 0.9
            )
        finally:
            if token is self._active_token:
                self._cancel = None
                self._clear_progress(token)
                self._active_token = None
            self._if_live(self.refresh_data)

    def _completion_message(self, operation: ImagingOperation) -> str:
        try:
            regions = bad_regions_from_payload(self._service.manifest_for(operation.id))
        except Exception:
            return "Readback matched. Damage record unavailable."
        if not regions:
            return "Image byte-verified."
        return f"Readback matched; {sum(region.length for region in regions)} bytes were unreadable and zero-filled."

    def _token_allows(self, token: object | None) -> bool:
        return token is None or token is self._active_token

    def _update_progress(self, done: int, total: int, token: object | None = None) -> None:
        if not self._token_allows(token):
            return
        self._progress = (done, total)
        if token is not None:
            modal = self._active_modal(token)
            if modal is not None:
                modal.update_progress(done, total)
        self._if_live(self.render_detail)

    def _clear_progress(self, token: object | None = None) -> None:
        if not self._token_allows(token):
            return
        self._progress = None
        modal = self._progress_modal
        if modal is not None and modal.is_mounted:
            modal.dismiss(None)
        self._progress_modal = None
        self._if_live(self.render_detail)

    def _require_byte_verified(self) -> ImagingOperation | None:
        operation = self._selected_operation()
        if operation is None or operation.state is not ImagingState.BYTE_VERIFIED:
            self.app.notify(BYTE_VERIFIED_REQUIRED, severity="warning")
            return None
        return operation

    def action_verify(self) -> None:
        operation = self._require_byte_verified()
        if operation is None:
            return
        self.run_worker(
            self._verify_worker(operation.id), name="imaging-verify", group="imaging-actions", exclusive=True
        )

    async def _verify_worker(self, operation_id: UUID) -> None:
        try:
            matches = await asyncio.to_thread(self._service.verify_image, operation_id)
        except Exception as exc:
            notify_error(self.app, exc)
        else:
            if matches:
                self.app.notify("Image matches its manifest.")
            else:
                self.app.notify("Image FAILED verification.", severity="error")
            self._if_live(self.refresh_data)

    def action_seal(self) -> None:
        operation = self._require_byte_verified()
        if operation is None:
            return
        self.app.push_screen(
            TextInputModal("Seal passphrase", "passphrase", required=True, password=True, confirm=True),
            lambda passphrase: self._seal(operation.id, passphrase),
        )

    def _seal(self, operation_id: UUID, passphrase: str | None) -> None:
        if not passphrase:
            return
        self.run_worker(
            self._seal_worker(operation_id, passphrase), name="imaging-seal", group="imaging-actions", exclusive=True
        )

    async def _seal_worker(self, operation_id: UUID, passphrase: str) -> None:
        try:
            await asyncio.to_thread(self._service.seal_image, operation_id, passphrase)
        except Exception as exc:
            notify_error(self.app, exc)
        else:
            self.app.notify("Image sealed.")
        self._if_live(self.refresh_data)

    def action_unseal(self) -> None:
        operation = self._require_byte_verified()
        if operation is None:
            return
        self.app.push_screen(
            TextInputModal("Unseal output path", "where to write the raw image", required=True),
            lambda out: self._ask_unseal_passphrase(operation.id, out),
        )

    def _ask_unseal_passphrase(self, operation_id: UUID, out: str | None) -> None:
        if not out:
            return
        self.app.push_screen(
            TextInputModal("Unseal passphrase", "passphrase", required=True, password=True),
            lambda passphrase: self._unseal(operation_id, out, passphrase),
        )

    def _unseal(self, operation_id: UUID, out: str, passphrase: str | None) -> None:
        if not passphrase:
            return
        self.run_worker(
            self._unseal_worker(operation_id, out, passphrase),
            name="imaging-unseal",
            group="imaging-actions",
            exclusive=True,
        )

    async def _unseal_worker(self, operation_id: UUID, out: str, passphrase: str) -> None:
        try:
            path = await asyncio.to_thread(self._service.open_sealed_image, operation_id, passphrase, out)
        except Exception as exc:
            notify_error(self.app, exc)
        else:
            self.app.notify(f"Image unsealed and verified: {path}.")

    def action_cancel(self) -> None:
        if self._cancel is not None:
            self._cancel.set()
            self.app.notify("Cancellation requested; partial image kept for resume.")
            return
        operation = self._selected_operation()
        if operation is None or operation.state not in {ImagingState.PREPARING, ImagingState.INTERRUPTED}:
            self.app.notify("No cancelable imaging operation.", severity="warning")
            return
        self.app.push_screen(
            YesNoModal("Abandon this imaging operation?"),
            lambda ok: self._abandon(operation.id) if ok else None,
        )

    def _abandon(self, operation_id: UUID) -> None:
        def _run() -> str:
            self._service.abandon(operation_id)
            return "Imaging operation abandoned."

        run_guarded(self, _run)

    def run_command(self, command: str) -> None:
        actions = {
            "imaging-reserve": self.action_reserve,
            "imaging-acquire": self.action_acquire,
            "imaging-acquire-physical": self.action_acquire_physical,
            "imaging-acquire-direct": self.action_acquire_no_blocker,
            "imaging-verify": self.action_verify,
            "imaging-seal": self.action_seal,
            "imaging-unseal": self.action_unseal,
            "imaging-change-case": self.action_change_case,
            "imaging-progress-preview": self.action_preview_progress,
        }
        action = actions.get(command)
        if action is not None:
            action()
