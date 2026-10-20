# Pydantic request/response shapes for ui/app/routes/admin.py.
from datetime import datetime

from pydantic import BaseModel, Field


class ZoneAdminUserOut(BaseModel):
    id: int
    username: str
    display_name: str


class ZoneAdminAssignmentOut(BaseModel):
    id: int
    zone_id: int
    zone_name: str
    user_id: int
    username: str
    display_name: str


class ZoneAdminAssignmentIn(BaseModel):
    zone_id: int
    user_id: int


class ZoneSettingsOut(BaseModel):
    id: int
    zone_name: str
    is_active: bool
    requires_approval: bool
    last_synced_at: datetime | None
    micetro_status: str
    missing_since: datetime | None


class ZoneSettingsUpdateIn(BaseModel):
    is_active: bool | None = None
    requires_approval: bool | None = None


class PolicyRuleOut(BaseModel):
    id: int
    rule_type: str
    config: dict
    is_active: bool


class PolicyOut(BaseModel):
    id: int
    name: str
    description: str | None
    is_active: bool
    rules: list[PolicyRuleOut]


class PolicyCreateIn(BaseModel):
    name: str = Field(max_length=255)
    description: str | None = Field(default=None, max_length=1000)


class PolicyUpdateIn(BaseModel):
    name: str | None = Field(default=None, max_length=255)
    description: str | None = Field(default=None, max_length=1000)
    is_active: bool | None = None


class PolicyRuleCreateIn(BaseModel):
    rule_type: str = Field(max_length=100)
    config: dict = Field(default_factory=dict)
    is_active: bool = True


class PolicyRuleUpdateIn(BaseModel):
    config: dict | None = None
    is_active: bool | None = None


class RateLimitOut(BaseModel):
    value: int


class RateLimitUpdateIn(BaseModel):
    value: int = Field(ge=1, le=100)


class WorkflowSettingsOut(BaseModel):
    global_serialization_enabled: bool


class WorkflowSettingsUpdateIn(BaseModel):
    global_serialization_enabled: bool


class SchedulingSettingsOut(BaseModel):
    approval_reminder_interval_hours: int
    # Not enforced yet (deliberately deferred) — stored now so it's ready to
    # wire up later without another schema/UI change.
    approval_auto_expire_hours: int | None


class SchedulingSettingsUpdateIn(BaseModel):
    approval_reminder_interval_hours: int = Field(ge=1, le=168)
    approval_auto_expire_hours: int | None = Field(default=None, ge=1, le=720)


class AuditLogOut(BaseModel):
    id: int
    created_at: datetime
    action: str
    entity_type: str
    entity_id: str | None
    request_id: int | None
    request_reference: str | None
    user_id: int | None
    username: str | None
    display_name: str | None
    old_value: dict | None
    new_value: dict | None
    extra: dict | None


class AuditLogPageOut(BaseModel):
    items: list[AuditLogOut]
    total: int


class AdminRequestOut(BaseModel):
    id: int
    reference: str
    zone_id: int
    zone_name: str
    requestor: str
    status: str
    justification: str | None
    failure_reason: str | None
    created_at: datetime
    item_count: int


class AdminRequestPageOut(BaseModel):
    items: list[AdminRequestOut]
    total: int


class ReconciliationItemOut(BaseModel):
    item_id: int
    request_id: int
    request_reference: str
    zone_name: str
    action: str
    record_type: str
    fqdn: str
    ttl: int | None
    requested_value: dict | None
    expected_value: str | None
    live_value: str | None
    # One of MATCHES_EXPECTED / CHANGED / NOT_FOUND / LOOKUP_FAILED
    live_status: str
    error_message: str | None
    created_at: datetime


class ReconciliationAbortIn(BaseModel):
    reason: str = Field(max_length=1000)
