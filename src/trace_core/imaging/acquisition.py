import hashlib
import os
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO, Protocol
from uuid import UUID

from trace_core.audit.builder import for_imaging_event
from trace_core.audit.domain import AuditAction
from trace_core.audit.service import AuditService
from trace_core.cases.repository import SqlAlchemyCaseRepository
from trace_core.cases.service import CaseNotFoundError, InvalidCaseStateError, as_invalid_state
from trace_core.core.canonical import canonical_json
from trace_core.core.clock import now_utc
from trace_core.core.errors import AuthorizationError, NotFoundError
from trace_core.core.fs import ensure_dir
from trace_core.core.operators import require_mutator
from trace_core.core.service import BaseService
from trace_core.core.settings import settings
from trace_core.devices.domain import DeviceInfo, DeviceInspection, WpVerdict
from trace_core.devices.service import DeviceService
from trace_core.devices.synthetic import synthetic_serial
from trace_core.imaging.destination import (
    discard_checkpoint,
    open_partial,
    publish_image,
    read_checkpoint,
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
    ImagingOperation,
    ImagingPiecewise,
    ImagingPublishError,
    ImagingReadbackError,
    ImagingSource,
    ImagingSourceChangedError,
    ImagingSourceKind,
    ImagingSourceReadError,
    ImagingSourceUnavailableError,
    ImagingState,
    ImagingTransitionError,
    require_eligible_case,
)
from trace_core.imaging.paths import (
    _IMAGING_OPERATION,
    OperationPaths,
    bad_regions_from_payload,
    check_existing_manifest,
    evidence_class,
    limitations,
    start_details,
)
from trace_core.imaging.repository import SqlAlchemyImagingRepository
from trace_core.imaging.software_block import preflight_software_write_block
from trace_core.imaging.source import SourceReader, open_source
from trace_core.imaging.stream import (
    CHUNK_SIZE,
    PIECE_SIZE,
    Cancelled,
    HashLike,
    Progress,
    ProgressWithDigest,
    copy_raw_with_regions,
    hash_stream,
)

_CHECKPOINT_BYTES = 64 * 1024 * 1024
_PARTIAL_MISMATCH = "The partial image does not match the resume checkpoint."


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
    ) -> ImagingOperation:
        verifying, bad_regions = self._acquire_bytes(
            operation, source, source_stat, paths, offset, progress=progress, cancelled=cancelled
        )
        return self._verify_and_publish(verifying, source, paths, bad_regions)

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
    ) -> None:
        if device.requires_real_hardware_opt_in and not allow_real_hardware:
            raise AuthorizationError(f"{source_node} is real hardware; pass --physical to proceed")
        if allow_software_write_block and not allow_real_hardware:
            raise AuthorizationError("Software write blocking applies only to physical acquisitions; pass --physical")
        if attest_hardware_write_block and not allow_real_hardware:
            raise AuthorizationError("Hardware write blocking applies only to physical acquisitions; pass --physical")
        if allow_software_write_block and attest_hardware_write_block:
            raise AuthorizationError("Select either software or hardware write blocking, not both")
        if no_write_blocker and (allow_software_write_block or attest_hardware_write_block):
            raise AuthorizationError("Select one write-blocker mode, not both")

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
    ) -> tuple[ImagingSource, os.stat_result | None]:
        devices = device_service.list_devices()
        device = self._resolve_source_device(devices, source_node)
        self._require_write_block_opt_ins(
            device,
            source_node,
            allow_real_hardware,
            allow_software_write_block,
            attest_hardware_write_block,
            no_write_blocker,
        )
        inspection = device_service.inspect_device(device.node, allow_real_hardware=allow_real_hardware)
        gate = device_service.check_device(device.node, inspection=inspection, allow_real_hardware=allow_real_hardware)
        if gate.verdict is not WpVerdict.READ_ONLY:
            raise ImagingSourceUnavailableError("The source did not pass the read-only gate.")
        software_write_block = preflight_software_write_block(device.node) if allow_software_write_block else None
        if device.size_bytes is None:
            raise ImagingSourceUnavailableError("The source does not report a byte size.")
        self._require_resume_identity(operation, inspection, device)
        kind = ImagingSourceKind(device.kind.value)
        source_stat: os.stat_result | None = None
        if kind is ImagingSourceKind.FILE:
            source_stat = self._fixture_source_stat(device)
        source = ImagingSource(
            node=device.node,
            kind=kind,
            serial=inspection.fingerprint.serial.value,
            model=inspection.fingerprint.model,
            size_bytes=device.size_bytes,
            protection=gate.verdict.value,
            adapter=gate.evidence.adapter_version,
            synthetic=gate.evidence.platform == "fake",
            inspected_at=inspection.inspected_at,
            software_write_block=software_write_block,
            hardware_write_block=attest_hardware_write_block,
            blocker_mode=BlockerMode.HARDWARE if attest_hardware_write_block else BlockerMode.NONE,
        )
        return source, source_stat

    @staticmethod
    def _require_resume_identity(
        operation: ImagingOperation | None, inspection: DeviceInspection, device: DeviceInfo
    ) -> None:
        if operation is None:
            return
        if inspection.fingerprint.serial.value != operation.source_serial:
            raise ImagingSourceChangedError("The resumed source is not the device that was originally selected.")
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

    def _checkpoint_payload(self, operation: ImagingOperation, paths: OperationPaths) -> dict[str, object]:
        payload = read_checkpoint(paths.checkpoint)
        if payload is None or not paths.case_dir.is_dir() or not paths.partial.is_file():
            raise ImagingDestinationError("No usable resume checkpoint exists for this operation.")
        if payload.get("source_serial") != operation.source_serial:
            raise ImagingSourceChangedError("The resume checkpoint belongs to a different source.")
        if payload.get("expected_bytes") != operation.expected_bytes:
            raise ImagingSourceChangedError("The resume checkpoint belongs to a different image size.")
        expected = operation.expected_bytes
        if expected is None:
            raise ImagingDestinationError("The operation has no expected byte count.")
        offset = payload.get("offset")
        if not isinstance(offset, int) or offset < 0 or offset > expected:
            raise ImagingDestinationError("The resume checkpoint has an invalid offset.")
        if paths.partial.stat().st_size != offset:
            raise ImagingDestinationError(_PARTIAL_MISMATCH)
        return payload

    def _acquiring_state(
        self, operation: ImagingOperation, paths: OperationPaths
    ) -> tuple[int, str, tuple[ImagingBadRegion, ...]]:
        payload = self._checkpoint_payload(operation, paths)
        offset = payload.get("offset")
        digest = payload.get("digest")
        if not isinstance(offset, int) or not isinstance(digest, str) or len(digest) != SHA256_HEX_LENGTH:
            raise ImagingDestinationError("The checkpoint has no completed-copy digest.")
        if self._partial_digest(paths.partial) != digest:
            raise ImagingDestinationError(_PARTIAL_MISMATCH)
        return offset, digest, bad_regions_from_payload(payload)

    def _resume_claim(
        self, operation: ImagingOperation, source: ImagingSource, started_at: datetime
    ) -> ImagingOperation:
        with self.transaction() as uow:
            require_mutator(uow.session, action="resume an imaging acquisition")
            cases = SqlAlchemyCaseRepository(uow.session)
            case = cases.lock_for_imaging(operation.case_id)
            if case is None:
                raise CaseNotFoundError(operation.case_number)
            try:
                require_eligible_case(case.status, case.is_deleted)
            except ImagingTransitionError as exc:
                raise as_invalid_state(exc) from exc
            imaging = SqlAlchemyImagingRepository(uow.session)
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

    @staticmethod
    def _prepare_writer(case_dir: Path, partial: Path, offset: int, initial_digest: str, hasher: HashLike) -> BinaryIO:
        if offset == 0:
            try:
                case_dir.mkdir(exist_ok=False, mode=0o700)
            except FileExistsError as exc:
                raise ImagingDestinationExistsError("The imaging operation directory already exists.") from exc
            except OSError as exc:
                raise ImagingDestinationError("The imaging operation directory could not be created.") from exc
            return open_partial(partial)
        if not case_dir.is_dir() or not partial.is_file():
            raise ImagingDestinationError("The partial image disappeared before resume.")
        remaining = offset
        with partial.open("rb") as handle:
            while remaining > 0:
                chunk = handle.read(min(CHUNK_SIZE, remaining))
                if not chunk:
                    raise ImagingDestinationError(_PARTIAL_MISMATCH)
                hasher.update(chunk)
                remaining -= len(chunk)
        if hasher.hexdigest() != initial_digest:
            raise ImagingDestinationError(_PARTIAL_MISMATCH)
        return open_partial(partial, resume=True)

    @staticmethod
    def _check_synthetic_source(
        source: ImagingSource, stream_digest: str, new_regions: tuple[ImagingBadRegion, ...], offset: int
    ) -> None:
        if source.synthetic and not new_regions and source.serial != synthetic_serial(stream_digest) and offset == 0:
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
    ) -> tuple[ImagingOperation, tuple[ImagingBadRegion, ...]]:
        case_dir, partial, checkpoint = paths.case_dir, paths.partial, paths.checkpoint
        writer: BinaryIO | None = None
        reader = open_source(source, source_stat)
        prior_regions = bad_regions_from_payload(read_checkpoint(checkpoint) or {}) if offset else ()
        live_regions = list(prior_regions)
        initial_digest = self._acquiring_state(operation, paths)[1] if offset else ""
        resume_progress, resume_cancelled = self._checkpoint_callbacks(
            operation, source, checkpoint, offset, progress, cancelled, live_regions, initial_digest
        )

        hasher = hashlib.sha256()
        try:
            ensure_dir(case_dir.parent)
            writer = self._prepare_writer(case_dir, partial, offset, initial_digest, hasher)
            reader.open(offset)
            self._guard_destination(partial, source)
            copied, stream_digest, new_regions = copy_raw_with_regions(
                reader,
                writer,
                operation.expected_bytes or 0,
                offset=offset,
                progress_with_digest=resume_progress,
                digest=hasher,
                cancelled=resume_cancelled,
                on_bad_region=live_regions.append,
            )
            writer.flush()
            os.fsync(writer.fileno())
            writer.close()
            writer = None
            reader.verify_unchanged()
            reader.close()
            self._check_synthetic_source(source, stream_digest, new_regions, offset)
            digest = stream_digest
            bad_regions = tuple(live_regions)
            write_checkpoint(
                checkpoint,
                self._checkpoint_data(operation, source, copied + offset, digest, bad_regions),
            )
        except ImagingInterruptedError:
            self._close_writer(writer)
            self._close_reader(reader)
            self._fail_operation(operation, ImagingFailure.INTERRUPTED, target=ImagingState.INTERRUPTED)
            raise
        except Exception as exc:
            self._close_writer(writer)
            self._close_reader(reader)
            self._fail_operation(operation, _failure_for(exc))
            raise
        verifying = self._mark_verifying(operation, copied + offset, digest, bad_regions)
        return verifying, bad_regions

    @staticmethod
    def _checkpoint_data(
        operation: ImagingOperation,
        source: ImagingSource,
        offset: int,
        digest: str,
        bad_regions: tuple[ImagingBadRegion, ...] | list[ImagingBadRegion],
    ) -> dict[str, object]:
        return {
            "offset": offset,
            "expected_bytes": operation.expected_bytes or 0,
            "source_serial": source.serial,
            "source_node": source.node,
            "evidence_class": evidence_class(source),
            "blocker_mode": source.blocker_mode.value,
            "digest": digest,
            "bad_regions": [region.model_dump() for region in bad_regions],
            "tool_version": settings.version,
        }

    @staticmethod
    def _checkpoint_callbacks(
        operation: ImagingOperation,
        source: ImagingSource,
        checkpoint: Path,
        offset: int,
        progress: Progress | None,
        cancelled: Cancelled | None,
        bad_regions: list[ImagingBadRegion] | None = None,
        digest: str = "",
    ) -> tuple[ProgressWithDigest, Cancelled]:
        position = offset
        digest_value = digest
        regions = bad_regions if bad_regions is not None else []

        def _write_checkpoint() -> None:
            if not digest_value:
                return
            write_checkpoint(
                checkpoint,
                AcquisitionWorkflow._checkpoint_data(operation, source, position, digest_value, regions),
            )

        def _progress(done: int, total: int, running_digest: str) -> None:
            nonlocal position, digest_value
            position = done
            digest_value = running_digest
            if done - offset >= _CHECKPOINT_BYTES and done % _CHECKPOINT_BYTES == 0:
                _write_checkpoint()
            if progress is not None:
                progress(done, total)

        def _cancelled() -> bool:
            if cancelled is not None and cancelled():
                _write_checkpoint()
                return True
            return False

        return _progress, _cancelled

    @staticmethod
    def _close_reader(reader: SourceReader) -> None:
        try:
            reader.close()
        except ImagingSourceReadError:
            pass

    @staticmethod
    def _partial_digest(partial: Path) -> str:
        with partial.open("rb") as handle:
            return hash_stream(handle)

    def _mark_verifying(
        self,
        operation: ImagingOperation,
        copied: int,
        acquisition_sha256: str,
        bad_regions: tuple[ImagingBadRegion, ...] = (),
    ) -> ImagingOperation:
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
    ) -> ImagingOperation:
        partial, checkpoint, image, manifest = paths.partial, paths.checkpoint, paths.image, paths.manifest
        image_relpath = paths.image_relpath
        expected = operation.expected_bytes or 0
        acquisition_sha256 = operation.acquisition_sha256
        if acquisition_sha256 is None:
            raise ImagingAcquisitionError("The acquisition digest was not persisted before verification.")
        try:
            if partial.exists():
                publish_image(partial, image)
            elif not image.exists():
                raise ImagingDestinationError("Neither the partial nor the final image exists.")
            verified, pieces = verify_image_with_pieces(image, expected, acquisition_sha256)
            if not verified:
                raise ImagingReadbackError("The published image did not match the acquisition stream.")
            finished_at = now_utc()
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
                tool_version=settings.version,
                evidence_class=evidence,
                blocker_mode=source.blocker_mode,
                limitations=limitations(source),
            )
            if manifest.exists():
                check_existing_manifest(manifest, expected, acquisition_sha256, pieces)
            else:
                write_manifest(manifest, canonical_json(manifest_model.model_dump(mode="json")) + b"\n")
            verified_operation = self._mark_verified(operation, expected, acquisition_sha256, finished_at)
            discard_checkpoint(checkpoint)
            return verified_operation
        except ImagingAcquisitionError as exc:
            self._fail_operation(operation, _failure_for(exc))
            raise
        except OSError as exc:
            self._fail_operation(operation, ImagingFailure.PUBLISH_FAILED)
            raise ImagingPublishError("The image could not be finalized safely.") from exc

    def _mark_verified(
        self, operation: ImagingOperation, readback_bytes: int, readback_sha256: str, finished_at: datetime
    ) -> ImagingOperation:
        with self.transaction() as uow:
            require_mutator(uow.session, action="complete an imaging acquisition")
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
        self, operation: ImagingOperation, failure: ImagingFailure, *, target: ImagingState | None = None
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
            updated = imaging.mark_failure(operation.id, chosen, failure, now_utc())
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
                            "copied_bytes": current.copied_bytes,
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
            writer.flush()
            os.fsync(writer.fileno())
        except OSError:
            pass
        try:
            writer.close()
        except OSError:
            pass


_FAILURE_BY_EXCEPTION: tuple[tuple[type[BaseException] | tuple[type[BaseException], ...], ImagingFailure], ...] = (
    (ImagingInterruptedError, ImagingFailure.INTERRUPTED),
    (ImagingSourceUnavailableError, ImagingFailure.SOURCE_UNAVAILABLE),
    (ImagingSourceChangedError, ImagingFailure.SOURCE_CHANGED),
    ((ImagingSourceReadError, EOFError, BlockingIOError), ImagingFailure.SOURCE_READ_FAILED),
    (ImagingDestinationExistsError, ImagingFailure.DESTINATION_EXISTS),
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
