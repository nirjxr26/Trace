from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Final

import structlog

from trace_core.core.domain import bound_actor
from trace_core.core.service import BaseService
from trace_core.updates.domain import UpdateFailureStage, UpdateResult, UpdateState, assert_transition
from trace_core.updates.dto import UpdateResultDto
from trace_core.updates.errors import UpdateError
from trace_core.updates.gate import ForensicOperationGate, GateDecision, UpdateGateContext
from trace_core.updates.lock import update_lock
from trace_core.updates.manifest import ReleaseManifest
from trace_core.updates.stages import SILENT, ProgressCallback, Stage, StageStatus

if TYPE_CHECKING:
    from trace_core.core.database.health import DbSnapshot
    from trace_core.core.database.session import DatabaseSessionManager
    from trace_core.updates.migration import MigrationResult

HEALTH_PASSED: Final[str] = "passed"
HEALTH_FAILED: Final[str] = "failed"


class UpdateLifecycle:
    def __init__(
        self,
        transaction_id: str,
        session_manager: "DatabaseSessionManager | None" = None,
        state: UpdateState = UpdateState.IDLE,
    ):
        from trace_core.core.database.session import DatabaseSessionManager, db_manager

        self.transaction_id = transaction_id
        self.session_manager: DatabaseSessionManager = session_manager or db_manager
        self.state = state

    def _record(
        self,
        current: str,
        manifest: ReleaseManifest,
        channel: str,
        started_at: datetime,
        *,
        result: str,
        failure_stage: str | None = None,
        failure_reason: str | None = None,
        override_reason: str | None = None,
        migration_range: str | None = None,
        health_check_result: str | None = None,
        backup_path: str | None = None,
        rollback: bool = False,
        restart_required: bool = False,
    ) -> UpdateResultDto:
        dto = UpdateResultDto(
            from_version=current,
            to_version=manifest.version,
            channel=channel,
            result=result,
            failure_stage=failure_stage,
            failure_reason=failure_reason,
            override_reason=override_reason,
            migration_range=migration_range,
            health_check_result=health_check_result,
            backup_path=backup_path,
            rollback=rollback,
            restart_required=restart_required,
            transaction_id=self.transaction_id,
            release_id=manifest.release_id,
            started_at=started_at,
        )
        return dto

    def _record_failure(
        self,
        current: str,
        manifest: ReleaseManifest,
        channel: str,
        started_at: datetime,
        failure_reason: str,
        override_note: str | None = None,
    ) -> None:
        from trace_core.updates.domain import UpdateFailureStage, can_transition

        failure_stage = UpdateFailureStage.from_state(self.state)
        if can_transition(self.state, UpdateState.FAILED):
            try:
                self.transition(UpdateState.FAILED)
            except Exception as transition_exc:
                structlog.get_logger().warning("failure state transition failed", error=str(transition_exc))
        try:
            self._record(
                current,
                manifest,
                channel,
                started_at,
                result=UpdateResult.FAILED,
                failure_stage=failure_stage,
                failure_reason=failure_reason,
                override_reason=override_note,
            )
        except Exception as record_exc:
            structlog.get_logger().warning("failure history recording failed", error=str(record_exc))

    def transition(self, to: UpdateState) -> None:
        from trace_core.updates.marker import write_marker

        assert_transition(self.state, to)
        write_marker(
            {
                "transaction_id": self.transaction_id,
                "state": str(to),
            }
        )
        self.state = to

    def _write_rollback_marker(self, state: UpdateState, target: str | None, backup_path: str | Path | None) -> None:
        from trace_core.updates.marker import write_marker

        write_marker(
            {
                "transaction_id": self.transaction_id,
                "state": str(state),
                "rollback_target": target or "",
                "backup_path": str(backup_path) if backup_path else "",
            }
        )

    def _override_parts(
        self, current: str, manifest: ReleaseManifest, allow_minimum_bypass: bool
    ) -> list[tuple[str, str, str]]:
        from trace_core.updates.migration import current_schema_version
        from trace_core.updates.policy import minimum_bypass_note

        parts: list[tuple[str, str, str]] = []
        if allow_minimum_bypass:
            note = minimum_bypass_note(current, manifest)
            if note:
                parts.append(("minimum_supported_version", manifest.minimum_supported_version or "", note))
        if manifest.backup_waiver and manifest.schema_target is not None:
            try:
                if manifest.schema_target > current_schema_version(self.session_manager):
                    parts.append(("backup_waiver", manifest.backup_waiver, f"backup waived: {manifest.backup_waiver}"))
            except Exception as exc:
                structlog.get_logger().warning("override-note schema check failed", error=str(exc))
                parts.append(("backup_waiver", manifest.backup_waiver, "schema check unavailable; see logs"))
        return parts

    @staticmethod
    def _join_override_parts(parts: list[tuple[str, str, str]]) -> str | None:
        return "; ".join(text for _, _, text in parts) or None

    def _override_note(self, current: str, manifest: ReleaseManifest, allow_minimum_bypass: bool) -> str | None:
        return self._join_override_parts(self._override_parts(current, manifest, allow_minimum_bypass))

    def _ledger_override(
        self,
        current: str,
        manifest: ReleaseManifest,
        parts: list[tuple[str, str, str]],
    ) -> None:
        if not parts:
            return
        from trace_core.audit.builder import for_update_policy_override
        from trace_core.audit.service import AuditService
        from trace_core.core.operators import current_identity, require_mutator

        gates = ",".join(gate for gate, _, _ in parts)
        blocked = ",".join(blocked for _, blocked, _ in parts)
        reason = "; ".join(text for _, _, text in parts)
        user, host = current_identity()
        with BaseService(self.session_manager).transaction() as uow:
            require_mutator(uow.session, action="update policy override")
            actor = bound_actor(f"{user}@{host}")
            uow.before_commit(
                AuditService(self.session_manager).record_hook(
                    lambda: for_update_policy_override(
                        from_version=current,
                        to_version=manifest.version,
                        authorized_by=actor,
                        gate=gates,
                        blocked_reason=blocked,
                        reason=reason,
                    ),
                    actor,
                )
            )

    def _check_release_health(
        self,
        base: Path,
        manifest: ReleaseManifest,
        snap: "DbSnapshot",
        schema_after: int | None = None,
        staged: Path | None = None,
    ) -> str:
        """Health must be called with a fresh snapshot taken after migration and before activation."""
        from trace_core.updates import pip_backend
        from trace_core.updates.migration import current_schema_version
        from trace_updater import updater as updater_mod

        if not snap.healthy or snap.pending:
            return HEALTH_FAILED
        target = updater_mod.releases_root(base) / manifest.version
        if not target.is_dir() or not any(target.iterdir()):
            return HEALTH_FAILED
        if manifest.schema_target is not None:
            after = schema_after
            if after is None:
                after = current_schema_version(self.session_manager)
            if after < manifest.schema_target:
                return HEALTH_FAILED
        # Pip layouts must prove the venv actually imports the target version;
        # a flipped pointer over stale code is a lying update.
        if not pip_backend.pip_health(manifest, staged):
            return HEALTH_FAILED
        return HEALTH_PASSED

    def _verify_activation(self, base: Path, manifest: ReleaseManifest) -> None:
        from trace_updater import updater as updater_mod

        if updater_mod.read_active(base) != manifest.version:
            raise UpdateError(f"activation not reflected for {manifest.version}")

    def run(
        self,
        manifest: ReleaseManifest,
        artifact_path: str | Path,
        *,
        channel: str = "stable",
        gate: ForensicOperationGate | None = None,
        backup_dir: str | Path | None = None,
        allow_minimum_bypass: bool = False,
        progress: ProgressCallback | None = None,
    ) -> UpdateResultDto:
        from trace_core.core.clock import now_utc
        from trace_core.core.settings import settings
        from trace_core.updates.checker import pointer_version
        from trace_core.updates.errors import UpdateNotAvailableError, UpdatePolicyBlockedError
        from trace_core.updates.policy import is_update_available

        progress = progress or SILENT
        if gate is None:
            from trace_core.devices.operation_state import forensic_operation_active

            gate = ForensicOperationGate(active_probe=lambda _context: forensic_operation_active(self.session_manager))
        current, pointer_problem = pointer_version()
        if pointer_problem is not None:
            raise UpdateError(f"cannot tell which version is installed - {pointer_problem}. Run `trace recovery`.")
        if current is None:
            current = settings.version
        if not is_update_available(current, manifest):
            raise UpdateNotAvailableError(f"no update available (current {current})")
        started_at = now_utc()
        from trace_core.updates.migration import (
            begin_update_migration,
            finish_update_migration,
            update_migration_owner,
        )

        pre_parts = self._override_parts(current, manifest, allow_minimum_bypass)
        pre_note = self._join_override_parts(pre_parts)
        with update_lock(), update_migration_owner(self.transaction_id):
            begin_update_migration(self.transaction_id)
            try:
                return self._run_locked(
                    manifest,
                    artifact_path,
                    channel,
                    gate,
                    backup_dir,
                    current,
                    started_at,
                    allow_minimum_bypass,
                    progress,
                    override_note=pre_note,
                )
            except UpdatePolicyBlockedError:
                raise
            except Exception as e:
                self._record_failure(current, manifest, channel, started_at, str(e), pre_note)
                raise
            except BaseException as e:
                self._record_failure(current, manifest, channel, started_at, f"interrupted: {type(e).__name__}")
                raise
            finally:
                import contextlib

                with contextlib.suppress(UpdateError):
                    finish_update_migration(self.transaction_id)

    def _verify_stage(self, manifest: ReleaseManifest, artifact_path: str | Path) -> None:
        from trace_core.updates.verifier import verify_manifest

        verify_manifest(manifest, Path(artifact_path))

    def _download_stage(self, manifest: ReleaseManifest, artifact_path: str | Path, staging_dir: Path) -> Path:
        from trace_core.updates.verifier import resolve_artifact
        from trace_updater import updater as updater_mod

        artifact = resolve_artifact(manifest, Path(artifact_path))
        return updater_mod.stage_artifact(
            Path(artifact_path),
            staging_dir,
            expected_sha256=artifact.sha256,
            binding={
                "transaction_id": self.transaction_id,
                "release_id": manifest.release_id,
                "version": manifest.version,
            },
        )

    def _assert_verified_stage(
        self,
        staging_dir: Path,
        staged: Path,
        manifest: ReleaseManifest,
    ) -> None:
        from trace_core.core.fs import sha256_file
        from trace_core.updates import staging as staging_mod
        from trace_core.updates.verifier import resolve_artifact

        artifact = resolve_artifact(manifest, staged)
        staging_mod.write_staged_record(
            staging_dir,
            {
                "release_id": manifest.release_id,
                "version": manifest.version,
                "filename": staged.name,
                # Measured from the staged bytes. This used to record the manifest's
                # own claim into a field named "actual", so staging.is_verified_stage
                # compared the expected hash against itself and always agreed.
                "expected_sha256": artifact.sha256,
                "actual_sha256": sha256_file(staged),
                "signing_key_id": manifest.signing_key_id,
                "verification": "passed",
            },
        )
        if not staging_mod.is_verified_stage(staging_dir, staged):
            # H-14: this transitioned to FAILED *and* wrote a history row before raising, so
            # run()'s generic handler wrote a second FAILED row for the same transaction_id.
            # The caller owns both the transition and the history for a raise; this only
            # raises, which also keeps the stage label accurate (STAGED -> "staging").
            from trace_core.updates.errors import UpdateVerificationError

            raise UpdateVerificationError("staged artifact failed re-verification")

    def _install_stage(self, staged: Path, base: Path, manifest: ReleaseManifest) -> None:
        from trace_updater import updater as updater_mod

        updater_mod.stage_release(
            staged.parent,
            base,
            manifest.version,
            expected=[staged.name],
            release_meta={
                "version": manifest.version,
                "release_id": manifest.release_id,
                "schema_min": manifest.schema_min,
                "schema_target": manifest.schema_target,
            },
            reuse_existing=True,
        )

    def _pip_install_stage(self, staged: Path) -> None:
        """Install the verified wheel into the running venv. No-op off venv layouts."""
        from trace_core.updates import pip_backend

        python = pip_backend.venv_python()
        if python is not None and pip_backend.pip_layout_for(staged):
            pip_backend.pip_install_wheel(python, staged)

    def _run_locked(
        self,
        manifest: ReleaseManifest,
        artifact_path: str | Path,
        channel: str,
        gate: ForensicOperationGate,
        backup_dir: str | Path | None,
        current: str,
        started_at: datetime,
        allow_minimum_bypass: bool = False,
        progress: ProgressCallback = SILENT,
        override_note: str | None = None,
    ) -> UpdateResultDto:
        from trace_core.core.database.health import fetch_db_snapshot
        from trace_core.updates.migration import current_schema_version, run_updater_migration
        from trace_updater import updater as updater_mod

        # Outer run() already holds update_lock(); inner is reentrant via thread-local depth.
        with update_lock():
            from trace_core.core.settings import settings
            from trace_core.updates.checker import pointer_version
            from trace_core.updates.errors import UpdateNotAvailableError
            from trace_core.updates.policy import is_update_available

            fresh, pointer_problem = pointer_version()
            if pointer_problem is not None:
                raise UpdateError(f"cannot tell which version is installed - {pointer_problem}. Run `trace recovery`.")
            current = fresh if fresh is not None else settings.version
            if not is_update_available(current, manifest):
                raise UpdateNotAvailableError(f"no update available (current {current})")
            self.transition(UpdateState.CHECKING)
            override_note = self._authorize(
                current, manifest, channel, started_at, gate, allow_minimum_bypass, override_note
            )
            self._ledger_override(current, manifest, self._override_parts(current, manifest, allow_minimum_bypass))
            self.transition(UpdateState.AVAILABLE)
            self.transition(UpdateState.READY_TO_INSTALL)
            self._verify_stage(manifest, artifact_path)
            from trace_updater.updater import install_root as _install_root

            base = _install_root()
            # H-19: this swallowed the error and substituted None, a value known to be wrong.
            # `_check_release_health` then failed the schema check against it and rolled
            # back a perfectly healthy update. A verdict computed from a substituted value
            # is not a verdict, so call it for its DB-failure side effect and discard the
            # number — the post-migration `schema_after` is the one the health check reads.
            _ = current_schema_version(self.session_manager)
            staging_dir = base / "staging" / self.transaction_id
            self.transition(UpdateState.DOWNLOADING)
            staged = self._download_stage(manifest, artifact_path, staging_dir)
            progress.on_stage(Stage.VERIFY, StageStatus.ACTIVE)
            self._assert_verified_stage(staging_dir, staged, manifest)
            progress.on_stage(Stage.VERIFY, StageStatus.DONE)
            self.transition(UpdateState.STAGED)
            self.transition(UpdateState.INSTALLING)
            progress.on_stage(Stage.INSTALL, StageStatus.ACTIVE)
            self._install_stage(staged, base, manifest)
            self._pip_install_stage(staged)
            self.transition(UpdateState.MIGRATING)
            migration = run_updater_migration(
                self.session_manager,
                self.transaction_id,
                schema_min=manifest.schema_min,
                schema_target=manifest.schema_target,
                backup_required=manifest.backup_required,
                backup_dir=backup_dir or (base / "backups"),
                backup_waiver=manifest.backup_waiver,
                use_installed_code=True,
            )
            self.transition(UpdateState.HEALTH_CHECK)
            progress.on_stage(Stage.INSTALL, StageStatus.DONE)
            progress.on_stage(Stage.HEALTH, StageStatus.ACTIVE)
            snap = fetch_db_snapshot(self.session_manager)
            # H-19: same defect as schema_before — a substituted schema_after silently passed the
            # post-migration check, so a migration that did not reach its target looked healthy.
            schema_after = current_schema_version(self.session_manager)
            health = self._check_release_health(base, manifest, snap, schema_after, staged=staged)
            if health != HEALTH_PASSED:
                return self._rollback_failed_health(
                    base, manifest, channel, current, started_at, migration, override_note, health
                )
            updater_mod.activate(base, manifest.version)
            try:
                self._verify_activation(base, manifest)
            except Exception as e:
                # H-15: the pointer is already flipped and the DB already migrated, so a
                # failed post-activation verify left half-applied state marked FAILED with
                # no reconciliation path. Activation is not the point of no return —
                # roll back exactly as the health-check failure path does.
                return self._rollback_failed_activation(
                    base, manifest, channel, current, started_at, migration, override_note, health, e
                )
            return self._finish_update(base, manifest, channel, current, started_at, migration, health, override_note)

    def _authorize(
        self,
        current: str,
        manifest: ReleaseManifest,
        channel: str,
        started_at: datetime,
        gate: ForensicOperationGate,
        allow_minimum_bypass: bool,
        override_note: str | None,
    ) -> str | None:
        from trace_core.updates.errors import UpdatePolicyBlockedError
        from trace_core.updates.policy import is_installable

        decision = gate.can_install_update(
            UpdateGateContext(target_version=manifest.version, transaction_id=self.transaction_id)
        )
        match decision:
            case GateDecision.ACTIVE_OPERATION:
                forensic_active = True
            case GateDecision.ALLOWED:
                forensic_active = False
            case _:
                raise UpdateError("unknown forensic-operation state; failing closed")

        verdict = is_installable(current, manifest, channel, forensic_active, allow_minimum_bypass)
        reason = verdict.reason
        if override_note is None:
            override_note = self._override_note(current, manifest, allow_minimum_bypass) if verdict.ok else None
        if not verdict.ok:
            self.transition(UpdateState.FAILED)
            self._record(
                current,
                manifest,
                channel,
                started_at,
                result=UpdateResult.FAILED,
                failure_stage=UpdateFailureStage.POLICY,
                failure_reason=reason,
            )
            raise UpdatePolicyBlockedError(reason or "update blocked by policy")
        return override_note

    def _rollback_failed_health(
        self,
        base: Path,
        manifest: ReleaseManifest,
        channel: str,
        current: str,
        started_at: datetime,
        migration: "MigrationResult",
        override_note: str | None,
        health: str,
    ) -> UpdateResultDto:
        from trace_core.core.database.health import fetch_db_snapshot
        from trace_core.updates.migration import rollback_release
        from trace_updater import updater as updater_mod

        self.transition(UpdateState.ROLLING_BACK)
        rollback_target = updater_mod.read_active(base)
        self._write_rollback_marker(UpdateState.ROLLING_BACK, rollback_target, migration["backup"])
        try:
            restored = rollback_release(base, self.session_manager, migration["backup"], target=rollback_target)
            restored_snap = fetch_db_snapshot(self.session_manager)
            restored_health = HEALTH_PASSED if restored_snap.healthy and not restored_snap.pending else HEALTH_FAILED
        except (OSError, UpdateError) as e:
            self.transition(UpdateState.RECOVERY_REQUIRED)
            self._write_rollback_marker(UpdateState.RECOVERY_REQUIRED, rollback_target, migration["backup"])
            return self._record(
                current,
                manifest,
                channel,
                started_at,
                result=UpdateResult.FAILED,
                failure_stage=UpdateFailureStage.HEALTH,
                failure_reason=f"rollback failed: {e}",
                migration_range=f"{migration['schema']}",
                health_check_result=health,
                backup_path=migration["backup"],
                override_reason=override_note,
            )
        self.transition(UpdateState.ROLLED_BACK)
        return self._record(
            current,
            manifest,
            channel,
            started_at,
            result=UpdateResult.ROLLED_BACK,
            failure_stage=UpdateFailureStage.HEALTH,
            migration_range=f"{migration['schema']}",
            health_check_result=f"failed; restored {restored} health {restored_health}",
            backup_path=migration["backup"],
            override_reason=override_note,
            rollback=True,
        )

    def _rollback_failed_activation(
        self,
        base: Path,
        manifest: ReleaseManifest,
        channel: str,
        current: str,
        started_at: datetime,
        migration: "MigrationResult",
        override_note: str | None,
        health: str,
        error: Exception,
    ) -> UpdateResultDto:
        from trace_core.updates.migration import rollback_release
        from trace_updater import updater as updater_mod

        self.transition(UpdateState.ROLLING_BACK)
        rollback_target = updater_mod.read_previous(base)
        self._write_rollback_marker(UpdateState.ROLLING_BACK, rollback_target, migration["backup"])
        try:
            rollback_release(base, self.session_manager, migration["backup"], target=rollback_target)
        except (OSError, UpdateError):
            self.transition(UpdateState.RECOVERY_REQUIRED)
            self._write_rollback_marker(UpdateState.RECOVERY_REQUIRED, rollback_target, migration["backup"])
            return self._record(
                current,
                manifest,
                channel,
                started_at,
                result=UpdateResult.FAILED,
                failure_stage=UpdateFailureStage.ACTIVATION,
                failure_reason=f"post-activation verification failed ({error}); rollback failed",
                migration_range=f"{migration['schema']}",
                health_check_result=health,
                backup_path=migration["backup"],
                override_reason=override_note,
            )
        self.transition(UpdateState.ROLLED_BACK)
        return self._record(
            current,
            manifest,
            channel,
            started_at,
            result=UpdateResult.ROLLED_BACK,
            failure_stage=UpdateFailureStage.ACTIVATION,
            failure_reason=f"post-activation verification failed: {error}",
            migration_range=f"{migration['schema']}",
            health_check_result=f"passed; reverted after activation check failed: {error}",
            backup_path=migration["backup"],
            override_reason=override_note,
            rollback=True,
        )

    def _finish_update(
        self,
        base: Path,
        manifest: ReleaseManifest,
        channel: str,
        current: str,
        started_at: datetime,
        migration: "MigrationResult",
        health: str,
        override_note: str | None,
    ) -> UpdateResultDto:
        from trace_core.updates.marker import write_marker
        from trace_updater import updater as updater_mod

        # ponytail: keep_backups restates updater.RETENTION_BACKUPS; parameter stays for callers
        updater_mod.prune_retention(base)
        self.transition(UpdateState.COMPLETED)
        dto = self._record(
            current,
            manifest,
            channel,
            started_at,
            result=UpdateResult.SUCCESS,
            migration_range=f"{migration['schema']}",
            health_check_result=health,
            backup_path=migration["backup"],
            override_reason=override_note,
            restart_required=manifest.restart_required,
        )
        write_marker(
            {
                "transaction_id": self.transaction_id,
                "state": str(UpdateState.COMPLETED),
                "previous_version": current,
                "target_version": manifest.version,
                "release_id": manifest.release_id,
                "result": "completed",
                "migration_range": f"{migration['schema']}",
                "health_check_result": health,
                "backup_path": migration["backup"],
                "rollback_performed": False,
                "restart_required": manifest.restart_required,
            }
        )
        return dto
