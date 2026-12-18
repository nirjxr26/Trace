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
from trace_core.core.fs import check_contained, ensure_dir, file_lock
from trace_core.core.operators import require_mutator
from trace_core.core.service import BaseService
from trace_core.core.settings import settings
from trace_core.imaging.destination import relative_locator, write_manifest
from trace_core.imaging.domain import (
    ImagingDestinationError,
    ImagingEncryption,
    ImagingOperation,
    ImagingReadbackError,
    ImagingState,
)
from trace_core.imaging.paths import _IMAGING_OPERATION, operation_paths, read_manifest_payload
from trace_core.imaging.repository import SqlAlchemyImagingRepository
from trace_core.imaging.vault import ALGORITHM, open_sealed, seal_file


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
                paths = operation_paths(operation.case_number, operation.id)
                sealed = paths.image.with_name("image.raw.sealed")
                seal_meta = paths.case_dir / "seal.json"
                if seal_meta.exists() or sealed.exists():
                    raise ImagingDestinationError("This image is already sealed.")
                image_path = check_contained(root / image_relpath, root, what="imaging artifact")
                sealed_size, header = seal_file(image_path, sealed, passphrase, digest)
                created[sealed] = sealed.stat()
                if header.get("alg") != ALGORITHM:
                    raise ImagingDestinationError("The sealed image algorithm is not supported.")
                encryption = ImagingEncryption(
                    algorithm=ALGORITHM,
                    sealed_relpath=relative_locator(root, sealed),
                    plaintext_sha256=digest,
                    sealed_size_bytes=sealed_size,
                )
                write_manifest(
                    seal_meta,
                    canonical_json({"encryption": encryption.model_dump(mode="json")}) + b"\n",
                )
                created[seal_meta] = seal_meta.stat()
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
                return encryption
        except BaseException:
            self._cleanup_seal_files(created)
            raise

    def open_sealed_image(self, operation_id: UUID, passphrase: str, out: str | Path) -> Path:
        root = Path(settings.storage_root)
        target = Path(out).expanduser()
        created: dict[Path, os.stat_result] = {}
        try:
            with self.transaction() as uow:
                require_mutator(uow.session, action="unseal an image")
                operation = SqlAlchemyImagingRepository(uow.session).get(operation_id)
                if operation is None:
                    raise NotFoundError(_IMAGING_OPERATION, str(operation_id))
                if operation.state is not ImagingState.BYTE_VERIFIED:
                    raise InvalidCaseStateError("Only a byte-verified image can be unsealed.")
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
                ensure_dir(target.parent)
                digest = open_sealed(sealed, target, passphrase)
                created[target] = target.stat()
                if digest != operation.acquisition_sha256:
                    raise ImagingReadbackError("Unsealed image does not match the operation digest.")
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
