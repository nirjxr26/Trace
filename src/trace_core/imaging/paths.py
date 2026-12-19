import json
from pathlib import Path
from typing import NamedTuple
from uuid import UUID

from pydantic import ValidationError

from trace_core.core.fs import check_contained
from trace_core.core.settings import settings
from trace_core.imaging.destination import checkpoint_path, partial_path
from trace_core.imaging.domain import (
    BASE_MANIFEST_LIMITATIONS,
    NO_BLOCKER_LIMITATION,
    BlockerMode,
    EvidenceClass,
    ImagingBadRegion,
    ImagingDestinationError,
    ImagingManifest,
    ImagingOperation,
    ImagingSource,
    ImagingSourceKind,
)
from trace_core.imaging.stream import PIECE_SIZE

_IMAGING_OPERATION = "Imaging operation"


class OperationPaths(NamedTuple):
    case_dir: Path
    partial: Path
    checkpoint: Path
    image: Path
    manifest: Path
    image_relpath: str
    manifest_relpath: str


def operation_paths(case_number: str, operation_id: UUID) -> OperationPaths:
    root = Path(settings.storage_root)
    case_dir = root / "cases" / case_number / "imaging" / str(operation_id)
    check_contained(case_dir, root, what="imaging operation directory")
    image = case_dir / "image.raw"
    manifest = case_dir / "manifest.json"
    resolved_root = root.absolute()
    return OperationPaths(
        case_dir=case_dir,
        partial=partial_path(case_dir),
        checkpoint=checkpoint_path(case_dir),
        image=image,
        manifest=manifest,
        image_relpath=check_contained(image, root, what="imaging artifact").relative_to(resolved_root).as_posix(),
        manifest_relpath=check_contained(manifest, root, what="imaging manifest").relative_to(resolved_root).as_posix(),
    )


def read_manifest_payload(path: Path) -> dict[str, object]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ImagingDestinationError("The imaging manifest could not be read.") from exc
    if not isinstance(payload, dict):
        raise ImagingDestinationError("The imaging manifest is malformed.")
    return payload


def manifest_matches(payload: dict[str, object], operation: ImagingOperation, pieces: tuple[str, ...]) -> bool:
    try:
        manifest = ImagingManifest.model_validate(payload)
    except ValidationError:
        return False
    return all(
        (
            manifest.operation_id == operation.id,
            manifest.case_id == operation.case_id,
            manifest.case_number == operation.case_number,
            manifest.image_relpath == operation.image_relpath,
            manifest.source.node == operation.source_node,
            manifest.source.adapter == operation.source_adapter,
            manifest.limitations == limitations(manifest.source),
            manifest.source.serial == operation.source_serial,
            manifest.source.kind == operation.source_kind,
            manifest.source.size_bytes == operation.source_size_bytes,
            manifest.source.model == operation.source_model,
            manifest.source.protection == operation.source_protection,
            manifest.created_at == operation.created_at,
            operation.readback_sha256 is None or manifest.readback_sha256 == operation.readback_sha256,
            manifest.blocker_mode == manifest.source.blocker_mode == operation.blocker_mode,
            manifest.evidence_class == evidence_class(manifest.source),
            manifest.expected_bytes == operation.expected_bytes == manifest.copied_bytes == operation.copied_bytes,
            manifest.acquisition_sha256 == operation.acquisition_sha256 == manifest.readback_sha256,
            manifest.piecewise.chunk_size == PIECE_SIZE,
            manifest.piecewise.count == len(pieces),
            manifest.piecewise.hashes == pieces,
        )
    )


def check_existing_manifest(
    manifest: Path, operation: ImagingOperation, pieces: tuple[str, ...], regions: tuple[ImagingBadRegion, ...]
) -> None:
    payload = read_manifest_payload(manifest)
    if not manifest_matches(payload, operation, pieces) or bad_regions_from_payload(payload) != regions:
        raise ImagingDestinationError("The existing imaging manifest does not match the verified image.")


def bad_regions_from_payload(payload: dict[str, object]) -> tuple[ImagingBadRegion, ...]:
    raw = payload.get("bad_regions")
    limit = payload.get("offset", payload.get("expected_bytes"))
    if not isinstance(raw, list) or not isinstance(limit, int):
        raise ImagingDestinationError("Missing imaging damage record.")
    try:
        regions = tuple(ImagingBadRegion.model_validate(item, strict=True) for item in raw)
    except ValidationError as exc:
        raise ImagingDestinationError("Invalid imaging damage record.") from exc
    end = 0
    for region in regions:
        if region.offset < end or region.offset + region.length > limit:
            raise ImagingDestinationError("Invalid imaging damage range.")
        end = region.offset + region.length
    return regions


def evidence_class(source: ImagingSource) -> EvidenceClass:
    if source.blocker_mode is BlockerMode.DIRECT:
        return "DIRECT"
    if source.software_write_block is not None:
        return "SOFTWARE_ONLY"
    if source.kind is ImagingSourceKind.FILE:
        return "FIXTURE"
    if source.hardware_write_block:
        return "HARDWARE_WRITE_BLOCK"
    return "UNVERIFIED_WRITE_PROTECTION"


def start_details(source: ImagingSource, paths: OperationPaths | None, *, resumed: bool) -> dict[str, object]:
    image_relpath = paths.image_relpath if paths is not None else None
    manifest_relpath = paths.manifest_relpath if paths is not None else None
    return {
        "source_kind": source.kind.value,
        "source_serial": source.serial,
        "source_size_bytes": source.size_bytes,
        "source_protection": source.protection,
        "source_adapter": source.adapter,
        "synthetic": source.synthetic,
        "expected_bytes": source.size_bytes,
        "image_relpath": image_relpath,
        "manifest_relpath": manifest_relpath,
        "resumed": resumed,
        "evidence_class": evidence_class(source),
        "hardware_write_block": source.hardware_write_block,
        "blocker_mode": source.blocker_mode.value,
        "non_evidentiary": evidence_class(source) != "HARDWARE_WRITE_BLOCK",
        "software_write_block": (
            source.software_write_block.model_dump(mode="json") if source.software_write_block is not None else None
        ),
    }


def limitations(source: ImagingSource) -> tuple[str, ...]:
    if source.blocker_mode is BlockerMode.DIRECT:
        return BASE_MANIFEST_LIMITATIONS + (
            "DIRECT · NOT EVIDENTIARY. Protection was not checked. Other software may have changed the source.",
        )
    software_block = source.software_write_block
    if software_block is not None:
        return BASE_MANIFEST_LIMITATIONS + (
            f"{software_block.label}: kernel {software_block.kernel_version}; "
            f"validation {software_block.validation}; software write blocking is not forensic proof.",
        )
    if source.kind is ImagingSourceKind.FILE:
        return BASE_MANIFEST_LIMITATIONS + ("FIXTURE — NOT EVIDENCE.",)
    if source.blocker_mode is BlockerMode.NONE:
        return BASE_MANIFEST_LIMITATIONS + (NO_BLOCKER_LIMITATION,)
    return BASE_MANIFEST_LIMITATIONS
