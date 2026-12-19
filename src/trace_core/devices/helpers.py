"""Device operation cores shared by the Typer CLI and the REPL shell.

One implementation each, called from both. The CLI keeps its error cards and exit codes;
the shell keeps its flow. Neither re-implements the other, and neither re-derives
validation the service already performs.
"""

import json
from collections.abc import Collection
from pathlib import Path

from trace_core.audit.domain import AuditAction
from trace_core.audit.dto import AuditFilterDto
from trace_core.audit.service import AuditService
from trace_core.cases.service import CaseService
from trace_core.core.database.session import DatabaseSessionManager, db_manager
from trace_core.core.errors import ApplicationError
from trace_core.core.ui.renderers import console
from trace_core.devices.domain import DeviceInfo, ObservedDevice
from trace_core.devices.dto import (
    CaseDeviceLinkDto,
    DeviceInfoDto,
    InspectionDto,
    ObservationDto,
    WpCheckDto,
)
from trace_core.devices.exporter import export_observations
from trace_core.devices.renderers import device_heading
from trace_core.devices.service import KIND_ALL, DeviceService

OVERRIDE_TOKEN = "UNVERIFIED"
_CASE_DEVICE_HISTORY_LIMIT = 500


def _service(session_manager: DatabaseSessionManager | None = None) -> DeviceService:
    return DeviceService(session_manager)


def _to_dtos(devices: list[DeviceInfo], observed: dict[str, ObservedDevice]) -> list[DeviceInfoDto]:
    return [
        DeviceInfoDto.from_domain(
            device,
            record.serial if (record := observed.get(device.node)) is not None else None,
        )
        for device in devices
    ]


def do_enumerate(
    session_manager: DatabaseSessionManager | None,
    kind: str = KIND_ALL,
    *,
    observed: dict[str, ObservedDevice] | None = None,
    audit_recognition: bool = False,
) -> list[DeviceInfoDto]:
    """Discovery only: no persistence, no evidentiary read [D10], [D23]. Audited only
    when the caller asks: explicit CLI/REPL lists pass `audit_recognition`, while the
    TUI refresh and tab-completion stay silent.

    What was previously observed for the same node is carried along so `device history`
    is usable without inspecting first, and so a listed device can be described; that
    read is separate and touches no device."""
    service = _service(session_manager)
    devices = service.list_devices(kind)
    if observed is None:
        observed = service.observed_devices([device.node for device in devices])
    if audit_recognition:
        service.record_recognition(devices, kind, observed)
    return _to_dtos(devices, observed)


do_list = do_enumerate


def do_ambiguous_nodes(session_manager: DatabaseSessionManager | None, nodes: Collection[str]) -> set[str]:
    return _service(session_manager).ambiguous_nodes(nodes)


def do_observed_devices(
    session_manager: DatabaseSessionManager | None, nodes: Collection[str] | None = None
) -> dict[str, ObservedDevice]:
    """Newest recorded identity per node, keyed by node. Backs the case dossier."""
    return _service(session_manager).observed_devices(nodes)


def do_change_token(session_manager: DatabaseSessionManager | None) -> tuple[str, ...]:
    return _service(session_manager).change_token()


def do_inspect(
    session_manager: DatabaseSessionManager | None,
    node: str,
    *,
    allow_real_hardware: bool = False,
) -> InspectionDto:
    inspection = _service(session_manager).inspect_device(node, allow_real_hardware=allow_real_hardware)
    return InspectionDto.from_domain(inspection)


def do_link(
    session_manager: DatabaseSessionManager | None,
    node: str,
    case_number: str,
    *,
    label: str | None = None,
) -> CaseDeviceLinkDto:
    return CaseDeviceLinkDto.from_domain(_service(session_manager).link_device(node, case_number, label=label))


def do_unlink(session_manager: DatabaseSessionManager | None, node: str, case_number: str) -> None:
    _service(session_manager).unlink_device(node, case_number)


def do_case_links(
    session_manager: DatabaseSessionManager | None,
    case_number: str,
    limit: int = 100,
) -> list[CaseDeviceLinkDto]:
    return [CaseDeviceLinkDto.from_domain(o) for o in _service(session_manager).links_for_case(case_number, limit)]


def _case_device_history(session_manager: DatabaseSessionManager | None, case_number: str) -> dict[str, None]:
    history: dict[str, None] = {}
    for event in AuditService(session_manager).list_events(
        AuditFilterDto(case_number=case_number, action=AuditAction.DEVICE_LINKED, limit=_CASE_DEVICE_HISTORY_LIMIT)
    ):
        try:
            node = json.loads(event.payload_json).get("details", {}).get("node")
        except (TypeError, ValueError):
            continue
        if node:
            history.setdefault(str(node))
    return history


def _device_row(
    observed: dict[str, ObservedDevice], node: str, label: str, is_current: bool, ambiguous: bool = False
) -> dict[str, object]:
    record = None if ambiguous else observed.get(node)
    model = record.model if record is not None and record.model else ""
    capacity = record.capacity_bytes if record is not None else None
    return {
        "node": node,
        "label": label,
        "heading": device_heading(node, model or None, capacity),
        "current": is_current,
    }


def do_case_device_rows(
    session_manager: DatabaseSessionManager | None, case_number: str
) -> list[dict[str, object]] | None:
    """Devices ever filed under one case for the CLI dossier. Mirrors the TUI record:
    current links plus ledger-surviving history, headings from the newest observation.

    Returns None (with a dim notice, like `fetch_case_with_history`) when the links or
    the ledger cannot be read — unreadable is not the same as no devices.
    """
    try:
        current = do_case_links(session_manager, case_number)
        observed = do_observed_devices(session_manager)
        history = _case_device_history(session_manager, case_number)
        ambiguous = do_ambiguous_nodes(session_manager, {link.node for link in current} | set(history))
    except ApplicationError as exc:
        console.print(f"[dim]Filed devices unavailable — {exc}[/dim]\n")
        return None

    rows = [_device_row(observed, link.node, link.label or "", True, link.node in ambiguous) for link in current]
    linked_now = {row["node"] for row in rows}
    rows.extend(_device_row(observed, node, "", False, node in ambiguous) for node in history if node not in linked_now)
    return rows


def do_node_case_labels(session_manager: DatabaseSessionManager | None, node: str) -> list[str]:
    """Case numbers filed under one device, tombstoned numbers marked "(purged)"."""
    cases = CaseService(session_manager)
    return [
        f"{link.case_number} (purged)" if cases.is_purged(link.case_number) else link.case_number
        for link in do_node_links(session_manager, node)
    ]


def do_node_case_numbers(session_manager: DatabaseSessionManager | None, node: str) -> list[str] | None:
    """Cases one device is filed under, for the CLI inspection card. None (with a dim
    notice) when the links cannot be read — unreadable is not the same as unfiled."""
    try:
        return do_node_case_labels(session_manager, node)
    except ApplicationError as exc:
        console.print(f"[dim]Filed cases unavailable — {exc}[/dim]\n")
        return None


def do_node_links(session_manager: DatabaseSessionManager | None, node: str) -> list[CaseDeviceLinkDto]:
    return [CaseDeviceLinkDto.from_domain(o) for o in _service(session_manager).links_for_node(node)]


def do_check(
    session_manager: DatabaseSessionManager | None,
    node: str,
    *,
    allow_real_hardware: bool = False,
    acknowledge_unverified_source: bool = False,
    override_reason: str = "",
) -> WpCheckDto:
    """Run the gate. Raises `WriteProtectionError` carrying verdict and evidence on refusal."""
    gate = _service(session_manager).check_device(
        node,
        allow_real_hardware=allow_real_hardware,
        acknowledge_unverified_source=acknowledge_unverified_source,
        override_reason=override_reason,
    )
    return WpCheckDto.from_domain(gate)


def do_history(
    session_manager: DatabaseSessionManager | None,
    serial: str,
    limit: int = 10,
) -> list[ObservationDto]:
    """Prior observations of one identity, newest first."""
    return [ObservationDto.from_domain(o) for o in _service(session_manager).observation_history(serial, limit)]


def do_export(out: str | Path, *, case_number: str | None = None, serial: str | None = None) -> Path:
    with db_manager.session() as session:
        return export_observations(session, out, case_number=case_number, serial=serial)
