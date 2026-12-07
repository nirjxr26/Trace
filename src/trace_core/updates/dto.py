from datetime import datetime

from pydantic import Field, field_validator

from trace_core.core.clock import now_utc
from trace_core.core.dto import BaseDto
from trace_core.updates.domain import UpdateChannel


class UpdateResultDto(BaseDto):
    from_version: str
    to_version: str
    started_at: datetime = Field(default_factory=now_utc)
    channel: str = UpdateChannel.STABLE
    result: str

    @field_validator("channel")
    @classmethod
    def _channel_known(cls, value: str) -> str:
        return UpdateChannel.validate(value)

    @field_validator("result")
    @classmethod
    def _result_known(cls, value: str) -> str:
        from trace_core.updates.domain import UpdateResult

        if value not in (UpdateResult.SUCCESS, UpdateResult.FAILED, UpdateResult.ROLLED_BACK):
            raise ValueError(f"unknown result {value!r}")
        return value

    @field_validator("failure_stage")
    @classmethod
    def _stage_known(cls, value: str | None) -> str | None:
        if value is None:
            return None
        from trace_core.updates.domain import UpdateFailureStage, UpdateState

        allowed = set(UpdateFailureStage)
        states = {str(s).lower() for s in UpdateState}
        if value not in allowed and value.lower() not in states:
            raise ValueError(f"unknown failure_stage {value!r}")
        return value

    artifact_sha256: str | None = None
    signing_key_id: str | None = None
    failure_reason: str | None = None
    failure_stage: str | None = None
    migration_range: str | None = None
    health_check_result: str | None = None
    backup_path: str | None = None
    override_reason: str | None = None
    restart_required: bool = False
    rollback: bool = False
    transaction_id: str | None = Field(default=None, max_length=36)
    release_id: str | None = None
