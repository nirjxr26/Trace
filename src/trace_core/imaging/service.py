import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from sqlalchemy.orm import Session

from trace_core.audit.builder import for_imaging_event, for_imaging_reservation
from trace_core.audit.domain import AuditAction
from trace_core.audit.service import AuditService
from trace_core.cases.domain import normalize_number, require_no_active_imaging
from trace_core.cases.repository import SqlAlchemyCaseRepository
from trace_core.cases.service import CaseNotFoundError, InvalidCaseStateError, as_invalid_state
from trace_core.core.canonical import canonical_json
from trace_core.core.clock import now_utc
from trace_core.core.database.session import DatabaseSessionManager
from trace_core.core.domain import InvariantViolationError, bound_actor
from trace_core.core.errors import NotFoundError
from trace_core.core.fs import check_contained
from trace_core.core.operators import (
    ROLE_ADMIN,
    ROLE_AUDITOR,
    ROLE_INVESTIGATOR,
    current_identity,
    require_mutator,
    require_role,
)
from trace_core.core.settings import settings
from trace_core.devices.service import DeviceService
from trace_core.imaging.acquisition import AcquisitionWorkflow
from trace_core.imaging.destination import (
    artifact_stat,
    read_checkpoint,
    require_space,
    unchanged,
    verify_image_with_pieces,
)
from trace_core.imaging.domain import (
    BlockerMode,
    ImagingAcquisitionError,
    ImagingDestinationError,
    ImagingFailure,
    ImagingOperation,
    ImagingReadbackFailedError,
    ImagingSource,
    ImagingSourceUnavailableError,
    ImagingState,
    ImagingTransitionError,
    require_eligible_case,
)
from trace_core.imaging.paths import (
    _IMAGING_OPERATION,
    OperationPaths,
    bad_regions_from_payload,
    evidence_class,
    manifest_matches,
    operation_paths,
    read_manifest_payload,
)
from trace_core.imaging.repository import SqlAlchemyImagingRepository
from trace_core.imaging.sealing import SealingWorkflow
from trace_core.imaging.stream import Cancelled, PhaseProgress, Progress
from trace_core.updates.lock import try_update_lock, update_lock


@dataclass(frozen=True)
class ImagingInspection:
    manifest: dict[str, object]
    manifest_error: str | None
    seal: dict[str, object] | None
    latest: dict[str, object] | None


_VIEW_IMAGING = "view imaging operations"


def _require_viewer(session: Session, action: str = _VIEW_IMAGING) -> None:
    require_role(session, ROLE_ADMIN, ROLE_AUDITOR, ROLE_INVESTIGATOR, action=action)


def _report(stage: str, listener: Progress | None, phase: PhaseProgress | None) -> Progress:
    def report(done: int, total: int) -> None:
        if listener:
            listener(done, total)
        if phase:
            phase(stage, done, total)

    return report


class ImagingService(AcquisitionWorkflow, SealingWorkflow):
    def __init__(
        self,
        session_manager: DatabaseSessionManager | None = None,
        device_service: DeviceService | None = None,
    ) -> None:
        super().__init__(session_manager)
        self._device_service = device_service

    @staticmethod
    def _resolved_number(session: Session, case_identifier: str) -> str:
        cases = SqlAlchemyCaseRepository(session)
        case = cases.resolve(case_identifier)
        if case is not None:
            return case.number
        number = normalize_number(case_identifier)
        if not cases.is_purged(number):
            raise CaseNotFoundError(case_identifier)
        return number

    def list_for_case(self, case_identifier: str, search: str | None = None) -> list[ImagingOperation]:
        with self.transaction() as uow:
            _require_viewer(uow.session)
            return SqlAlchemyImagingRepository(uow.session).list_for_case(
                self._resolved_number(uow.session, case_identifier), search
            )

    def resumable_for_case(self, case_identifier: str) -> list[ImagingOperation]:
        with self.transaction() as uow:
            _require_viewer(uow.session)
            return SqlAlchemyImagingRepository(uow.session).resumable_for_case(
                self._resolved_number(uow.session, case_identifier)
            )

    def count_for_case(self, case_identifier: str, search: str | None = None) -> int:
        with self.transaction() as uow:
            _require_viewer(uow.session)
            return SqlAlchemyImagingRepository(uow.session).count(
                case_number=self._resolved_number(uow.session, case_identifier), search=search
            )

    def list_recent(self, limit: int = 100, search: str | None = None) -> list[ImagingOperation]:
        with self.transaction() as uow:
            _require_viewer(uow.session)
            return SqlAlchemyImagingRepository(uow.session).list_recent(limit, search)

    def count_recent(self, search: str | None = None) -> int:
        with self.transaction() as uow:
            _require_viewer(uow.session)
            return SqlAlchemyImagingRepository(uow.session).count(search=search)

    def latest_verifications(self, operations: Sequence[ImagingOperation]) -> dict[UUID, dict[str, object]]:
        with self.transaction() as uow:
            _require_viewer(uow.session)
            return SqlAlchemyImagingRepository(uow.session).latest_verifications(operations)

    def list_recent_for_node(self, node: str, limit: int = 2, *, serial: str | None = None) -> list[ImagingOperation]:
        with self.transaction() as uow:
            _require_viewer(uow.session)
            return SqlAlchemyImagingRepository(uow.session).list_recent_for_node(node, limit, serial=serial)

    def latest_verification(self, operation_id: UUID) -> dict[str, object] | None:
        with self.transaction() as uow:
            _require_viewer(uow.session)
            repository = SqlAlchemyImagingRepository(uow.session)
            operation = repository.get(operation_id)
            if operation is None:
                raise NotFoundError(_IMAGING_OPERATION, str(operation_id))
            return repository.latest_verification(operation)

    def seal_metadata(self, operation_id: UUID) -> dict[str, object] | None:
        from pydantic import ValidationError

        from trace_core.imaging.domain import ImagingEncryption

        with self.transaction() as uow:
            _require_viewer(uow.session)
            operation = SqlAlchemyImagingRepository(uow.session).get(operation_id)
            if operation is None:
                raise NotFoundError(_IMAGING_OPERATION, str(operation_id))
            seal_meta = operation_paths(operation.case_number, operation.id).case_dir / "seal.json"
            if not seal_meta.is_file():
                return None
            payload = read_manifest_payload(seal_meta)
            encryption = payload.get("encryption")
            try:
                return ImagingEncryption.model_validate(encryption).model_dump(mode="json")
            except ValidationError:
                return None

    def manifest_for(self, operation_id: UUID) -> dict[str, object]:
        root = Path(settings.storage_root)
        with self.transaction() as uow:
            _require_viewer(uow.session)
            operation = SqlAlchemyImagingRepository(uow.session).get(operation_id)
            if operation is None:
                raise NotFoundError(_IMAGING_OPERATION, str(operation_id))
            if operation.manifest_relpath is None:
                raise ImagingDestinationError("The operation has no recorded manifest.")
            manifest = check_contained(root / operation.manifest_relpath, root, what="imaging manifest")
        return read_manifest_payload(manifest)

    @staticmethod
    def artifact_status(relpath: str) -> str:
        if not relpath:
            return "Not recorded"
        root = Path(settings.storage_root)
        try:
            path = root / relpath
            check_contained(path, root, what="imaging artifact")
            artifact_stat(path)
        except FileNotFoundError:
            return "Missing"
        except (OSError, ValueError, ImagingDestinationError):
            return "Unavailable"
        return "Available"

    @staticmethod
    def _inspect_manifest(path: Path, completion: dict[str, object], include_hashes: bool) -> dict[str, object]:
        initial = artifact_stat(path)
        summary = completion.get("summary")
        if not include_hashes and isinstance(summary, dict):
            with path.open("rb") as reader:
                observed = hashlib.file_digest(reader, "sha256").hexdigest()
            if observed != completion.get("manifest_file_sha256") or not unchanged(path, initial):
                raise ImagingDestinationError("The manifest changed.")
            manifest = dict(summary)
        else:
            manifest = read_manifest_payload(path)
            bad_regions_from_payload(manifest)
            recorded = completion.get("manifest_sha256")
            if recorded and hashlib.sha256(canonical_json(manifest)).hexdigest() != recorded:
                raise ImagingDestinationError("The manifest changed.")
        piece = manifest.get("piecewise")
        if isinstance(piece, dict) and not include_hashes:
            manifest["piecewise"] = {**piece, "hashes": (), "hash_count": piece.get("count")}
        return manifest

    def inspect(
        self, operation_id: UUID, *, include_hashes: bool = False, include_latest: bool = True
    ) -> ImagingInspection:
        root = Path(settings.storage_root)
        with self.transaction() as uow:
            _require_viewer(uow.session)
            repository = SqlAlchemyImagingRepository(uow.session)
            operation = repository.get(operation_id)
            if operation is None:
                raise NotFoundError(_IMAGING_OPERATION, str(operation_id))
            latest = repository.latest_verification(operation) if include_latest else None
            completion = repository.completion_details(operation)
            manifest_relpath = operation.manifest_relpath
            case_dir = operation_paths(operation.case_number, operation.id).case_dir
        manifest: dict[str, object] = {}
        manifest_error: str | None = None
        if manifest_relpath is None:
            manifest_error = "The operation has no recorded manifest."
        else:
            try:
                path = check_contained(root / manifest_relpath, root, what="imaging manifest")
                manifest = self._inspect_manifest(path, completion, include_hashes)
            except (ImagingDestinationError, ValueError, OSError, RecursionError):
                manifest_error = "Manifest missing, changed or unreadable."
        seal: dict[str, object] | None = None
        seal_meta = case_dir / "seal.json"
        if seal_meta.is_file():
            from pydantic import ValidationError

            from trace_core.imaging.domain import ImagingEncryption

            try:
                payload = read_manifest_payload(seal_meta)
                seal = ImagingEncryption.model_validate(payload.get("encryption")).model_dump(mode="json")
            except (ValidationError, ImagingDestinationError):
                seal = None
        return ImagingInspection(manifest, manifest_error, seal, latest)

    def reserve(self, case_identifier: str) -> ImagingOperation:
        with update_lock(), self.transaction() as uow:
            require_mutator(uow.session, action="reserve imaging")
            cases = SqlAlchemyCaseRepository(uow.session)
            candidate = cases.resolve(case_identifier)
            if candidate is None:
                raise CaseNotFoundError(case_identifier)
            case = cases.lock_for_imaging(candidate.id)
            if case is None:
                raise CaseNotFoundError(case_identifier)
            imaging = SqlAlchemyImagingRepository(uow.session)
            try:
                require_eligible_case(case.status, case.is_deleted)
                require_no_active_imaging(imaging.has_blocking_operation(case.id))
            except (ImagingTransitionError, InvariantViolationError) as exc:
                raise as_invalid_state(exc) from exc
            actor = self._actor()
            operation = imaging.create(case.id, case.number, actor)
            uow.before_commit(
                AuditService(self.session_manager).record_hook(
                    lambda: for_imaging_reservation(AuditAction.IMAGING_RESERVED, case.number, case.id, operation.id),
                    actor,
                )
            )
            return operation

    def verify_image(self, operation_id: UUID) -> bool:
        with self.transaction() as uow:
            _require_viewer(uow.session, "verify an image")
            repository = SqlAlchemyImagingRepository(uow.session)
            operation = repository.get(operation_id)
            if operation is None:
                raise NotFoundError(_IMAGING_OPERATION, str(operation_id))
            if operation.state is not ImagingState.BYTE_VERIFIED:
                raise InvalidCaseStateError("Only a byte-verified image can be re-verified.")
            details = repository.verification_details(operation)
            completion = repository.completion_details(operation)
        result: dict[str, object] = {
            "verified": False,
            "outcome": "unreadable",
            "expected_sha256": operation.acquisition_sha256,
            "readback_sha256": None,
            "readback_bytes": None,
            "complete": False,
            "bytes_verified": None,
            "manifest_verified": None,
            "piecewise_verified": None,
        }
        error: ImagingAcquisitionError | None = None
        try:
            paths = operation_paths(operation.case_number, operation.id)
            if (operation.manifest_relpath, operation.image_relpath) != (paths.manifest_relpath, paths.image_relpath):
                raise ImagingDestinationError("The operation's artifact locations are inconsistent.")
            manifest_stat = artifact_stat(paths.manifest)
            image_stat = artifact_stat(paths.image)
            self._recheck(operation, paths, details, completion, result)
        except ImagingAcquisitionError as exc:
            error = exc
        except (OSError, ValueError, RecursionError):
            error = ImagingReadbackFailedError("The image or its manifest could not be read safely.")
        with self.transaction() as uow:
            _require_viewer(uow.session, "verify an image")
            current = SqlAlchemyImagingRepository(uow.session).get(operation_id)
            if current != operation:
                error = ImagingDestinationError("The imaging operation changed during verification.")
                result.update(verified=False, outcome="changed")
            if error is None:
                try:
                    stable = unchanged(paths.image, image_stat) and unchanged(paths.manifest, manifest_stat)
                except (OSError, ImagingDestinationError):
                    stable = False
                if not stable:
                    result.update(verified=False, outcome="changed")
                    error = ImagingReadbackFailedError("The artifacts changed during verification.")
            uow.before_commit(
                AuditService(self.session_manager).record_hook(
                    lambda: for_imaging_event(
                        AuditAction.IMAGING_VERIFYING, operation.case_number, operation.case_id, operation.id, result
                    ),
                    self._actor(),
                )
            )
        if error is not None:
            raise error
        return result["verified"] is True

    def _recheck(
        self,
        operation: ImagingOperation,
        paths: OperationPaths,
        details: dict[str, object],
        completion: dict[str, object],
        result: dict[str, object],
    ) -> None:
        expected = operation.expected_bytes
        digest = operation.acquisition_sha256
        if expected is None or digest is None:
            raise ImagingDestinationError("The operation has no recorded image digest.")
        payload = read_manifest_payload(paths.manifest)
        matched, pieces, observed, count = verify_image_with_pieces(paths.image, expected, digest)
        piece = payload.get("piecewise")
        result.update(
            readback_sha256=observed,
            readback_bytes=count,
            complete=count == expected,
            bytes_verified=matched,
            piecewise_verified=isinstance(piece, dict) and piece.get("hashes") == list(pieces) and count == expected,
        )
        recorded = completion.get("manifest_sha256")
        metadata_ok = (
            (recorded is None or recorded == hashlib.sha256(canonical_json(payload)).hexdigest())
            and manifest_matches(payload, operation, pieces)
            and self._damage_matches(details, bad_regions_from_payload(payload), str(payload.get("evidence_class")))
        )
        result.update(
            verified=matched and metadata_ok,
            manifest_verified=metadata_ok,
            outcome="matched" if matched and metadata_ok else "mismatched",
        )

    def abandon(self, operation_id: UUID) -> ImagingOperation:
        with try_update_lock() as held:
            if not held:
                raise InvalidCaseStateError("An acquisition or update is active. Cannot abandon until it finishes.")
            return self._abandon(operation_id)

    def _abandon(self, operation_id: UUID) -> ImagingOperation:
        with self.transaction() as uow:
            require_mutator(uow.session, action="abandon an imaging operation")
            imaging = SqlAlchemyImagingRepository(uow.session)
            candidate = imaging.get(operation_id)
            if candidate is None:
                raise NotFoundError(_IMAGING_OPERATION, str(operation_id))
            case = SqlAlchemyCaseRepository(uow.session).lock_for_imaging(candidate.case_id)
            if case is None:
                raise CaseNotFoundError(candidate.case_number)
            try:
                operation = imaging.abandon(operation_id)
            except ValueError as exc:
                raise as_invalid_state(exc) from exc
            if operation is None:
                raise NotFoundError(_IMAGING_OPERATION, str(operation_id))
            actor = self._actor()
            if candidate.state is ImagingState.PREPARING:
                hook = for_imaging_reservation(AuditAction.IMAGING_ABANDONED, case.number, case.id, operation.id)
            else:
                hook = for_imaging_event(
                    AuditAction.IMAGING_FAILED,
                    case.number,
                    case.id,
                    operation.id,
                    {
                        "failure_category": ImagingFailure.INTERRUPTED.value,
                        "state": operation.state.value,
                        "copied_bytes": operation.copied_bytes,
                    },
                )
            uow.before_commit(AuditService(self.session_manager).record_hook(lambda: hook, actor))
            return operation

    def acquire(
        self,
        operation_id: UUID,
        source_node: str,
        *,
        fixture_root: str | Path | None = None,
        allow_real_hardware: bool = False,
        allow_software_write_block: bool = False,
        attest_hardware_write_block: bool = False,
        no_write_blocker: bool = False,
        progress: Progress | None = None,
        cancelled: Cancelled | None = None,
        validating: Progress | None = None,
        phase: PhaseProgress | None = None,
    ) -> ImagingOperation:
        if phase:
            phase("preflight", 0, 0)
        with try_update_lock() as held:
            if not held:
                raise InvalidCaseStateError(
                    "Another acquisition or update owns the workspace. Try again after it finishes."
                )
            operation = self._load_acquirable(operation_id)
            paths = operation_paths(operation.case_number, operation.id)
            if operation.state is ImagingState.VERIFYING:
                return self._recover_verification(operation, paths, cancelled=cancelled, phase=phase)
            device_service = self._device_service_for(fixture_root, source_node, allow_real_hardware)
            source, source_stat = self._preflight(
                device_service,
                source_node,
                allow_real_hardware,
                None if operation.state is ImagingState.PREPARING else operation,
                allow_software_write_block,
                attest_hardware_write_block,
                no_write_blocker,
                destination=paths.case_dir,
            )
            copied = _report("acquiring", progress, phase)
            validated = _report("validating", validating, phase)

            if operation.state is ImagingState.PREPARING:
                require_space(Path(settings.storage_root), source.size_bytes)
                claimed = self._claim(operation, source, paths)
                if phase:
                    phase("acquiring", 0, source.size_bytes)
                return self._finish_copy(claimed, source, source_stat, paths, 0, copied, cancelled, phase=phase)
            checkpoint_payload = read_checkpoint(paths.checkpoint)
            if checkpoint_payload is None:
                raise ImagingDestinationError(
                    "No trusted checkpoint exists. Abandon this operation and start a new capture."
                )
            self._require_evidence_class_match(source, paths, checkpoint_payload)
            self._require_blocker_mode_match(source, paths, checkpoint_payload)
            if source.blocker_mode is BlockerMode.DIRECT and checkpoint_payload.get("offset") not in (
                0,
                source.size_bytes,
            ):
                raise ImagingSourceUnavailableError(
                    "A live direct capture cannot be joined across sessions. Start a new operation."
                )
            if phase and type(checkpoint_payload.get("offset")) is int:
                phase("validating", 0, checkpoint_payload["offset"])
            state = self._acquiring_state(
                operation, paths, checkpoint_payload, cancelled=cancelled, validating=validated
            )
            offset, digest, bad_regions, _, _ = state
            if operation.state is ImagingState.INTERRUPTED:
                operation = self._resume_claim(operation, source, now_utc())
            original = ImagingSource.model_validate(checkpoint_payload["source"])
            if offset == operation.expected_bytes and state[4].st_size == offset and offset > 0:
                self._check_synthetic_source(original, digest, bad_regions, offset)
                verifying = self._mark_verifying(operation, offset, digest, bad_regions, evidence_class(original))
                return self._verify_and_publish(
                    verifying, original, paths, bad_regions, cancelled=cancelled, phase=phase
                )
            if phase:
                phase("acquiring", offset, source.size_bytes)
            return self._finish_copy(
                operation, original, source_stat, paths, offset, copied, cancelled, state=state, phase=phase
            )

    @staticmethod
    def _actor() -> str:
        user, host = current_identity()
        return bound_actor(f"{user}@{host}")

    @staticmethod
    def _checkpoint_value(
        paths: OperationPaths, key: str, payload: dict[str, object] | None = None
    ) -> tuple[bool, object]:
        if payload is None:
            payload = read_checkpoint(paths.checkpoint)
        return (False, None) if payload is None else (True, payload.get(key))

    @classmethod
    def _require_evidence_class_match(
        cls, source: ImagingSource, paths: OperationPaths, payload: dict[str, object] | None = None
    ) -> None:
        present, recorded = cls._checkpoint_value(paths, "evidence_class", payload)
        if present and recorded != evidence_class(source):
            raise ImagingSourceUnavailableError(
                "The resume opt-in does not match the original evidence class; pass the original write-blocking flag."
            )

    @classmethod
    def _require_blocker_mode_match(
        cls, source: ImagingSource, paths: OperationPaths, payload: dict[str, object] | None = None
    ) -> None:
        present, recorded = cls._checkpoint_value(paths, "blocker_mode", payload)
        if present and recorded != source.blocker_mode.value:
            raise ImagingSourceUnavailableError(
                "The resume write-blocker mode does not match the original selection; pass the original flag."
            )
