# Pydantic request/response shapes for ui/app/routes/approvals.py.
from pydantic import BaseModel, Field


class ApprovalListItemOut(BaseModel):
    approval_request_id: int
    request_id: int
    request_reference: str
    zone_id: int
    zone_name: str
    requestor: str
    justification: str | None
    created_at: str


class ApprovalActionIn(BaseModel):
    reason: str | None = Field(default=None, max_length=1000)


class ApprovalHistoryItemOut(BaseModel):
    approval_request_id: int
    request_id: int
    request_reference: str
    zone_id: int
    zone_name: str
    requestor: str
    justification: str | None
    created_at: str
    status: str
    decided_by: str | None
    decided_at: str | None
    reason: str | None
