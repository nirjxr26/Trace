import os
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import UUID

from trace_core.audit.builder import for_imaging_event
from trace_core.audit.domain import AuditAction
from trace_core.audit.service import AuditService
from trace_core.cases.service import InvalidCaseStateError
from trace_core.core.canonical import canonical_json
from trace_core.core.errors import NotFoundError
from trace_core.core.fs import check_contained, file_lock
from trace_core.core.operators import require_mutator
from trace_core.core.service import BaseService
from trace_core.core.settings import settings
from trace_core.imaging.destination import (
    artifact_stat,
    publication_journal,
    relative_locator,
    unchanged,
    write_manifest,
)
from trace_core.imaging.domain import (
    ImagingDestinationError,
    ImagingEncryption,
    ImagingOperation,
    ImagingReadbackError,
    ImagingState,
)
from trace_core.imaging.paths import _IMAGING_OPERATION, operation_paths, read_manifest_payload
from trace_core.imaging.repository import SqlAlchemyImagingRepository
from trace_core.imaging.vault import ALGORITHM, open_sealed, recover_seal, seal_file


class SealingWorkflow(BaseService):
    if TYPE_CHECKING:

        def _actor(self) -> str: ...

    @staticmethod
    def _seal_inputs(operation: ImagingOperation | None, operation_id: UUID) -> tuple[ImagingOperation, str, str]:
        if operation is None:
            raise NotFoundError(_IMAGING_OPERATION, str(operation_id))
        if operation.state is not ImagingState.BYTE_VERIFIED or operation.image_relpath is None:
            raise InvalidCaseStateError("Only a byte-verified image can be sealed.")
        digest = operation.acquisition_sha256
        if not digest:
            raise ImagingDestinationError("The operation has no acquisition digest.")
        return operation, digest, operation.image_relpath

    @staticmethod
    def _cleanup_seal_files(created: dict[Path, os.stat_result]) -> None:
        for path, owned in created.items():
            if path.exists() and os.path.samestat(path.stat(), owned):
                path.unlink()

    def seal_image(self, operation_id: UUID, passphrase: str) -> ImagingEncryption:
        root = Path(settings.storage_root)
        with file_lock(root / "locks" / f"seal-{operation_id}.lock"):
            return self._seal_locked(operation_id, passphrase, root)

    def _seal_locked(self, operation_id: UUID, passphrase: str, root: Path) -> ImagingEncryption:
        created: dict[Path, os.stat_result] = {}
        try:
            with self.transaction() as uow:
                require_mutator(uow.session, action="seal an image")
                operation = SqlAlchemyImagingRepository(uow.session).get(operation_id)
                operation, digest, image_relpath = self._seal_inputs(operation, operation_id)
                recorded = SqlAlchemyImagingRepository(uow.session).seal_details(operation)
            paths = operation_paths(operation.case_number, operation.id)
            sealed = paths.image.with_name("image.raw.sealed")
            seal_meta = paths.case_dir / "seal.json"
            if recorded or (seal_meta.exists() and not sealed.exists()):
                raise ImagingDestinationError("This image is already sealed.")
            image_path = check_contained(root / image_relpath, root, what="imaging artifact")
            initial = artifact_stat(image_path)
            if sealed.exists():
                sealed_size = recover_seal(sealed, passphrase, digest)
            else:
                sealed_size, _ = seal_file(image_path, sealed, passphrase, digest)
                created[sealed] = artifact_stat(sealed)
            sealed_stat = artifact_stat(sealed)
            encryption = ImagingEncryption(
                algorithm=ALGORITHM,
                sealed_relpath=relative_locator(root, sealed),
                plaintext_sha256=digest,
                sealed_size_bytes=sealed_size,
            )
            metadata = canonical_json({"version": 2, "encryption": encryption.model_dump(mode="json")}) + b"\n"
            if seal_meta.exists():
                artifact_stat(seal_meta)
                if seal_meta.read_bytes() != metadata:
                    raise ImagingDestinationError("The existing seal metadata conflicts with this operation.")
            else:
                write_manifest(seal_meta, metadata)
                created[seal_meta] = artifact_stat(seal_meta)
            metadata_stat = artifact_stat(seal_meta)
            with self.transaction() as uow:
                require_mutator(uow.session, action="seal an image")
                if SqlAlchemyImagingRepository(uow.session).get(operation_id) != operation:
                    raise ImagingDestinationError("The imaging operation changed.")
                if any(not unchanged(path, info) for path, info in created.items()):
                    raise ImagingDestinationError("The output changed before audit commit.")
                if not unchanged(sealed, sealed_stat) or not unchanged(seal_meta, metadata_stat):
                    raise ImagingDestinationError("The seal changed before commit.")
                if not unchanged(image_path, initial):
                    raise ImagingDestinationError("The image changed during sealing.")
                uow.before_commit(
                    AuditService(self.session_manager).record_hook(
                        lambda: for_imaging_event(
                            AuditAction.IMAGING_SEALED,
                            operation.case_number,
                            operation.case_id,
                            operation.id,
                            {"sealed_relpath": encryption.sealed_relpath, "algorithm": encryption.algorithm},
                        ),
                        self._actor(),
                    )
                )
        except BaseException:
            self._cleanup_seal_files(created)
            raise
        try:
            publication_journal(sealed).unlink(missing_ok=True)
        except OSError:
            from trace_core.core.logging import get_logger

            get_logger().warning("Seal committed; publication journal cleanup failed.")
        return encryption

    def open_sealed_image(self, operation_id: UUID, passphrase: str, out: str | Path) -> Path:
        root = Path(settings.storage_root)
        with file_lock(root / "locks" / f"seal-{operation_id}.lock"):
            return self._open_locked(operation_id, passphrase, Path(out).expanduser(), root)

    def _open_locked(self, operation_id: UUID, passphrase: str, target: Path, root: Path) -> Path:
        created: dict[Path, os.stat_result] = {}
        try:
            with self.transaction() as uow:
                require_mutator(uow.session, action="unseal an image")
                operation = SqlAlchemyImagingRepository(uow.session).get(operation_id)
                if operation is None:
                    raise NotFoundError(_IMAGING_OPERATION, str(operation_id))
                if operation.state is not ImagingState.BYTE_VERIFIED:
                    raise InvalidCaseStateError("Only a byte-verified image can be unsealed.")
                if not SqlAlchemyImagingRepository(uow.session).seal_details(operation):
                    raise ImagingDestinationError("This image has no committed seal.")
            seal_meta = operation_paths(operation.case_number, operation.id).case_dir / "seal.json"
            if not seal_meta.is_file():
                raise ImagingDestinationError("This image has no sealed copy.")
            payload = read_manifest_payload(seal_meta)
            try:
                encryption = ImagingEncryption.model_validate(payload["encryption"])
            except (ValueError, KeyError) as exc:
                raise ImagingDestinationError("The sealed image metadata is malformed.") from exc
            sealed = check_contained(root / encryption.sealed_relpath, root, what="sealed image")
            if target.exists() and not target.is_file():
                raise ImagingDestinationError("The unseal destination must be a regular file path.")
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if not operation.acquisition_sha256 or encryption.plaintext_sha256 != operation.acquisition_sha256:
                raise ImagingReadbackError("Sealed metadata does not match the operation digest.")
            if (
                sealed != seal_meta.parent / "image.raw.sealed"
                or artifact_stat(sealed).st_size != encryption.sealed_size_bytes
            ):
                raise ImagingDestinationError("Invalid sealed image location or size.")
            digest = open_sealed(sealed, target, passphrase, operation.acquisition_sha256)
            created[target] = target.stat()
            if digest != operation.acquisition_sha256:
                raise ImagingReadbackError("Unsealed image does not match the operation digest.")
            with self.transaction() as uow:
                require_mutator(uow.session, action="unseal an image")
                if SqlAlchemyImagingRepository(uow.session).get(operation_id) != operation:
                    raise ImagingDestinationError("The imaging operation changed.")
                if any(not unchanged(path, info) for path, info in created.items()):
                    raise ImagingDestinationError("The output changed before audit commit.")
                uow.before_commit(
                    AuditService(self.session_manager).record_hook(
                        lambda: for_imaging_event(
                            AuditAction.IMAGING_UNSEALED,
                            operation.case_number,
                            operation.case_id,
                            operation.id,
                            {"digest": digest, "out": str(target)},
                        ),
                        self._actor(),
                    )
                )
                return target
        except BaseException:
            self._cleanup_seal_files(created)
            raise
