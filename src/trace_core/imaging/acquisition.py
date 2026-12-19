import hashlib
import os
import shutil
import tempfile
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO, Protocol
from uuid import UUID

from trace_core.audit.builder import for_imaging_event
from trace_core.audit.domain import AuditAction
from trace_core.audit.service import AuditService
from trace_core.cases.domain import require_no_active_imaging
from trace_core.cases.repository import SqlAlchemyCaseRepository
from trace_core.cases.service import CaseNotFoundError, InvalidCaseStateError, as_invalid_state
from trace_core.core.canonical import canonical_json
from trace_core.core.clock import now_utc
from trace_core.core.domain import InvariantViolationError
from trace_core.core.errors import AuthorizationError, NotFoundError
from trace_core.core.fs import atomic_write_bytes, ensure_dir, fsync_dir
from trace_core.core.logging import get_logger
from trace_core.core.operators import require_mutator
from trace_core.core.service import BaseService
from trace_core.core.settings import settings
from trace_core.devices.domain import DeviceInfo, DeviceInspection, WpVerdict
from trace_core.devices.service import DeviceService
from trace_core.devices.synthetic import synthetic_serial
from trace_core.imaging.destination import (
    artifact_stat,
    discard_checkpoint,
    open_partial,
    publication_journal,
    publish_image,
    read_checkpoint,
    require_space,
    unchanged,
    verify_image_with_pieces,
    write_checkpoint,
    write_manifest,
)
from trace_core.imaging.domain import (
    INACTIVE_STATES,
    SHA256_HEX_LENGTH,
    BlockerMode,
    ImagingAcquisitionError,
    ImagingBadRegion,
    ImagingDestinationError,
    ImagingDestinationExistsError,
    ImagingFailure,
    ImagingInterruptedError,
    ImagingManifest,
    ImagingManifestError,
    ImagingOperation,
    ImagingPiecewise,
    ImagingPublishError,
    ImagingReadbackError,
    ImagingReadbackFailedError,
    ImagingSource,
    ImagingSourceChangedError,
    ImagingSourceKind,
    ImagingSourceReadError,
    ImagingSourceUnavailableError,
    ImagingState,
    ImagingTransitionError,
    capture_mode,
    require_eligible_case,
)
from trace_core.imaging.paths import (
    _IMAGING_OPERATION,
    OperationPaths,
    bad_regions_from_payload,
    evidence_class,
    limitations,
    operation_paths,
    start_details,
)
from trace_core.imaging.repository import SqlAlchemyImagingRepository
from trace_core.imaging.safety import require_separate_disks
from trace_core.imaging.software_block import preflight_software_write_block
from trace_core.imaging.source import SourceReader, open_source
from trace_core.imaging.stream import (
    CHUNK_SIZE,
    PIECE_SIZE,
    Cancelled,
    HashLike,
    PhaseProgress,
    Progress,
    check_cancelled,
    copy_raw_with_regions,
)

_CHECKPOINT_BYTES = 64 * 1024 * 1024
_PARTIAL_MISMATCH = "The partial image does not match the resume checkpoint."

_AcquiringState = tuple[int, str, tuple[ImagingBadRegion, ...], HashLike, os.stat_result]


class HardwareOptInDevice(Protocol):
    requires_real_hardware_opt_in: bool


class AcquisitionWorkflow(BaseService):
    if TYPE_CHECKING:
        _device_service: DeviceService | None

        def _actor(self) -> str: ...

    def _finish_copy(
        self,
        operation: ImagingOperation,
        source: ImagingSource,
        source_stat: os.stat_result | None,
        paths: OperationPaths,
        offset: int,
        progress: Progress | None,
        cancelled: Cancelled | None,
        state: _AcquiringState | None = None,
        phase: PhaseProgress | None = None,
    ) -> ImagingOperation:
        verifying, bad_regions = self._acquire_bytes(
            operation, source, source_stat, paths, offset, progress=progress, cancelled=cancelled, state=state
        )
        return self._verify_and_publish(verifying, source, paths, bad_regions, cancelled=cancelled, phase=phase)

    def _load_acquirable(self, operation_id: UUID) -> ImagingOperation:
        with self.transaction() as uow:
            require_mutator(uow.session, action="acquire an image")
            operation = SqlAlchemyImagingRepository(uow.session).get(operation_id)
            if operation is None:
                raise NotFoundError(_IMAGING_OPERATION, str(operation_id))
            if operation.state not in {
                ImagingState.PREPARING,
                ImagingState.INTERRUPTED,
                ImagingState.ACQUIRING,
                ImagingState.VERIFYING,
            }:
                raise InvalidCaseStateError("Only an unresolved imaging operation can start acquisition.")
            return operation

    def _device_service_for(
        self, fixture_root: str | Path | None, source_node: str, allow_real_hardware: bool
    ) -> DeviceService:
        if self._device_service is not None:
            return self._device_service
        from trace_core.devices.file_device import FileDevice
        from trace_core.devices.service import DeviceService

        if allow_real_hardware:
            return DeviceService(self.session_manager)
        root = Path(fixture_root) if fixture_root is not None else Path(source_node).expanduser().absolute().parent
        adapter = FileDevice(root)
        return DeviceService(self.session_manager, enumerator=adapter, inspector=adapter, probe=adapter)

    @staticmethod
    def _require_write_block_opt_ins(
        device: HardwareOptInDevice,
        source_node: str,
        allow_real_hardware: bool,
        allow_software_write_block: bool,
        attest_hardware_write_block: bool,
        no_write_blocker: bool,
    ) -> BlockerMode:
        if device.requires_real_hardware_opt_in and not allow_real_hardware:
            raise AuthorizationError(f"{source_node} is real hardware; pass --physical to proceed")
        try:
            return capture_mode(
                physical=allow_real_hardware,
                direct=no_write_blocker,
                software=allow_software_write_block,
                hardware=attest_hardware_write_block,
            )
        except ImagingTransitionError as exc:
            raise AuthorizationError(str(exc)) from exc

    @staticmethod
    def _resolve_source_device(devices: list[DeviceInfo], source_node: str) -> DeviceInfo:
        cleaned = str(source_node).strip()
        exact = [device for device in devices if device.node == cleaned]
        if not exact:
            requested = Path(cleaned).expanduser()
            if requested.name == cleaned:
                exact = [device for device in devices if Path(device.node).name == cleaned]
            else:
                exact = [device for device in devices if Path(device.node).absolute() == requested.absolute()]
        if len(exact) != 1:
            raise ImagingSourceUnavailableError("The source is absent or ambiguous. Refresh the device list and retry.")
        return exact[0]

    @staticmethod
    def _fixture_source_stat(device: DeviceInfo) -> os.stat_result:
        try:
            stat = os.stat(device.node)
        except OSError as exc:
            raise ImagingSourceUnavailableError(
                "The fixture source could not be inspected before acquisition."
            ) from exc
        if stat.st_size != device.size_bytes:
            raise ImagingSourceChangedError("The fixture source changed size before acquisition.")
        return stat

    def _preflight(
        self,
        device_service: DeviceService,
        source_node: str,
        allow_real_hardware: bool,
        operation: ImagingOperation | None,
        allow_software_write_block: bool = False,
        attest_hardware_write_block: bool = False,
        no_write_blocker: bool = False,
        *,
        destination: Path,
    ) -> tuple[ImagingSource, os.stat_result | None]:
        devices = device_service.list_devices()
        device = self._resolve_source_device(devices, source_node)
        mode = self._require_write_block_opt_ins(
            device,
            source_node,
            allow_real_hardware,
            allow_software_write_block,
            attest_hardware_write_block,
            no_write_blocker,
        )
        source_stat: os.stat_result | None = None
        if device.kind.value == ImagingSourceKind.OS.value and not device.node.startswith("\\\\.\\"):
            try:
                source_stat = os.stat(device.node)
            except OSError as exc:
                raise ImagingSourceUnavailableError("Cannot bind the physical source.") from exc
        kind = ImagingSourceKind(device.kind.value)
        if device.size_bytes is None or (kind is ImagingSourceKind.OS and device.size_bytes == 0):
            raise ImagingSourceUnavailableError("The source does not report a usable byte size.")
        if kind is ImagingSourceKind.OS:
            require_separate_disks(device.node, self.session_manager.url, destination)
        if kind is ImagingSourceKind.FILE:
            mode = BlockerMode.NONE
            source_stat = self._fixture_source_stat(device)
        if operation is not None and operation.blocker_mode is not mode:
            raise ImagingSourceUnavailableError("Resume requires the original acquisition mode.")
        inspection = device_service._inspect(device, imaging=True)
        if inspection.device != device or inspection.fingerprint.capacity_bytes != device.size_bytes:
            raise ImagingSourceChangedError("Source identity or capacity changed during inspection.")
        if kind is ImagingSourceKind.OS and (
            inspection.fingerprint.source == "synthetic" or not inspection.fingerprint.serial.value.strip()
        ):
            raise ImagingSourceUnavailableError("Physical imaging requires an identifiable drive.")
        self._require_resume_identity(operation, inspection, device)
        if mode is BlockerMode.DIRECT:
            protection = "NOT_CHECKED"
            adapter = getattr(getattr(device_service, "inspector", None), "adapter_version", "native")
        else:
            gate = device_service._check(device, inspection)
            if gate.verdict is not WpVerdict.READ_ONLY:
                raise ImagingSourceUnavailableError("The source did not pass the read-only gate.")
            protection = gate.verdict.value
            adapter = gate.evidence.adapter_version
        software_write_block = preflight_software_write_block(device.node) if mode is BlockerMode.SOFTWARE else None
        source = ImagingSource(
            node=device.node,
            kind=kind,
            serial=inspection.fingerprint.serial.value,
            model=inspection.fingerprint.model,
            size_bytes=device.size_bytes,
            protection=protection,
            adapter=adapter,
            synthetic=kind is ImagingSourceKind.FILE,
            inspected_at=inspection.inspected_at,
            software_write_block=software_write_block,
            hardware_write_block=mode is BlockerMode.HARDWARE,
            blocker_mode=mode,
        )
        return source, source_stat

    @staticmethod
    def _require_resume_identity(
        operation: ImagingOperation | None, inspection: DeviceInspection, device: DeviceInfo
    ) -> None:
        if operation is None:
            return
        if device.node != operation.source_node or inspection.fingerprint.serial.value != operation.source_serial:
            raise ImagingSourceChangedError("The resumed source is not the device that was originally selected.")
        if inspection.fingerprint.model != operation.source_model or device.kind.value != operation.source_kind:
            raise ImagingSourceChangedError("The resumed source identity changed.")
        if device.size_bytes != operation.expected_bytes:
            raise ImagingSourceChangedError("The resumed source changed size since the original acquisition.")

    def _claim(self, operation: ImagingOperation, source: ImagingSource, paths: OperationPaths) -> ImagingOperation:
        image_relpath, manifest_relpath = paths.image_relpath, paths.manifest_relpath
        with self.transaction() as uow:
            require_mutator(uow.session, action="start an imaging acquisition")
            cases = SqlAlchemyCaseRepository(uow.session)
            case = cases.lock_for_imaging(operation.case_id)
            if case is None:
                raise CaseNotFoundError(operation.case_number)
            try:
                require_eligible_case(case.status, case.is_deleted)
            except ImagingTransitionError as exc:
                raise as_invalid_state(exc) from exc
            imaging = SqlAlchemyImagingRepository(uow.session)
            current = imaging.get(operation.id)
            if current is None:
                raise NotFoundError(_IMAGING_OPERATION, str(operation.id))
            if current.state is not ImagingState.PREPARING:
                raise InvalidCaseStateError("Only a preparing imaging reservation can start acquisition.")
            claimed = imaging.claim_for_acquisition(
                operation.id,
                source,
                source.size_bytes,
                image_relpath,
                manifest_relpath,
                now_utc(),
                source.blocker_mode,
            )
            if claimed is None:
                raise NotFoundError(_IMAGING_OPERATION, str(operation.id))
            actor = self._actor()
            uow.before_commit(
                AuditService(self.session_manager).record_hook(
                    lambda: for_imaging_event(
                        AuditAction.IMAGING_STARTED,
                        case.number,
                        case.id,
                        operation.id,
                        start_details(source, paths, resumed=False),
                    ),
                    actor,
                )
            )
            return claimed

    def _checkpoint_payload(
        self,
        operation: ImagingOperation,
        paths: OperationPaths,
        payload: dict[str, object] | None = None,
        *,
        completed: bool = False,
    ) -> dict[str, Any]:
        if payload is None:
            payload = read_checkpoint(paths.checkpoint)
        if payload is None or not paths.case_dir.is_dir() or (not completed and not paths.partial.is_file()):
            raise ImagingDestinationError("No usable resume checkpoint exists for this operation.")
        if (
            payload.get("operation_id") != str(operation.id)
            or payload.get("blocker_mode") != operation.blocker_mode.value
        ):
            raise ImagingDestinationError("The checkpoint does not match this operation.")
        if payload.get("source_serial") != operation.source_serial:
            raise ImagingSourceChangedError("The resume checkpoint belongs to a different source.")
        if payload.get("expected_bytes") != operation.expected_bytes:
            raise ImagingSourceChangedError("The resume checkpoint belongs to a different image size.")
        expected = operation.expected_bytes
        if expected is None:
            raise ImagingDestinationError("The operation has no expected byte count.")
        offset = payload.get("offset")
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0 or offset > expected:
            raise ImagingDestinationError("The resume checkpoint has an invalid offset.")
        identity = payload.get("partial_identity")
        if (
            payload.get("source_node") != operation.source_node
            or not isinstance(identity, list)
            or len(identity) != 2
            or any(type(number) is not int for number in identity)
            or not isinstance(payload.get("tool_version"), str)
            or not isinstance(payload.get("source"), dict)
            or not isinstance(payload.get("bad_regions"), list)
        ):
            raise ImagingDestinationError(_PARTIAL_MISMATCH)
        if completed:
            if offset != expected or payload.get("digest") != operation.acquisition_sha256:
                raise ImagingDestinationError("The completed checkpoint is inconsistent.")
            return payload
        if paths.partial.is_symlink() or paths.partial.stat().st_size < offset:
            raise ImagingDestinationError(_PARTIAL_MISMATCH)
        return payload

    def _acquiring_state(
        self,
        operation: ImagingOperation,
        paths: OperationPaths,
        payload: dict[str, object] | None = None,
        *,
        cancelled: Cancelled | None = None,
        validating: Progress | None = None,
    ) -> _AcquiringState:
        payload = self._checkpoint_payload(operation, paths, payload)
        offset = payload.get("offset")
        digest = payload.get("digest")
        if not isinstance(offset, int) or not isinstance(digest, str) or len(digest) != SHA256_HEX_LENGTH:
            raise ImagingDestinationError("The checkpoint has no completed-copy digest.")
        regions = self._read_regions(paths.checkpoint, payload)
        hasher = hashlib.sha256()
        pending = iter(regions)
        region = next(pending, None)
        with paths.partial.open("rb") as handle:
            identity = os.fstat(handle.fileno())
            bound = payload.get("partial_identity")
            if bound is None:
                raise ImagingDestinationError(
                    "The resume checkpoint has no file identity; abandon it or recover from the preserved artifacts."
                )
            if bound != [identity.st_dev, identity.st_ino]:
                raise ImagingDestinationError(_PARTIAL_MISMATCH)
            remaining = offset
            validated = 0
            while remaining:
                if cancelled is not None and cancelled():
                    raise ImagingInterruptedError("Acquisition cancelled; a resume checkpoint was written.")
                chunk = handle.read(min(remaining, CHUNK_SIZE))
                if not chunk:
                    raise ImagingDestinationError(_PARTIAL_MISMATCH)
                while region is not None and region.offset < validated + len(chunk):
                    end = region.offset + region.length
                    if any(memoryview(chunk)[max(0, region.offset - validated) : end - validated]):
                        raise ImagingDestinationError("Damage record does not match the saved bytes.")
                    if end > validated + len(chunk):
                        break
                    region = next(pending, None)
                hasher.update(chunk)
                remaining -= len(chunk)
                validated += len(chunk)
                if validating is not None:
                    validating(validated, offset)
            check_cancelled(cancelled)
        if hasher.hexdigest() != digest:
            raise ImagingDestinationError(_PARTIAL_MISMATCH)
        return offset, digest, regions, hasher, identity

    def _resume_claim(
        self, operation: ImagingOperation, source: ImagingSource, started_at: datetime
    ) -> ImagingOperation:
        with self.transaction() as uow:
            require_mutator(uow.session, action="resume an imaging acquisition")
            cases = SqlAlchemyCaseRepository(uow.session)
            case = cases.lock_for_imaging(operation.case_id)
            if case is None:
                raise CaseNotFoundError(operation.case_number)
            imaging = SqlAlchemyImagingRepository(uow.session)
            try:
                require_eligible_case(case.status, case.is_deleted)
                require_no_active_imaging(imaging.has_blocking_operation(case.id))
            except (ImagingTransitionError, InvariantViolationError) as exc:
                raise as_invalid_state(exc) from exc
            claimed = imaging.resume_claim(operation.id, started_at)
            if claimed is None:
                raise NotFoundError(_IMAGING_OPERATION, str(operation.id))
            actor = self._actor()
            uow.before_commit(
                AuditService(self.session_manager).record_hook(
                    lambda: for_imaging_event(
                        AuditAction.IMAGING_STARTED,
                        case.number,
                        case.id,
                        operation.id,
                        start_details(source, None, resumed=True),
                    ),
                    actor,
                )
            )
            return claimed

    def _prepare_writer(
        self, paths: OperationPaths, source: ImagingSource, offset: int, identity: os.stat_result | None
    ) -> BinaryIO:
        case_dir, partial = paths.case_dir, paths.partial
        if identity is None:
            try:
                case_dir.mkdir(exist_ok=False, mode=0o700)
                fsync_dir(case_dir.parent)
            except FileExistsError as exc:
                raise ImagingDestinationExistsError("The imaging operation directory already exists.") from exc
            except OSError as exc:
                raise ImagingDestinationError("The imaging operation directory could not be created.") from exc
        elif not case_dir.is_dir() or not partial.is_file():
            raise ImagingDestinationError("The partial image disappeared before resume.")
        writer = open_partial(partial, resume=identity is not None)
        try:
            self._guard_destination(partial, source)
            if identity is None:
                return writer
            current = os.fstat(writer.fileno())
            if (
                not os.path.samestat(current, identity)
                or current.st_size != identity.st_size
                or current.st_mtime_ns != identity.st_mtime_ns
                or current.st_nlink != 1
            ):
                raise ImagingDestinationError(_PARTIAL_MISMATCH)
            if current.st_size > offset:
                with tempfile.NamedTemporaryFile(dir=case_dir, prefix="uncommitted-", delete=False) as tail:
                    writer.seek(offset)
                    shutil.copyfileobj(writer, tail, CHUNK_SIZE)
                    tail.flush()
                    os.fsync(tail.fileno())
                fsync_dir(case_dir)
                writer.truncate(offset)
            writer.seek(offset)
            return writer
        except BaseException:
            writer.close()
            raise

    @staticmethod
    def _check_synthetic_source(
        source: ImagingSource, stream_digest: str, new_regions: tuple[ImagingBadRegion, ...], offset: int
    ) -> None:
        if source.synthetic and not new_regions and source.serial != synthetic_serial(stream_digest):
            raise ImagingSourceChangedError("The fixture source no longer matches its preflight identity.")

    def _acquire_bytes(
        self,
        operation: ImagingOperation,
        source: ImagingSource,
        source_stat: os.stat_result | None,
        paths: OperationPaths,
        offset: int,
        *,
        progress: Progress | None,
        cancelled: Cancelled | None,
        state: _AcquiringState | None = None,
    ) -> tuple[ImagingOperation, tuple[ImagingBadRegion, ...]]:
        case_dir, checkpoint = paths.case_dir, paths.checkpoint
        writer: BinaryIO | None = None
        reader = open_source(source, source_stat)
        if state is not None:
            offset, _, prior_regions, hasher, identity = state
        else:
            hasher = hashlib.sha256()
            prior_regions = ()
            identity = None
        live_regions = list(prior_regions)
        try:
            ensure_dir(case_dir.parent)
            require_space(case_dir.parent, source.size_bytes - offset)
            reader.open(offset)
            writer = self._prepare_writer(paths, source, offset, identity)
            resume_progress, resume_cancelled = self._checkpoint_callbacks(
                operation, source, checkpoint, offset, progress, cancelled, live_regions, hasher, writer
            )
            copied, digest, bad_regions = copy_raw_with_regions(
                reader,
                writer,
                operation.expected_bytes or 0,
                offset=offset,
                progress=resume_progress,
                digest=hasher,
                cancelled=resume_cancelled,
                regions=live_regions,
            )
            writer.flush()
            os.fsync(writer.fileno())
            identity = os.fstat(writer.fileno())
            writer.close()
            writer = None
            reader.verify_unchanged()
            reader.close()
            self._check_synthetic_source(source, digest, bad_regions, offset)
            write_checkpoint(
                checkpoint, self._checkpoint_data(operation, source, copied + offset, digest, identity, bad_regions)
            )
            check_cancelled(cancelled)
        except ImagingInterruptedError:
            self._close_writer(writer)
            self._close_reader(reader)
            self._fail_operation(
                operation, ImagingFailure.INTERRUPTED, target=ImagingState.INTERRUPTED, checkpoint=checkpoint
            )
            raise
        except Exception as exc:
            self._close_writer(writer)
            self._close_reader(reader)
            recoverable = isinstance(exc, (ImagingSourceUnavailableError, ImagingSourceReadError, OSError, EOFError))
            target = ImagingState.INTERRUPTED if recoverable and checkpoint.is_file() else ImagingState.FAILED
            self._fail_operation(
                operation, _failure_for(exc), target=target, checkpoint=checkpoint if recoverable else None
            )
            if isinstance(exc, (EOFError, BlockingIOError)):
                raise ImagingSourceReadError("The source ended before its reported size.") from exc
            if isinstance(exc, OSError):
                raise ImagingDestinationError("Destination write or sync failed. Check available storage.") from exc
            raise
        verifying = self._mark_verifying(operation, copied + offset, digest, bad_regions, evidence_class(source))
        return verifying, bad_regions

    @staticmethod
    def _checkpoint_data(
        operation: ImagingOperation,
        source: ImagingSource,
        offset: int,
        digest: str,
        identity: os.stat_result,
        bad_regions: tuple[ImagingBadRegion, ...] = (),
    ) -> dict[str, object]:
        return {
            "operation_id": str(operation.id),
            "source": source.model_dump(mode="json"),
            "partial_identity": [identity.st_dev, identity.st_ino],
            "offset": offset,
            "expected_bytes": operation.expected_bytes or 0,
            "source_serial": source.serial,
            "source_node": source.node,
            "evidence_class": evidence_class(source),
            "blocker_mode": source.blocker_mode.value,
            "digest": digest,
            "bad_regions": [region.model_dump() for region in bad_regions],
            "tool_version": settings.version,
            "limitations": list(limitations(source)),
        }

    @staticmethod
    def _checkpoint_callbacks(
        operation: ImagingOperation,
        source: ImagingSource,
        checkpoint: Path,
        offset: int,
        progress: Progress | None,
        cancelled: Cancelled | None,
        regions: list[ImagingBadRegion],
        digest: HashLike,
        writer: BinaryIO,
    ) -> tuple[Progress, Cancelled]:
        position = offset
        saved = offset
        recorded = 0
        journal = checkpoint.with_suffix(".regions")
        region_hash = hashlib.sha256()
        identity = os.fstat(writer.fileno())

        def _write_checkpoint() -> None:
            nonlocal saved, recorded
            writer.flush()
            os.fsync(writer.fileno())
            data = AcquisitionWorkflow._checkpoint_data(operation, source, position, digest.hexdigest(), identity)
            if regions:
                if recorded < len(regions):
                    lines = b"".join(canonical_json(region.model_dump()) + b"\n" for region in regions[recorded:])
                    if not recorded:
                        atomic_write_bytes(journal, lines)
                    else:
                        if journal.is_symlink() or journal.stat().st_nlink != 1:
                            raise ImagingDestinationError("Invalid damage journal.")
                        with journal.open("ab") as handle:
                            handle.write(lines)
                            handle.flush()
                            os.fsync(handle.fileno())
                    region_hash.update(lines)
                    recorded = len(regions)
                data.update(region_count=recorded, region_digest=region_hash.hexdigest())
            write_checkpoint(checkpoint, data)
            saved = position

        def _progress(done: int, total: int) -> None:
            nonlocal position
            position = done
            if done - saved >= _CHECKPOINT_BYTES and done < total:
                _write_checkpoint()
            if progress is not None:
                progress(done, total)

        def _cancelled() -> bool:
            if cancelled is not None and cancelled():
                if position != saved:
                    _write_checkpoint()
                return True
            return False

        if offset == 0:
            _write_checkpoint()
        return _progress, _cancelled

    @staticmethod
    def _close_reader(reader: SourceReader) -> None:
        try:
            reader.close()
        except ImagingSourceReadError:
            get_logger().warning("Source cleanup failed after interruption.")

    @staticmethod
    def _read_regions(checkpoint: Path, payload: dict[str, object]) -> tuple[ImagingBadRegion, ...]:
        count = payload.get("region_count")
        if count is not None:
            if not isinstance(count, int) or count < 1:
                raise ImagingDestinationError("Invalid damage journal count.")
            import json

            digest = hashlib.sha256()
            records = []
            try:
                with checkpoint.with_suffix(".regions").open("rb") as handle:
                    for _ in range(count):
                        line = handle.readline(8192)
                        digest.update(line)
                        records.append(json.loads(line))
            except (OSError, ValueError) as exc:
                raise ImagingDestinationError("Cannot read the damage journal.") from exc
            if digest.hexdigest() != payload.get("region_digest"):
                raise ImagingDestinationError("The damage journal changed.")
            payload = {**payload, "bad_regions": records}
        return bad_regions_from_payload(payload)

    @staticmethod
    def _damage_digest(regions: tuple[ImagingBadRegion, ...]) -> str:
        return hashlib.sha256(canonical_json({"bad_regions": [region.model_dump() for region in regions]})).hexdigest()

    @classmethod
    def _damage_matches(
        cls, details: dict[str, object], regions: tuple[ImagingBadRegion, ...], classification: str
    ) -> bool:
        return (
            details.get("bad_region_count") == len(regions)
            and details.get("bad_region_bytes") == sum(region.length for region in regions)
            and ("region_digest" not in details or details["region_digest"] == cls._damage_digest(regions))
            and details.get("evidence_class", classification) == classification
        )

    def _recover_verification(
        self,
        operation: ImagingOperation,
        paths: OperationPaths,
        *,
        cancelled: Cancelled | None,
        phase: PhaseProgress | None,
    ) -> ImagingOperation:
        payload = self._checkpoint_payload(operation, paths, completed=True)
        source = ImagingSource.model_validate(payload["source"])
        regions = self._read_regions(paths.checkpoint, payload)
        with self.transaction() as uow:
            require_mutator(uow.session, action="recover image verification")
            details = SqlAlchemyImagingRepository(uow.session).verification_details(operation)
        if not self._damage_matches(details, regions, evidence_class(source)) or (
            details.get("source") != source.model_dump(mode="json")
            or details.get("tool_version") != payload.get("tool_version")
            or details.get("limitations") != payload.get("limitations")
            or details.get("acquisition_sha256") != operation.acquisition_sha256
            or source.blocker_mode != operation.blocker_mode
            or source.protection != operation.source_protection
            or source.serial != operation.source_serial
            or source.node != operation.source_node
            or source.model != operation.source_model
            or source.size_bytes != operation.expected_bytes
        ):
            raise ImagingDestinationError("Cannot establish original verification provenance.")
        return self._verify_and_publish(operation, source, paths, regions, cancelled=cancelled, phase=phase)

    def _mark_verifying(
        self,
        operation: ImagingOperation,
        copied: int,
        acquisition_sha256: str,
        bad_regions: tuple[ImagingBadRegion, ...],
        classification: str,
    ) -> ImagingOperation:
        paths = operation_paths(operation.case_number, operation.id)
        checkpoint = self._checkpoint_payload(operation, paths)
        if checkpoint["offset"] != copied or checkpoint["digest"] != acquisition_sha256:
            raise ImagingDestinationError("The durable checkpoint does not match the completed copy.")
        with self.transaction() as uow:
            require_mutator(uow.session, action="verify an imaging acquisition")
            updated = SqlAlchemyImagingRepository(uow.session).mark_verifying(operation.id, copied, acquisition_sha256)
            if updated is None:
                raise NotFoundError(_IMAGING_OPERATION, str(operation.id))
            uow.before_commit(
                AuditService(self.session_manager).record_hook(
                    lambda: for_imaging_event(
                        AuditAction.IMAGING_VERIFYING,
                        operation.case_number,
                        operation.case_id,
                        operation.id,
                        {
                            "copied_bytes": copied,
                            "acquisition_sha256": acquisition_sha256,
                            "region_digest": self._damage_digest(bad_regions),
                            "source": checkpoint["source"],
                            "tool_version": checkpoint["tool_version"],
                            "limitations": checkpoint["limitations"],
                            "evidence_class": classification,
                            "bad_region_count": len(bad_regions),
                            "bad_region_bytes": sum(region.length for region in bad_regions),
                        },
                    ),
                    self._actor(),
                )
            )
            return updated

    def _verify_and_publish(
        self,
        operation: ImagingOperation,
        source: ImagingSource,
        paths: OperationPaths,
        bad_regions: tuple[ImagingBadRegion, ...] = (),
        *,
        cancelled: Cancelled | None = None,
        phase: PhaseProgress | None = None,
    ) -> ImagingOperation:
        partial, image, manifest = paths.partial, paths.image, paths.manifest
        image_relpath = paths.image_relpath
        expected = operation.expected_bytes or 0
        acquisition_sha256 = operation.acquisition_sha256
        if acquisition_sha256 is None:
            raise ImagingAcquisitionError("The acquisition digest was not persisted before verification.")
        try:
            payload = self._checkpoint_payload(operation, paths, completed=True)
            identity = payload["partial_identity"]
            verified, pieces, _, count = self._publish_completed(
                partial, image, expected, acquisition_sha256, identity=identity, cancelled=cancelled, phase=phase
            )
            if not verified or count != expected:
                raise ImagingReadbackError("The published image did not match the acquisition stream.")
            image_stat = artifact_stat(image)
            finished_at = operation.updated_at
            if finished_at is None:
                raise ImagingDestinationError("Missing verification start time.")
            piecewise = ImagingPiecewise(chunk_size=PIECE_SIZE, count=len(pieces), hashes=pieces)
            evidence = evidence_class(source)
            manifest_model = ImagingManifest(
                operation_id=operation.id,
                case_id=operation.case_id,
                case_number=operation.case_number,
                source=source,
                expected_bytes=expected,
                copied_bytes=operation.copied_bytes or 0,
                acquisition_sha256=acquisition_sha256,
                readback_sha256=acquisition_sha256,
                image_relpath=image_relpath,
                piecewise=piecewise,
                bad_regions=bad_regions,
                created_at=operation.created_at,
                finished_at=finished_at,
                tool_version=str(payload["tool_version"]),
                evidence_class=evidence,
                blocker_mode=source.blocker_mode,
                limitations=tuple(payload["limitations"]),
            )
            data = canonical_json(manifest_model.model_dump(mode="json"))
            check_cancelled(cancelled)
            if phase:
                phase("committing", expected, expected)
            check_cancelled(cancelled)
            try:
                if manifest.exists():
                    artifact_stat(manifest)
                    if manifest.read_bytes() != data + b"\n":
                        raise ImagingManifestError("Existing manifest conflicts with the original acquisition.")
                else:
                    write_manifest(manifest, data + b"\n")
                manifest_stat = artifact_stat(manifest)
                if not unchanged(image, image_stat):
                    raise ImagingPublishError("The image changed before completion.")
                if partial.exists():
                    saved = artifact_stat(partial)
                    if [saved.st_dev, saved.st_ino] != identity:
                        raise ImagingPublishError("The partial changed before completion.")
            except ImagingDestinationExistsError:
                raise
            except (OSError, ImagingDestinationError) as exc:
                raise ImagingManifestError("The imaging manifest could not be finalized.") from exc
            verified_operation = self._mark_verified(
                operation,
                expected,
                acquisition_sha256,
                now_utc(),
                hashlib.sha256(data).hexdigest(),
                paths,
                image_stat,
                manifest_stat,
                bad_regions,
                evidence,
                self._summary(manifest_model),
                hashlib.sha256(data + b"\n").hexdigest(),
            )
            self._cleanup_verified(paths, identity, image_stat)
            return verified_operation
        except ImagingInterruptedError:
            raise
        except ImagingAcquisitionError as exc:
            self._fail_operation(operation, _failure_for(exc))
            raise
        except OSError as exc:
            self._fail_operation(operation, ImagingFailure.PUBLISH_FAILED)
            raise ImagingPublishError("The image could not be finalized safely.") from exc

    @staticmethod
    def _cleanup_verified(paths: OperationPaths, identity: list[int], image_stat: os.stat_result) -> None:
        partial, image, checkpoint = paths.partial, paths.image, paths.checkpoint
        try:
            if partial.exists():
                saved = artifact_stat(partial)
                if [saved.st_dev, saved.st_ino] != identity or not unchanged(image, image_stat):
                    raise ImagingPublishError("Cleanup ownership changed.")
                partial.unlink()
            publication_journal(image).unlink(missing_ok=True)
            discard_checkpoint(checkpoint)
            checkpoint.with_suffix(".regions").unlink(missing_ok=True)
            fsync_dir(image.parent)
        except (OSError, ImagingAcquisitionError):
            get_logger().warning("Verified image retained; checkpoint cleanup failed.")

    @staticmethod
    def _publish_completed(
        partial: Path,
        image: Path,
        expected: int,
        acquisition_sha256: str,
        *,
        identity: list[int] | None = None,
        cancelled: Cancelled | None = None,
        phase: PhaseProgress | None = None,
    ) -> tuple[bool, tuple[str, ...], str | None, int]:
        journal = publication_journal(image)
        check_cancelled(cancelled)
        if identity is None or len(identity) != 2:
            raise ImagingPublishError("An unowned image cannot be finalized.")
        if partial.exists():
            saved = artifact_stat(partial)
            if identity != [saved.st_dev, saved.st_ino] or saved.st_size != expected:
                raise ImagingPublishError("The partial image changed before publication.")
        if not image.exists():
            if not partial.exists() or journal.exists():
                raise ImagingPublishError("Publication ownership is incomplete; preserve the artifacts for review.")
            if phase:
                phase("publishing", 0, expected)
            publish_image(
                partial,
                image,
                cancelled=cancelled,
                progress=(lambda n, t: phase("publishing", n, t)) if phase else None,
            )
        current = artifact_stat(image)
        target = [current.st_dev, current.st_ino]
        if identity != target:
            ownership = read_checkpoint(journal)
            if (
                ownership is None
                or ownership.get("source") != identity
                or ownership.get("target") != target
                or ownership.get("expected_bytes") != expected
            ):
                raise ImagingPublishError(
                    "A previous publication left an unowned image; both copies were kept for review."
                )
        if phase:
            phase("verifying", 0, expected)
        result = verify_image_with_pieces(
            image,
            expected,
            acquisition_sha256,
            cancelled=cancelled,
            progress=(lambda n, t: phase("verifying", n, t)) if phase else None,
        )
        check_cancelled(cancelled)
        if not unchanged(image, current):
            raise ImagingPublishError("The final image changed during verification.")
        return result

    @staticmethod
    def _summary(manifest: ImagingManifest) -> dict[str, object]:
        summary = manifest.model_dump(mode="json", exclude={"piecewise", "bad_regions"})
        summary["piecewise"] = {
            "algorithm": manifest.piecewise.algorithm,
            "count": manifest.piecewise.count,
            "chunk_size": manifest.piecewise.chunk_size,
        }
        summary["bad_regions"] = [region.model_dump() for region in manifest.bad_regions[:8]]
        summary["bad_region_count"] = len(manifest.bad_regions)
        summary["bad_region_bytes"] = sum(region.length for region in manifest.bad_regions)
        return summary

    def _mark_verified(
        self,
        operation: ImagingOperation,
        readback_bytes: int,
        readback_sha256: str,
        finished_at: datetime,
        manifest_digest: str,
        paths: OperationPaths,
        image_stat: os.stat_result,
        manifest_stat: os.stat_result,
        regions: tuple[ImagingBadRegion, ...],
        evidence: str,
        summary: dict[str, object],
        file_digest: str,
    ) -> ImagingOperation:
        with self.transaction() as uow:
            require_mutator(uow.session, action="complete an imaging acquisition")
            if not unchanged(paths.image, image_stat) or not unchanged(paths.manifest, manifest_stat):
                raise ImagingPublishError("Artifacts changed before completion.")
            updated = SqlAlchemyImagingRepository(uow.session).mark_verified(
                operation.id, readback_bytes, readback_sha256, finished_at
            )
            if updated is None:
                raise NotFoundError(_IMAGING_OPERATION, str(operation.id))
            uow.before_commit(
                AuditService(self.session_manager).record_hook(
                    lambda: for_imaging_event(
                        AuditAction.IMAGING_COMPLETED,
                        operation.case_number,
                        operation.case_id,
                        operation.id,
                        {
                            "manifest_sha256": manifest_digest,
                            "manifest_file_sha256": file_digest,
                            "summary": summary,
                            "evidence_class": evidence,
                            "source_protection": operation.source_protection,
                            "non_evidentiary": evidence != "HARDWARE_WRITE_BLOCK",
                            "bad_region_bytes": sum(r.length for r in regions),
                            "bad_region_count": len(regions),
                            "expected_bytes": readback_bytes,
                            "copied_bytes": updated.copied_bytes,
                            "acquisition_sha256": readback_sha256,
                            "readback_sha256": readback_sha256,
                            "blocker_mode": operation.blocker_mode.value,
                            "image_relpath": updated.image_relpath,
                            "manifest_relpath": updated.manifest_relpath,
                            "source_kind": operation.source_kind.value if operation.source_kind else None,
                        },
                    ),
                    self._actor(),
                )
            )
            return updated

    def _fail_operation(
        self,
        operation: ImagingOperation,
        failure: ImagingFailure,
        *,
        target: ImagingState | None = None,
        checkpoint: Path | None = None,
    ) -> ImagingOperation | None:
        with self.transaction() as uow:
            require_mutator(uow.session, action="record an imaging failure")
            imaging = SqlAlchemyImagingRepository(uow.session)
            current = imaging.get(operation.id)
            if current is None:
                raise NotFoundError(_IMAGING_OPERATION, str(operation.id))
            if current.state in INACTIVE_STATES:
                return current
            chosen = target or (
                ImagingState.QUARANTINED if current.state is ImagingState.VERIFYING else ImagingState.FAILED
            )
            durable = read_checkpoint(checkpoint) if checkpoint is not None else None
            saved = durable.get("offset") if durable and durable.get("operation_id") == str(operation.id) else None
            updated = imaging.mark_failure(operation.id, chosen, failure, now_utc(), copied_bytes=saved)
            if updated is None:
                raise NotFoundError(_IMAGING_OPERATION, str(operation.id))
            action = (
                AuditAction.IMAGING_QUARANTINED if chosen is ImagingState.QUARANTINED else AuditAction.IMAGING_FAILED
            )
            uow.before_commit(
                AuditService(self.session_manager).record_hook(
                    lambda: for_imaging_event(
                        action,
                        operation.case_number,
                        operation.case_id,
                        operation.id,
                        {
                            "failure_category": failure.value,
                            "state": chosen.value,
                            "copied_bytes": updated.copied_bytes,
                        },
                    ),
                    self._actor(),
                )
            )
            return updated

    @staticmethod
    def _guard_destination(partial: Path, source: ImagingSource) -> None:
        if source.kind is not ImagingSourceKind.FILE:
            return
        try:
            source_stat = os.stat(source.node)
            partial_stat = os.stat(partial)
        except OSError as exc:
            raise ImagingDestinationError(
                "The destination could not be compared with the source; imaging is refused."
            ) from exc
        if (source_stat.st_dev, source_stat.st_ino) == (partial_stat.st_dev, partial_stat.st_ino):
            raise ImagingDestinationError("The destination is the source; imaging into the source is refused.")

    @staticmethod
    def _close_writer(writer: BinaryIO | None) -> None:
        if writer is None:
            return
        try:
            writer.close()
        except OSError:
            get_logger().warning("Destination cleanup failed. Only the last durable checkpoint is usable.")


_FAILURE_BY_EXCEPTION: tuple[tuple[type[BaseException] | tuple[type[BaseException], ...], ImagingFailure], ...] = (
    (ImagingInterruptedError, ImagingFailure.INTERRUPTED),
    (ImagingSourceUnavailableError, ImagingFailure.SOURCE_UNAVAILABLE),
    (ImagingSourceChangedError, ImagingFailure.SOURCE_CHANGED),
    ((ImagingSourceReadError, EOFError, BlockingIOError), ImagingFailure.SOURCE_READ_FAILED),
    (ImagingDestinationExistsError, ImagingFailure.DESTINATION_EXISTS),
    (ImagingManifestError, ImagingFailure.MANIFEST_FAILED),
    (ImagingReadbackFailedError, ImagingFailure.READBACK_FAILED),
    (ImagingDestinationError, ImagingFailure.DESTINATION_WRITE_FAILED),
    (ImagingReadbackError, ImagingFailure.READBACK_MISMATCH),
    (ImagingPublishError, ImagingFailure.PUBLISH_FAILED),
    (OSError, ImagingFailure.DESTINATION_WRITE_FAILED),
)


def _failure_for(exc: Exception) -> ImagingFailure:
    for kinds, failure in _FAILURE_BY_EXCEPTION:
        if isinstance(exc, kinds):
            return failure
    return ImagingFailure.INTERNAL_ERROR
