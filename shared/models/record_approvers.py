# Record-level approver assignment (who must approve changes to one specific
# record name) and the change-approval workflow for modifying that assignment.
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from shared.database.base import Base
from shared.models.mixins import TimestampMixin

RECORD_APPROVER_CHANGE_STATUSES = ("PENDING", "APPROVED", "REJECTED", "CANCELLED")


class RecordApprover(TimestampMixin, Base):
    """A RECORD_APPROVER-role user assigned to approve changes to one exact
    record name (zone_id, fqdn) — mirrors ZoneAdmin's shape one tier down."""

    __tablename__ = "record_approvers"
    __table_args__ = (
        UniqueConstraint("zone_id", "fqdn", "user_id", name="uq_record_approvers_zone_fqdn_user"),
        Index("ix_record_approvers_zone_fqdn", "zone_id", "fqdn"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    zone_id: Mapped[int] = mapped_column(ForeignKey("dns_zones.id", ondelete="CASCADE"), nullable=False)
    fqdn: Mapped[str] = mapped_column(String(512), nullable=False)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)


class RecordApproverChangeRequest(TimestampMixin, Base):
    """A proposed change to a record's approver list — requires sign-off from
    a CURRENT approver of that record (if any exist), or a CloudOps override."""

    __tablename__ = "record_approver_change_requests"
    __table_args__ = (
        CheckConstraint(
            f"status IN {RECORD_APPROVER_CHANGE_STATUSES}", name="ck_record_approver_change_requests_status"
        ),
        Index("ix_record_approver_change_requests_zone_fqdn", "zone_id", "fqdn"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    zone_id: Mapped[int] = mapped_column(ForeignKey("dns_zones.id", ondelete="CASCADE"), nullable=False)
    fqdn: Mapped[str] = mapped_column(String(512), nullable=False)
    proposed_by_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    proposed_user_ids: Mapped[list] = mapped_column(JSONB, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="PENDING")
    decided_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    is_override: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    comment: Mapped[str | None] = mapped_column(Text, nullable=True)
