# CLOUDOPS_ADMIN-only management API: zone admin assignments, zone settings,
# policies/rules, rate limit, and the audit log viewer.
import logging
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from shared.auth.fastapi_deps import CurrentUser, require_roles
from shared.database.session import get_session
from shared.models.auth import ROLE_ZONE_ADMIN, Role, User, UserRole
from shared.models.execution import AuditLog
from shared.models.policies import DnsPolicy, PolicyRule
from shared.models.requests import DnsRequest
from shared.models.system import SystemConfig
from shared.models.zones import DnsZone, ZoneAdmin
from shared.policy.rate_limit import DEFAULT_RATE_LIMIT, RATE_LIMIT_CONFIG_KEY
from shared.validation.registry import SUPPORTED_RECORD_TYPES

from ui.app.schemas.admin import (
    AuditLogOut,
    AuditLogPageOut,
    PolicyCreateIn,
    PolicyOut,
    PolicyRuleCreateIn,
    PolicyRuleOut,
    PolicyRuleUpdateIn,
    PolicyUpdateIn,
    RateLimitOut,
    RateLimitUpdateIn,
    WorkflowSettingsOut,
    WorkflowSettingsUpdateIn,
    ZoneAdminAssignmentIn,
    ZoneAdminAssignmentOut,
    ZoneAdminUserOut,
    ZoneSettingsOut,
    ZoneSettingsUpdateIn,
)

RESTRICTED_RECORD_TYPE_ACTIONS = ("REJECT", "REQUIRE_APPROVAL")

logger = logging.getLogger("admin_api")

router = APIRouter(prefix="/api/admin", tags=["admin"])


@router.get("/zone-admin-users", response_model=list[ZoneAdminUserOut])
def list_zone_admin_users(
    db: Session = Depends(get_session),
    _user: CurrentUser = Depends(require_roles("CLOUDOPS_ADMIN")),
):
    """Users eligible to be assigned as zone admins (holders of ZONE_ADMIN)."""
    rows = db.execute(
        select(User)
        .join(UserRole, UserRole.user_id == User.id)
        .join(Role, Role.id == UserRole.role_id)
        .where(Role.name == ROLE_ZONE_ADMIN, User.is_active.is_(True))
        .order_by(User.username)
    ).scalars().all()
    return [ZoneAdminUserOut(id=u.id, username=u.username, display_name=u.display_name) for u in rows]


@router.get("/zone-admins", response_model=list[ZoneAdminAssignmentOut])
def list_zone_admins(
    search: str = Query("", min_length=0, max_length=255),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_session),
    _user: CurrentUser = Depends(require_roles("CLOUDOPS_ADMIN")),
):
    query = (
        select(ZoneAdmin, DnsZone.zone_name, User.username, User.display_name)
        .join(DnsZone, DnsZone.id == ZoneAdmin.zone_id)
        .join(User, User.id == ZoneAdmin.user_id)
    )
    if search:
        query = query.where(DnsZone.zone_name.ilike(f"%{search}%") | User.username.ilike(f"%{search}%"))
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    rows = db.execute(
        query.order_by(DnsZone.zone_name, User.username).offset((page - 1) * page_size).limit(page_size)
    ).all()
    items = [
        ZoneAdminAssignmentOut(
            id=za.id, zone_id=za.zone_id, zone_name=zone_name, user_id=za.user_id,
            username=username, display_name=display_name,
        )
        for za, zone_name, username, display_name in rows
    ]
    return items


@router.post("/zone-admins", response_model=ZoneAdminAssignmentOut, status_code=status.HTTP_201_CREATED)
def assign_zone_admin(
    body: ZoneAdminAssignmentIn,
    db: Session = Depends(get_session),
    user: CurrentUser = Depends(require_roles("CLOUDOPS_ADMIN")),
):
    zone = db.get(DnsZone, body.zone_id)
    if zone is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Zone not found")

    target_user = db.get(User, body.user_id)
    if target_user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")
    has_zone_admin_role = db.execute(
        select(UserRole.id)
        .join(Role, Role.id == UserRole.role_id)
        .where(UserRole.user_id == target_user.id, Role.name == ROLE_ZONE_ADMIN)
    ).first()
    if has_zone_admin_role is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "User does not hold the ZONE_ADMIN role")

    assignment = ZoneAdmin(zone_id=body.zone_id, user_id=body.user_id)
    db.add(assignment)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "User is already an admin for this zone")
    db.refresh(assignment)
    db.add(
        AuditLog(
            user_id=user.user_id,
            action="ASSIGN_ZONE_ADMIN",
            entity_type="zone_admin",
            entity_id=str(assignment.id),
            new_value={"zone_id": body.zone_id, "user_id": body.user_id},
        )
    )
    db.commit()
    logger.info(
        "zone=%s assigned to user=%s by cloudops_admin=%s", body.zone_id, body.user_id, user.user_id
    )
    return ZoneAdminAssignmentOut(
        id=assignment.id, zone_id=zone.id, zone_name=zone.zone_name,
        user_id=target_user.id, username=target_user.username, display_name=target_user.display_name,
    )


@router.delete("/zone-admins/{assignment_id}", status_code=status.HTTP_204_NO_CONTENT)
def unassign_zone_admin(
    assignment_id: int,
    db: Session = Depends(get_session),
    user: CurrentUser = Depends(require_roles("CLOUDOPS_ADMIN")),
):
    assignment = db.get(ZoneAdmin, assignment_id)
    if assignment is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Assignment not found")
    zone_id, assigned_user_id = assignment.zone_id, assignment.user_id
    db.delete(assignment)
    db.add(
        AuditLog(
            user_id=user.user_id,
            action="UNASSIGN_ZONE_ADMIN",
            entity_type="zone_admin",
            entity_id=str(assignment_id),
            old_value={"zone_id": zone_id, "user_id": assigned_user_id},
        )
    )
    db.commit()
    logger.info(
        "zone admin assignment=%s (zone=%s, user=%s) removed by cloudops_admin=%s",
        assignment_id, zone_id, assigned_user_id, user.user_id,
    )


# ---- Zone settings (blacklist / approval requirement) ----

@router.get("/zones", response_model=list[ZoneSettingsOut])
def list_zone_settings(
    search: str = Query("", min_length=0, max_length=255),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_session),
    _user: CurrentUser = Depends(require_roles("CLOUDOPS_ADMIN")),
):
    """Unlike the requestor-facing /api/zones, this includes inactive
    (blacklisted) zones too, so CLOUDOPS_ADMIN can see and re-enable them."""
    query = select(DnsZone)
    if search:
        query = query.where(DnsZone.zone_name.ilike(f"%{search}%"))
    rows = db.execute(
        query.order_by(DnsZone.zone_name).offset((page - 1) * page_size).limit(page_size)
    ).scalars().all()
    return [
        ZoneSettingsOut(
            id=z.id, zone_name=z.zone_name, is_active=z.is_active,
            requires_approval=z.requires_approval, last_synced_at=z.last_synced_at,
        )
        for z in rows
    ]


@router.patch("/zones/{zone_id}", response_model=ZoneSettingsOut)
def update_zone_settings(
    zone_id: int,
    body: ZoneSettingsUpdateIn,
    db: Session = Depends(get_session),
    user: CurrentUser = Depends(require_roles("CLOUDOPS_ADMIN")),
):
    zone = db.get(DnsZone, zone_id)
    if zone is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Zone not found")
    old_value = {"is_active": zone.is_active, "requires_approval": zone.requires_approval}
    if body.is_active is not None:
        zone.is_active = body.is_active
    if body.requires_approval is not None:
        zone.requires_approval = body.requires_approval
    db.add(
        AuditLog(
            user_id=user.user_id,
            action="UPDATE_ZONE_SETTINGS",
            entity_type="dns_zone",
            entity_id=str(zone.id),
            old_value=old_value,
            new_value={"is_active": zone.is_active, "requires_approval": zone.requires_approval},
        )
    )
    db.commit()
    db.refresh(zone)
    logger.info(
        "zone=%s settings updated (is_active=%s, requires_approval=%s) by cloudops_admin=%s",
        zone.id, zone.is_active, zone.requires_approval, user.user_id,
    )
    return ZoneSettingsOut(
        id=zone.id, zone_name=zone.zone_name, is_active=zone.is_active,
        requires_approval=zone.requires_approval, last_synced_at=zone.last_synced_at,
    )


# ---- Policy management ----

def _validate_rule_config(rule_type: str, config: dict) -> None:
    if rule_type != "restricted_record_type":
        return
    record_types = config.get("record_types", [])
    if not isinstance(record_types, list) or any(t not in SUPPORTED_RECORD_TYPES for t in record_types):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"config.record_types must be a list drawn from {SUPPORTED_RECORD_TYPES}",
        )
    action = config.get("action", "REQUIRE_APPROVAL")
    if action not in RESTRICTED_RECORD_TYPE_ACTIONS:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"config.action must be one of {RESTRICTED_RECORD_TYPE_ACTIONS}",
        )


def _policy_out(policy: DnsPolicy) -> PolicyOut:
    return PolicyOut(
        id=policy.id, name=policy.name, description=policy.description, is_active=policy.is_active,
        rules=[
            PolicyRuleOut(id=r.id, rule_type=r.rule_type, config=r.config, is_active=r.is_active)
            for r in policy.rules
        ],
    )


@router.get("/policies", response_model=list[PolicyOut])
def list_policies(
    db: Session = Depends(get_session),
    _user: CurrentUser = Depends(require_roles("CLOUDOPS_ADMIN")),
):
    policies = db.execute(select(DnsPolicy).order_by(DnsPolicy.name)).scalars().all()
    return [_policy_out(p) for p in policies]


@router.post("/policies", response_model=PolicyOut, status_code=status.HTTP_201_CREATED)
def create_policy(
    body: PolicyCreateIn,
    db: Session = Depends(get_session),
    user: CurrentUser = Depends(require_roles("CLOUDOPS_ADMIN")),
):
    policy = DnsPolicy(name=body.name, description=body.description, is_active=True)
    db.add(policy)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "A policy with this name already exists")
    db.refresh(policy)
    db.add(
        AuditLog(
            user_id=user.user_id,
            action="CREATE_POLICY",
            entity_type="dns_policy",
            entity_id=str(policy.id),
            new_value={"name": policy.name, "description": policy.description},
        )
    )
    db.commit()
    logger.info("policy=%s created by cloudops_admin=%s", policy.id, user.user_id)
    return _policy_out(policy)


@router.patch("/policies/{policy_id}", response_model=PolicyOut)
def update_policy(
    policy_id: int,
    body: PolicyUpdateIn,
    db: Session = Depends(get_session),
    user: CurrentUser = Depends(require_roles("CLOUDOPS_ADMIN")),
):
    policy = db.get(DnsPolicy, policy_id)
    if policy is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Policy not found")
    old_value = {"name": policy.name, "description": policy.description, "is_active": policy.is_active}
    if body.name is not None:
        policy.name = body.name
    if body.description is not None:
        policy.description = body.description
    if body.is_active is not None:
        policy.is_active = body.is_active
    db.add(
        AuditLog(
            user_id=user.user_id,
            action="UPDATE_POLICY",
            entity_type="dns_policy",
            entity_id=str(policy.id),
            old_value=old_value,
            new_value={"name": policy.name, "description": policy.description, "is_active": policy.is_active},
        )
    )
    db.commit()
    db.refresh(policy)
    logger.info("policy=%s updated by cloudops_admin=%s", policy.id, user.user_id)
    return _policy_out(policy)


@router.post("/policies/{policy_id}/rules", response_model=PolicyOut, status_code=status.HTTP_201_CREATED)
def add_policy_rule(
    policy_id: int,
    body: PolicyRuleCreateIn,
    db: Session = Depends(get_session),
    user: CurrentUser = Depends(require_roles("CLOUDOPS_ADMIN")),
):
    policy = db.get(DnsPolicy, policy_id)
    if policy is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Policy not found")
    _validate_rule_config(body.rule_type, body.config)
    rule = PolicyRule(
        policy_id=policy.id, rule_type=body.rule_type, config=body.config, is_active=body.is_active
    )
    db.add(rule)
    db.commit()
    db.refresh(policy)
    db.add(
        AuditLog(
            user_id=user.user_id,
            action="ADD_POLICY_RULE",
            entity_type="policy_rule",
            entity_id=str(rule.id),
            new_value={"policy_id": policy.id, "rule_type": rule.rule_type, "config": rule.config},
        )
    )
    db.commit()
    logger.info("policy=%s rule added by cloudops_admin=%s", policy.id, user.user_id)
    return _policy_out(policy)


@router.patch("/policies/rules/{rule_id}", response_model=PolicyOut)
def update_policy_rule(
    rule_id: int,
    body: PolicyRuleUpdateIn,
    db: Session = Depends(get_session),
    user: CurrentUser = Depends(require_roles("CLOUDOPS_ADMIN")),
):
    rule = db.get(PolicyRule, rule_id)
    if rule is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Policy rule not found")
    old_value = {"config": rule.config, "is_active": rule.is_active}
    if body.config is not None:
        _validate_rule_config(rule.rule_type, body.config)
        rule.config = body.config
    if body.is_active is not None:
        rule.is_active = body.is_active
    db.add(
        AuditLog(
            user_id=user.user_id,
            action="UPDATE_POLICY_RULE",
            entity_type="policy_rule",
            entity_id=str(rule.id),
            old_value=old_value,
            new_value={"config": rule.config, "is_active": rule.is_active},
        )
    )
    db.commit()
    policy = db.get(DnsPolicy, rule.policy_id)
    logger.info("policy_rule=%s updated by cloudops_admin=%s", rule.id, user.user_id)
    return _policy_out(policy)


@router.delete("/policies/rules/{rule_id}", response_model=PolicyOut)
def delete_policy_rule(
    rule_id: int,
    db: Session = Depends(get_session),
    user: CurrentUser = Depends(require_roles("CLOUDOPS_ADMIN")),
):
    rule = db.get(PolicyRule, rule_id)
    if rule is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Policy rule not found")
    policy_id = rule.policy_id
    old_value = {"rule_type": rule.rule_type, "config": rule.config, "is_active": rule.is_active}
    db.delete(rule)
    db.add(
        AuditLog(
            user_id=user.user_id,
            action="DELETE_POLICY_RULE",
            entity_type="policy_rule",
            entity_id=str(rule_id),
            old_value=old_value,
        )
    )
    db.commit()
    policy = db.get(DnsPolicy, policy_id)
    logger.info("policy_rule=%s deleted by cloudops_admin=%s", rule_id, user.user_id)
    return _policy_out(policy)


# ---- Rate limit config ----

@router.get("/rate-limit", response_model=RateLimitOut)
def get_rate_limit_setting(
    db: Session = Depends(get_session),
    _user: CurrentUser = Depends(require_roles("CLOUDOPS_ADMIN")),
):
    row = db.get(SystemConfig, RATE_LIMIT_CONFIG_KEY)
    value = DEFAULT_RATE_LIMIT
    if row is not None:
        try:
            value = int(row.value)
        except (TypeError, ValueError):
            value = DEFAULT_RATE_LIMIT
    return RateLimitOut(value=value)


@router.put("/rate-limit", response_model=RateLimitOut)
def set_rate_limit_setting(
    body: RateLimitUpdateIn,
    db: Session = Depends(get_session),
    user: CurrentUser = Depends(require_roles("CLOUDOPS_ADMIN")),
):
    row = db.get(SystemConfig, RATE_LIMIT_CONFIG_KEY)
    old_value = int(row.value) if row and row.value.isdigit() else DEFAULT_RATE_LIMIT
    if row is None:
        row = SystemConfig(
            key=RATE_LIMIT_CONFIG_KEY,
            value=str(body.value),
            description="Max DNS requests a REQUESTOR (not ZONE_ADMIN/CLOUDOPS_ADMIN) may submit per 24h.",
        )
        db.add(row)
    else:
        row.value = str(body.value)
    db.add(
        AuditLog(
            user_id=user.user_id,
            action="UPDATE_RATE_LIMIT",
            entity_type="system_config",
            entity_id=RATE_LIMIT_CONFIG_KEY,
            old_value={"value": old_value},
            new_value={"value": body.value},
        )
    )
    db.commit()
    logger.info("rate limit set to %s by cloudops_admin=%s", body.value, user.user_id)
    return RateLimitOut(value=body.value)


# ---- Workflow concurrency config ----

GLOBAL_SERIALIZATION_CONFIG_KEY = "dns_global_serialization_enabled"


@router.get("/workflow-settings", response_model=WorkflowSettingsOut)
def get_workflow_settings(
    db: Session = Depends(get_session),
    _user: CurrentUser = Depends(require_roles("CLOUDOPS_ADMIN")),
):
    row = db.get(SystemConfig, GLOBAL_SERIALIZATION_CONFIG_KEY)
    return WorkflowSettingsOut(global_serialization_enabled=row is not None and row.value.lower() == "true")


@router.put("/workflow-settings", response_model=WorkflowSettingsOut)
def set_workflow_settings(
    body: WorkflowSettingsUpdateIn,
    db: Session = Depends(get_session),
    user: CurrentUser = Depends(require_roles("CLOUDOPS_ADMIN")),
):
    row = db.get(SystemConfig, GLOBAL_SERIALIZATION_CONFIG_KEY)
    old_value = row is not None and row.value.lower() == "true"
    if row is None:
        row = SystemConfig(
            key=GLOBAL_SERIALIZATION_CONFIG_KEY,
            value=str(body.global_serialization_enabled).lower(),
            description=(
                "When true, only one DNS operation may execute globally. When false, "
                "operations on different DNS record sets may execute concurrently."
            ),
        )
        db.add(row)
    else:
        row.value = str(body.global_serialization_enabled).lower()
    db.add(
        AuditLog(
            user_id=user.user_id,
            action="UPDATE_WORKFLOW_SETTINGS",
            entity_type="system_config",
            entity_id=GLOBAL_SERIALIZATION_CONFIG_KEY,
            old_value={"global_serialization_enabled": old_value},
            new_value={"global_serialization_enabled": body.global_serialization_enabled},
        )
    )
    db.commit()
    logger.info(
        "workflow concurrency setting updated",
        extra={
            "actor_id": user.user_id,
            "action": "workflow.global_serialization.updated",
            "state": "ENABLED" if body.global_serialization_enabled else "DISABLED",
        },
    )
    return WorkflowSettingsOut(global_serialization_enabled=body.global_serialization_enabled)


# ---- Audit logs ----

@router.get("/audit-logs", response_model=AuditLogPageOut)
def list_audit_logs(
    action: str = Query("", max_length=100),
    entity_type: str = Query("", max_length=100),
    username: str = Query("", max_length=255),
    request_id: int | None = Query(None),
    date_from: datetime | None = Query(None),
    date_to: datetime | None = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_session),
    _user: CurrentUser = Depends(require_roles("CLOUDOPS_ADMIN")),
):
    """Read-only, append-only audit trail — who/when/what/why for sensitive actions."""
    query = (
        select(AuditLog, User.username, User.display_name, DnsRequest.public_reference)
        .outerjoin(User, User.id == AuditLog.user_id)
        .outerjoin(DnsRequest, DnsRequest.id == AuditLog.request_id)
    )
    if action:
        query = query.where(AuditLog.action.ilike(f"%{action}%"))
    if entity_type:
        query = query.where(AuditLog.entity_type.ilike(f"%{entity_type}%"))
    if username:
        query = query.where(User.username.ilike(f"%{username}%"))
    if request_id is not None:
        query = query.where(AuditLog.request_id == request_id)
    if date_from is not None:
        query = query.where(AuditLog.created_at >= date_from)
    if date_to is not None:
        query = query.where(AuditLog.created_at <= date_to)

    total = db.scalar(select(func.count()).select_from(query.subquery()))
    rows = db.execute(
        query.order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    ).all()
    items = [
        AuditLogOut(
            id=log.id, created_at=log.created_at, action=log.action, entity_type=log.entity_type,
            entity_id=log.entity_id, request_id=log.request_id, request_reference=request_reference,
            user_id=log.user_id,
            username=username_, display_name=display_name_,
            old_value=log.old_value, new_value=log.new_value, extra=log.extra,
        )
        for log, username_, display_name_, request_reference in rows
    ]
    return AuditLogPageOut(items=items, total=total or 0)
