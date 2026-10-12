import logging

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from shared.auth.fastapi_deps import CurrentUser, require_roles
from shared.database.session import get_session
from shared.models.auth import ROLE_ZONE_ADMIN, Role, User, UserRole
from shared.models.policies import DnsPolicy, PolicyRule
from shared.models.system import SystemConfig
from shared.models.zones import DnsZone, ZoneAdmin
from shared.policy.rate_limit import DEFAULT_RATE_LIMIT, RATE_LIMIT_CONFIG_KEY
from shared.validation.registry import SUPPORTED_RECORD_TYPES

from ui.app.schemas.admin import (
    PolicyCreateIn,
    PolicyOut,
    PolicyRuleCreateIn,
    PolicyRuleOut,
    PolicyRuleUpdateIn,
    PolicyUpdateIn,
    RateLimitOut,
    RateLimitUpdateIn,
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
    db.delete(assignment)
    db.commit()
    logger.info(
        "zone admin assignment=%s (zone=%s, user=%s) removed by cloudops_admin=%s",
        assignment_id, assignment.zone_id, assignment.user_id, user.user_id,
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
    if body.is_active is not None:
        zone.is_active = body.is_active
    if body.requires_approval is not None:
        zone.requires_approval = body.requires_approval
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
    if body.name is not None:
        policy.name = body.name
    if body.description is not None:
        policy.description = body.description
    if body.is_active is not None:
        policy.is_active = body.is_active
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
    if body.config is not None:
        _validate_rule_config(rule.rule_type, body.config)
        rule.config = body.config
    if body.is_active is not None:
        rule.is_active = body.is_active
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
    db.delete(rule)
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
    if row is None:
        row = SystemConfig(
            key=RATE_LIMIT_CONFIG_KEY,
            value=str(body.value),
            description="Max DNS requests a REQUESTOR (not ZONE_ADMIN/CLOUDOPS_ADMIN) may submit per 24h.",
        )
        db.add(row)
    else:
        row.value = str(body.value)
    db.commit()
    logger.info("rate limit set to %s by cloudops_admin=%s", body.value, user.user_id)
    return RateLimitOut(value=body.value)
