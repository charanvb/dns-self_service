# ApprovalRequest tracks the single approval decision needed for a DnsRequest
# that requires one; ApprovalAction is the immutable log of who approved/rejected.
from datetime import datetime

from sqlalchemy import BigInteger, Boolean, CheckConstraint, DateTime, ForeignKey, Index, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from shared.database.base import Base
from shared.models.mixins import TimestampMixin, utcnow

APPROVAL_REQUEST_STATUSES = ("PENDING", "APPROVED", "REJECTED", "CANCELLED")
APPROVAL_ACTION_TYPES = ("APPROVE", "REJECT")
# Which precedence tier decided this request needs approval — determines who's
# authoritative (record-type/pattern > record-name > zone). CLOUDOPS_ADMIN can
# always act regardless of gate_type (flagged via ApprovalAction.is_override).
APPROVAL_GATE_TYPES = ("ZONE", "RECORD", "RECORD_TYPE_OR_PATTERN")


class ApprovalRequest(TimestampMixin, Base):
    __tablename__ = "approval_requests"
    __table_args__ = (
        CheckConstraint(f"status IN {APPROVAL_REQUEST_STATUSES}", name="ck_approval_requests_status"),
        CheckConstraint(f"gate_type IN {APPROVAL_GATE_TYPES}", name="ck_approval_requests_gate_type"),
        Index("ix_approval_requests_request_id", "request_id"),
        Index("ix_approval_requests_zone_id", "zone_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    request_id: Mapped[int] = mapped_column(ForeignKey("dns_requests.id", ondelete="CASCADE"), nullable=False)
    zone_id: Mapped[int] = mapped_column(ForeignKey("dns_zones.id", ondelete="RESTRICT"), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="PENDING")
    gate_type: Mapped[str] = mapped_column(String(30), nullable=False, default="ZONE")
    last_reminded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    actions: Mapped[list["ApprovalAction"]] = relationship(
        back_populates="approval_request", cascade="all, delete-orphan"
    )


class ApprovalAction(Base):
    __tablename__ = "approval_actions"
    __table_args__ = (CheckConstraint(f"action IN {APPROVAL_ACTION_TYPES}", name="ck_approval_actions_action"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    approval_request_id: Mapped[int] = mapped_column(
        ForeignKey("approval_requests.id", ondelete="CASCADE"), nullable=False
    )
    approver_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    action: Mapped[str] = mapped_column(String(10), nullable=False)
    comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    # True when CLOUDOPS_ADMIN acted without being a member of the resolved
    # gate's approver set — i.e. a deliberate precedence override.
    is_override: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)

    approval_request: Mapped[ApprovalRequest] = relationship(back_populates="actions")
