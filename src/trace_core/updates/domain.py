from enum import StrEnum
from typing import Annotated

from pydantic import AfterValidator

from trace_core.updates.errors import UpdateError


class UpdateState(StrEnum):
    IDLE = "IDLE"
    CHECKING = "CHECKING"
    AVAILABLE = "AVAILABLE"
    AVAILABLE_BUT_DEFERRED = "AVAILABLE_BUT_DEFERRED"
    AVAILABLE_BUT_POLICY_BLOCKED = "AVAILABLE_BUT_POLICY_BLOCKED"
    READY_TO_INSTALL = "READY_TO_INSTALL"
    DOWNLOADING = "DOWNLOADING"
    STAGED = "STAGED"
    INSTALLING = "INSTALLING"
    MIGRATING = "MIGRATING"
    HEALTH_CHECK = "HEALTH_CHECK"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    ROLLING_BACK = "ROLLING_BACK"
    ROLLED_BACK = "ROLLED_BACK"
    RECOVERY_REQUIRED = "RECOVERY_REQUIRED"


_ALLOWED: dict[UpdateState, set[UpdateState]] = {
    UpdateState.IDLE: {UpdateState.CHECKING, UpdateState.FAILED},
    UpdateState.CHECKING: {UpdateState.AVAILABLE, UpdateState.IDLE, UpdateState.FAILED},
    UpdateState.AVAILABLE: {
        UpdateState.AVAILABLE_BUT_DEFERRED,
        UpdateState.AVAILABLE_BUT_POLICY_BLOCKED,
        UpdateState.READY_TO_INSTALL,
        UpdateState.FAILED,
        UpdateState.IDLE,
    },
    UpdateState.AVAILABLE_BUT_DEFERRED: {UpdateState.AVAILABLE, UpdateState.FAILED, UpdateState.IDLE},
    UpdateState.AVAILABLE_BUT_POLICY_BLOCKED: {UpdateState.AVAILABLE, UpdateState.FAILED, UpdateState.IDLE},
    UpdateState.READY_TO_INSTALL: {UpdateState.DOWNLOADING, UpdateState.FAILED},
    UpdateState.DOWNLOADING: {UpdateState.STAGED, UpdateState.FAILED},
    UpdateState.STAGED: {UpdateState.INSTALLING, UpdateState.FAILED},
    UpdateState.INSTALLING: {UpdateState.MIGRATING, UpdateState.ROLLING_BACK, UpdateState.FAILED},
    UpdateState.MIGRATING: {UpdateState.HEALTH_CHECK, UpdateState.ROLLING_BACK, UpdateState.FAILED},
    UpdateState.HEALTH_CHECK: {UpdateState.COMPLETED, UpdateState.ROLLING_BACK, UpdateState.FAILED},
    UpdateState.COMPLETED: set(),
    UpdateState.ROLLING_BACK: {UpdateState.ROLLED_BACK, UpdateState.RECOVERY_REQUIRED, UpdateState.FAILED},
    # ROLLED_BACK has no outgoing edge. It is a durable terminal: the rollback already ran
    # and previous-version now names the release that failed, so re-entering would
    # re-activate that release. `trace recovery` reads the marker, not this table.
    UpdateState.ROLLED_BACK: set(),
    UpdateState.FAILED: {UpdateState.IDLE},
    # Not a dead end. RECOVERY_REQUIRED had one outgoing edge and no caller ever took it,
    # so a user who reached it had no way back. ROLLED_BACK is what recovery records.
    UpdateState.RECOVERY_REQUIRED: {UpdateState.ROLLED_BACK, UpdateState.IDLE},
}


def can_transition(a: UpdateState, b: UpdateState) -> bool:
    return b in _ALLOWED.get(a, set())


def assert_transition(a: UpdateState, b: UpdateState) -> None:
    if not can_transition(a, b):
        raise UpdateError(f"illegal update transition {a} -> {b}")


class UpdateChannel(StrEnum):
    STABLE = "stable"
    BETA = "beta"

    @classmethod
    def contains(cls, value: str) -> bool:
        """Single choke point for channel validation. Shared by manifest/policy."""
        return value in (cls.STABLE, cls.BETA)

    @classmethod
    def validate(cls, value: str) -> str:
        """Return the value when known, else ValueError naming it. Single source for DTO/manifest validators."""
        if not cls.contains(value):
            raise ValueError(f"unknown channel {value!r}")
        return value


KnownChannel = Annotated[str, AfterValidator(UpdateChannel.validate)]


class UpdateResult(StrEnum):
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"
    ROLLED_BACK = "ROLLED_BACK"


class UpdateFailureStage(StrEnum):
    """Single source for failure_stage values persisted in history."""

    POLICY = "policy"
    STAGING = "staging"
    HEALTH = "health"
    RECOVERY = "recovery"
    MIGRATION = "migration"
    # The pointer is flipped and the DB migrated, but the post-activation check failed.
    ACTIVATION = "activation"
    UNKNOWN = "unknown"

    @classmethod
    def from_state(cls, state: UpdateState) -> "UpdateFailureStage":
        """Single source mapping lifecycle states to persisted stages."""
        if state in (
            UpdateState.CHECKING,
            UpdateState.AVAILABLE,
            UpdateState.AVAILABLE_BUT_DEFERRED,
            UpdateState.AVAILABLE_BUT_POLICY_BLOCKED,
        ):
            return cls.POLICY
        if state in (
            UpdateState.READY_TO_INSTALL,
            UpdateState.DOWNLOADING,
            UpdateState.STAGED,
            UpdateState.INSTALLING,
        ):
            return cls.STAGING
        if state is UpdateState.MIGRATING:
            return cls.MIGRATION
        if state is UpdateState.HEALTH_CHECK:
            return cls.HEALTH
        if state in (UpdateState.ROLLING_BACK, UpdateState.RECOVERY_REQUIRED):
            return cls.RECOVERY
        return cls.UNKNOWN
