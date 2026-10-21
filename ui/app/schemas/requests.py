from datetime import datetime

from pydantic import BaseModel, Field, field_validator

from shared.models.requests import DnsRequestItem

_MAX_VALUE_KEYS = 10
_MAX_VALUE_FIELD_LEN = 4096


class TimelineEventOut(BaseModel):
    timestamp: datetime
    label: str
    detail: str | None = None
    actor: str | None = None
    category: str


class RequestItemIn(BaseModel):
    action: str = Field(pattern="^(CREATE|MODIFY|DELETE)$")
    record_type: str = Field(max_length=20)
    fqdn: str = Field(max_length=255)
    ttl: int | None = Field(default=None, ge=0, le=2_147_483_647)
    value: dict = Field(default_factory=dict)
    # For MODIFY/DELETE: the Micetro record ref the user selected from the
    # live-fetched list — re-fetched live again at creation time, never
    # trusted from the browser, to guarantee no stale/discrepant data is used.
    # Strictly format-checked (matches Micetro's own ref shape, e.g.
    # "dnsRecords/16953") since this value gets concatenated into a Micetro
    # API URL path server-side — without this, a crafted value could attempt
    # path traversal against the Micetro API under our shared service account.
    source_record_ref: str | None = Field(default=None, max_length=255, pattern=r"^[A-Za-z]+/[0-9]+$")

    @field_validator("value")
    @classmethod
    def _bound_value_shape(cls, v: dict) -> dict:
        # Defense in depth ahead of the per-record-type validators and the
        # overall request body-size middleware — rejects absurdly large/odd
        # payloads as early as possible, cheaply.
        if len(v) > _MAX_VALUE_KEYS:
            raise ValueError(f"value has too many fields (max {_MAX_VALUE_KEYS})")
        for key, val in v.items():
            if len(str(key)) > 50:
                raise ValueError("value field name too long")
            if len(str(val)) > _MAX_VALUE_FIELD_LEN:
                raise ValueError(f"value field '{key}' exceeds {_MAX_VALUE_FIELD_LEN} characters")
        return v


class RequestItemOut(BaseModel):
    id: int
    action: str
    record_type: str
    fqdn: str
    ttl: int | None
    status: str
    error_message: str | None
    value: dict | None = None
    previous_value: str | None = None

    @classmethod
    def from_model(cls, item: DnsRequestItem) -> "RequestItemOut":
        return cls(
            id=item.id,
            action=item.action,
            record_type=item.record_type,
            fqdn=item.fqdn,
            ttl=item.ttl,
            status=item.status,
            error_message=item.error_message,
            value=item.new_value,
            previous_value=(item.expected_current_value or {}).get("value"),
        )


class CreateRequestIn(BaseModel):
    zone_id: int
    justification: str | None = Field(default=None, max_length=2000)
    items: list[RequestItemIn] = Field(min_length=1, max_length=50)


class RequestOut(BaseModel):
    id: int
    reference: str
    zone_id: int
    zone_name: str | None = None
    status: str
    justification: str | None
    created_at: datetime | None = None
    requested_by: str | None = None
    requested_by_email: str | None = None
    # Who/what decided the approval (if any) — "Auto-approved" when no human
    # gate applied, the deciding approver's display name otherwise.
    decided_by: str | None = None
    decided_at: datetime | None = None
    items: list[RequestItemOut]
    # Only populated on the creation response (not persisted) — explains why
    # the request landed in PENDING_APPROVAL / was rejected.
    policy_reasons: list[str] = Field(default_factory=list)
    approval_request_id: int | None = None
    approval_status: str | None = None
    # Why the request was rejected/cancelled/failed — shown prominently on
    # the detail page instead of being buried in the audit log.
    failure_reason: str | None = None
    # True only for the requestor, only while the request is still awaiting
    # approval — drives whether the "Cancel request" button is shown.
    can_cancel: bool = False
    # True only when the current viewer is in the resolved, highest-precedence
    # approver set for this request (or CLOUDOPS_ADMIN) — drives whether the
    # Approve/Reject buttons are shown, replacing a client-side role guess.
    can_decide: bool = False
    gate_type: str | None = None
