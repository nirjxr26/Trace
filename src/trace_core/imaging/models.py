import uuid
from datetime import datetime

from sqlalchemy import BigInteger, Index, String
from sqlalchemy.orm import Mapped, mapped_column

from trace_core.cases.domain import MAX_CASE_NUMBER
from trace_core.core.clock import now_utc
from trace_core.core.database.base import Base, UTCDateTime
from trace_core.core.domain import MAX_ACTOR
from trace_core.devices.domain import MAX_DEVICE_STRING, MAX_ENUM_VALUE, MAX_NODE_LENGTH
from trace_core.imaging.domain import SHA256_HEX_LENGTH, BlockerMode, ImagingState

MAX_SHA256_HEX = SHA256_HEX_LENGTH
MAX_RELPATH = 1024


class ImagingOperationModel(Base):
    __tablename__ = "imaging_operations"
    __table_args__ = (
        Index("ix_imaging_operations_case_id", "case_id"),
        Index("ix_imaging_operations_case_number", "case_number"),
        Index("ix_imaging_operations_state", "state"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    case_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    case_number: Mapped[str] = mapped_column(String(MAX_CASE_NUMBER), nullable=False)
    state: Mapped[str] = mapped_column(String(MAX_ENUM_VALUE), default=ImagingState.PREPARING.value, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=now_utc, nullable=False)
    created_by: Mapped[str] = mapped_column(String(MAX_ACTOR), nullable=False)
    updated_at: Mapped[datetime | None] = mapped_column(UTCDateTime, default=now_utc, onupdate=now_utc, nullable=True)
    source_node: Mapped[str | None] = mapped_column(String(MAX_NODE_LENGTH), nullable=True)
    source_kind: Mapped[str | None] = mapped_column(String(16), nullable=True)
    source_serial: Mapped[str | None] = mapped_column(String(MAX_DEVICE_STRING), nullable=True)
    source_model: Mapped[str | None] = mapped_column(String(MAX_DEVICE_STRING), nullable=True)
    source_size_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    source_protection: Mapped[str | None] = mapped_column(String(16), nullable=True)
    source_adapter: Mapped[str | None] = mapped_column(String(64), nullable=True)
    source_inspected_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    expected_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    copied_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    acquisition_sha256: Mapped[str | None] = mapped_column(String(MAX_SHA256_HEX), nullable=True)
    readback_sha256: Mapped[str | None] = mapped_column(String(MAX_SHA256_HEX), nullable=True)
    image_relpath: Mapped[str | None] = mapped_column(String(MAX_RELPATH), nullable=True)
    manifest_relpath: Mapped[str | None] = mapped_column(String(MAX_RELPATH), nullable=True)
    failure_category: Mapped[str | None] = mapped_column(String(64), nullable=True)
    blocker_mode: Mapped[str] = mapped_column(String(16), default=BlockerMode.NONE.value, nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
