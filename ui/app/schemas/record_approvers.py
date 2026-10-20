# Pydantic shapes for the record-level approver assignment + change-approval API.
from datetime import datetime

from pydantic import BaseModel, Field


class RecordApproverUserOut(BaseModel):
    id: int
    username: str
    display_name: str
    email: str


class RecordApproverOut(BaseModel):
    zone_id: int
    fqdn: str
    approvers: list[RecordApproverUserOut]
    pending_change_id: int | None = None


class ProposeRecordApproversIn(BaseModel):
    fqdn: str = Field(max_length=512)
    user_ids: list[int] = Field(min_length=0, max_length=20)
    comment: str | None = Field(default=None, max_length=1000)


class RecordApproverChangeOut(BaseModel):
    id: int
    zone_id: int
    zone_name: str
    fqdn: str
    proposed_by: str
    proposed_users: list[RecordApproverUserOut]
    current_users: list[RecordApproverUserOut]
    status: str
    comment: str | None
    created_at: datetime


class RecordApproverChangeActionIn(BaseModel):
    reason: str | None = Field(default=None, max_length=1000)
