from pathlib import Path
from uuid import UUID

from sqlalchemy.orm import Session

from trace_core.audit.builder import for_imaging_event, for_imaging_reservation
from trace_core.audit.domain import AuditAction
from trace_core.audit.service import AuditService
from trace_core.cases.domain import normalize_number, require_no_active_imaging
from trace_core.cases.repository import SqlAlchemyCaseRepository
from trace_core.cases.service import CaseNotFoundError, InvalidCaseStateError, as_invalid_state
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
from trace_core.imaging.destination import read_checkpoint, verify_image_with_pieces
from trace_core.imaging.domain import (
    EvidenceClass,
    ImagingDestinationError,
    ImagingFailure,
    ImagingOperation,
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
    start_details,
)
from trace_core.imaging.repository import SqlAlchemyImagingRepository
from trace_core.imaging.sealing import SealingWorkflow
from trace_core.imaging.stream import Cancelled, Progress
from trace_core.updates.lock import update_lock

_VIEW_IMAGING = "view imaging operations"


def _require_viewer(session: Session, action: str = _VIEW_IMAGING) -> None:
    require_role(session, ROLE_ADMIN, ROLE_AUDITOR, ROLE_INVESTIGATOR, action=action)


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
        root = Path(settings.storage_root)
        with self.transaction() as uow:
            _require_viewer(uow.session, "verify an image")
            operation = SqlAlchemyImagingRepository(uow.session).get(operation_id)
            if operation is None:
                raise NotFoundError(_IMAGING_OPERATION, str(operation_id))
            if operation.state is not ImagingState.BYTE_VERIFIED:
                raise InvalidCaseStateError("Only a byte-verified image can be re-verified.")
            if operation.manifest_relpath is None or operation.image_relpath is None:
                raise ImagingDestinationError("The operation has no recorded image artifacts.")
            manifest_path = check_contained(root / operation.manifest_relpath, root, what="imaging manifest")
            image_path = check_contained(root / operation.image_relpath, root, what="imaging artifact")
            payload = read_manifest_payload(manifest_path)
            expected_bytes = payload.get("expected_bytes")
            expected_sha256 = payload.get("acquisition_sha256")
            if not isinstance(expected_bytes, int) or not isinstance(expected_sha256, str):
                raise ImagingDestinationError("The imaging manifest is malformed.")
            if operation.expected_bytes is None or operation.acquisition_sha256 is None:
                raise ImagingDestinationError("The operation has no recorded image digest.")
            if expected_bytes != operation.expected_bytes or expected_sha256 != operation.acquisition_sha256:
                raise ImagingDestinationError("The manifest does not match the recorded imaging operation.")
            recorded_mode = payload.get("blocker_mode")
            if recorded_mode is not None and recorded_mode != operation.blocker_mode.value:
                raise ImagingDestinationError("The manifest write-blocker mode does not match the imaging operation.")
            matched, pieces, observed, count = verify_image_with_pieces(image_path, expected_bytes, expected_sha256)
            details = SqlAlchemyImagingRepository(uow.session).verification_details(operation)
            metadata_ok = manifest_matches(payload, operation, pieces) and self._damage_matches(
                details, bad_regions_from_payload(payload), str(payload.get("evidence_class"))
            )
            verified = matched and metadata_ok
            uow.before_commit(
                AuditService(self.session_manager).record_hook(
                    lambda: for_imaging_event(
                        AuditAction.IMAGING_VERIFYING,
                        operation.case_number,
                        operation.case_id,
                        operation.id,
                        {
                            "verified": verified,
                            "expected_sha256": expected_sha256,
                            "readback_sha256": observed,
                            "readback_bytes": count,
                            "complete": count == expected_bytes,
                            "bytes_verified": matched,
                            "manifest_verified": metadata_ok,
                            "piecewise_verified": isinstance((piecewise := payload.get("piecewise")), dict)
                            and piecewise.get("hashes") == list(pieces)
                            and count == expected_bytes,
                        },
                    ),
                    self._actor(),
                )
            )
            return verified

    def abandon(self, operation_id: UUID) -> ImagingOperation:
        with update_lock(), self.transaction() as uow:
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
    ) -> ImagingOperation:
        with update_lock():
            operation = self._load_acquirable(operation_id)
            device_service = self._device_service_for(fixture_root, source_node, allow_real_hardware)
            source, source_stat = self._preflight(
                device_service,
                source_node,
                allow_real_hardware,
                None if operation.state is ImagingState.PREPARING else operation,
                allow_software_write_block,
                attest_hardware_write_block,
                no_write_blocker,
            )
            paths = operation_paths(operation.case_number, operation.id)
            if operation.state is ImagingState.PREPARING:
                claimed = self._claim(operation, source, paths)
                return self._finish_copy(claimed, source, source_stat, paths, 0, progress, cancelled)
            checkpoint_payload = read_checkpoint(paths.checkpoint)
            self._require_evidence_class_match(source, paths, checkpoint_payload)
            self._require_blocker_mode_match(source, paths, checkpoint_payload)
            if operation.state is ImagingState.VERIFYING:
                return self._recover_verification(operation, source, paths, checkpoint_payload)
            state = self._acquiring_state(operation, paths, checkpoint_payload)
            offset, digest, bad_regions, _, _ = state
            if operation.state is ImagingState.INTERRUPTED:
                operation = self._resume_claim(operation, source, now_utc())
            if offset == operation.expected_bytes and state[4].st_size == offset and offset > 0:
                verifying = self._mark_verifying(operation, offset, digest, bad_regions, evidence_class(source))
                return self._verify_and_publish(verifying, source, paths, bad_regions)
            return self._finish_copy(operation, source, source_stat, paths, offset, progress, cancelled, state=state)

    @staticmethod
    def _actor() -> str:
        user, host = current_identity()
        return bound_actor(f"{user}@{host}")

    @staticmethod
    def _evidence_class(source: ImagingSource) -> EvidenceClass:
        return evidence_class(source)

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
        if present and recorded != cls._evidence_class(source):
            raise ImagingSourceUnavailableError(
                "The resume opt-in does not match the original evidence class; pass the original write-blocking flag."
            )

    @classmethod
    def _require_blocker_mode_match(
        cls, source: ImagingSource, paths: OperationPaths, payload: dict[str, object] | None = None
    ) -> None:
        present, recorded = cls._checkpoint_value(paths, "blocker_mode", payload)
        if present and recorded is not None and recorded != source.blocker_mode.value:
            raise ImagingSourceUnavailableError(
                "The resume write-blocker mode does not match the original selection; pass the original flag."
            )

    @staticmethod
    def _start_details(source: ImagingSource, paths: OperationPaths | None, *, resumed: bool) -> dict[str, object]:
        return start_details(source, paths, resumed=resumed)
