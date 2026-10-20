from datetime import datetime
from uuid import uuid4

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Index, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from shared.database.base import Base
from shared.models.mixins import TimestampMixin, utcnow

WORKFLOW_OUTBOX_STATUSES = (
    "PENDING",
    "PROCESSING",
    "RETRY_PENDING",
    "COMPLETED",
    "FAILED",
    "NEEDS_RECONCILIATION",
    "CANCELLED",
)

WORKFLOW_ATTEMPT_STATUSES = ("RUNNING", "SUCCEEDED", "FAILED", "AMBIGUOUS", "ABANDONED")


class WorkflowOutbox(TimestampMixin, Base):
    __tablename__ = "workflow_outbox"
    __table_args__ = (
        CheckConstraint(
            f"status IN {WORKFLOW_OUTBOX_STATUSES}",
            name="ck_workflow_outbox_status",
        ),
        UniqueConstraint("request_item_id", name="uq_workflow_outbox_request_item"),
        UniqueConstraint("idempotency_key", name="uq_workflow_outbox_idempotency_key"),
        Index("ix_workflow_outbox_ready", "status", "available_at", "id"),
        Index("ix_workflow_outbox_lease", "status", "lease_expires_at"),
        Index("ix_workflow_outbox_conflict", "conflict_key", "name_conflict_key", "status"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    event_id: Mapped[str] = mapped_column(String(36), nullable=False, unique=True, default=lambda: str(uuid4()))
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(255), nullable=False)
    request_id: Mapped[int] = mapped_column(ForeignKey("dns_requests.id", ondelete="CASCADE"), nullable=False)
    request_item_id: Mapped[int] = mapped_column(
        ForeignKey("dns_request_items.id", ondelete="CASCADE"), nullable=False
    )
    conflict_key: Mapped[str] = mapped_column(String(700), nullable=False)
    name_conflict_key: Mapped[str] = mapped_column(String(64), nullable=False)
    zone_conflict_key: Mapped[str] = mapped_column(String(64), nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="PENDING")
    attempt_count: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    lease_owner: Mapped[str | None] = mapped_column(String(255), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    attempt_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    fencing_token: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)


class WorkflowAttempt(Base):
    __tablename__ = "workflow_attempts"
    __table_args__ = (
        CheckConstraint(
            f"status IN {WORKFLOW_ATTEMPT_STATUSES}",
            name="ck_workflow_attempts_status",
        ),
        Index("ix_workflow_attempts_outbox_id", "outbox_id", "started_at"),
    )

    attempt_id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    outbox_id: Mapped[int] = mapped_column(
        ForeignKey("workflow_outbox.id", ondelete="CASCADE"), nullable=False
    )
    owner: Mapped[str] = mapped_column(String(255), nullable=False)
    fencing_token: Mapped[int] = mapped_column(BigInteger, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="RUNNING")
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    heartbeat_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    lease_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    provider_result: Mapped[dict | None] = mapped_column(JSONB, nullable=True)


class WorkflowConflictLock(Base):
    __tablename__ = "workflow_conflict_locks"
    __table_args__ = (Index("ix_workflow_conflict_locks_outbox_id", "outbox_id"),)

    lock_key: Mapped[str] = mapped_column(String(700), primary_key=True)
    outbox_id: Mapped[int] = mapped_column(
        ForeignKey("workflow_outbox.id", ondelete="CASCADE"), nullable=False
    )
    attempt_id: Mapped[str] = mapped_column(String(36), nullable=False)
    owner: Mapped[str] = mapped_column(String(255), nullable=False)
    fencing_token: Mapped[int] = mapped_column(BigInteger, nullable=False)
    lease_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    acquired_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)