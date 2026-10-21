# Resolves which approval "gate" governs a request (record-type/name-pattern >
# record-name > zone) and who's authoritative vs. who's notified for visibility
# only — the precedence/notification half of the RBAC model; shared.policy.engine
# still owns the allowed/rejected verdict and per-item reasons.
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from shared.models.auth import Role, User, UserRole
from shared.models.record_approvers import RecordApprover
from shared.models.zones import DnsZone, ZoneAdmin
from shared.policy.engine import PolicyEngine, PolicyResult

GATE_RECORD_TYPE_OR_PATTERN = "RECORD_TYPE_OR_PATTERN"
GATE_RECORD = "RECORD"
GATE_ZONE = "ZONE"
_GATE_PRECEDENCE = (GATE_RECORD_TYPE_OR_PATTERN, GATE_RECORD, GATE_ZONE)


@dataclass
class GateResolution:
    policy_result: PolicyResult
    requires_approval: bool = False
    gate_type: str = GATE_ZONE
    # Users who can actually approve/reject (plus CLOUDOPS_ADMIN, always).
    authoritative_user_ids: set[int] = field(default_factory=set)
    # Everyone notified for visibility — superset of authoritative_user_ids.
    notify_user_ids: set[int] = field(default_factory=set)


def _users_with_role(session: Session, role_name: str) -> set[int]:
    rows = session.execute(
        select(User.id)
        .join(UserRole, UserRole.user_id == User.id)
        .join(Role, Role.id == UserRole.role_id)
        .where(Role.name == role_name, User.is_active.is_(True))
    ).all()
    return {row[0] for row in rows}


def _zone_admin_ids(session: Session, zone_id: int) -> set[int]:
    rows = session.execute(select(ZoneAdmin.user_id).where(ZoneAdmin.zone_id == zone_id)).all()
    return {row[0] for row in rows}


def _record_approver_ids(session: Session, zone_id: int, fqdn: str) -> set[int]:
    fqdn_norm = fqdn.strip().rstrip(".").lower()
    rows = session.execute(
        select(RecordApprover.user_id).where(RecordApprover.zone_id == zone_id, RecordApprover.fqdn == fqdn_norm)
    ).all()
    return {row[0] for row in rows}


def resolve_approval_gate(session: Session, zone: DnsZone, items) -> GateResolution:
    """`items` are anything with .action/.record_type/.fqdn (DnsRequestItem or
    the wizard's RequestItemIn). Picks the single highest-precedence gate
    across all items in the request — mirrors today's "one ApprovalRequest per
    request" architecture rather than per-item approval gates."""
    policy = PolicyEngine(session)
    policy_result = PolicyResult()

    tiers_hit: dict[str, set[int]] = {GATE_RECORD_TYPE_OR_PATTERN: set(), GATE_RECORD: set(), GATE_ZONE: set()}

    for item in items:
        value = getattr(item, "value", None)
        if value is None:
            value = getattr(item, "new_value", None)
        if not value:
            # DELETE items (and any item the caller didn't supply a value for)
            # carry no new content — fall back to the record's current/previous
            # value so content-pattern rules (e.g. SPF) still see what's being
            # removed instead of silently skipping the check. Only meaningful
            # for TXT today (the only content_pattern_approval field is "text");
            # other types' raw wire value (an IP, hostname, etc.) isn't TXT text
            # and shouldn't be matched against TXT-content patterns.
            previous = getattr(item, "expected_current_value", None)
            if item.record_type == "TXT" and previous and previous.get("value") is not None:
                value = {"text": previous["value"]}
        item_result = policy.evaluate_item(zone, item.action, item.record_type, item.fqdn, value)
        policy_result.merge(item_result)

        if item_result.requires_approval and item_result.approver_roles:
            for role_name in item_result.approver_roles:
                tiers_hit[GATE_RECORD_TYPE_OR_PATTERN] |= _users_with_role(session, role_name)
        elif item_result.requires_approval:
            # A restricted_record_type/name_pattern_approval rule matched with
            # no specific approver_role configured — still top precedence,
            # just falls back to this zone's admins as the authoritative pool.
            tiers_hit[GATE_RECORD_TYPE_OR_PATTERN] |= _zone_admin_ids(session, zone.id)

        record_approvers = _record_approver_ids(session, zone.id, item.fqdn)
        if record_approvers:
            tiers_hit[GATE_RECORD] |= record_approvers

        if zone.requires_approval:
            tiers_hit[GATE_ZONE] |= _zone_admin_ids(session, zone.id)

    resolution = GateResolution(policy_result=policy_result)
    if not policy_result.allowed:
        return resolution

    winning_tier = next((tier for tier in _GATE_PRECEDENCE if tiers_hit[tier]), None)
    if winning_tier is None:
        resolution.requires_approval = False
        return resolution

    resolution.requires_approval = True
    resolution.gate_type = winning_tier
    resolution.authoritative_user_ids = set(tiers_hit[winning_tier])
    notify = set()
    for ids in tiers_hit.values():
        notify |= ids
    notify |= _users_with_role(session, "CLOUDOPS_ADMIN")
    resolution.notify_user_ids = notify
    return resolution


def can_act_on_gate(user_id: int, is_cloudops_admin: bool, resolution_authoritative_ids: set[int]) -> bool:
    """CLOUDOPS_ADMIN can always act (flagged as an override by the caller if
    they weren't already in the authoritative set); everyone else must be in
    the resolved, highest-precedence approver pool — strictly, no backups."""
    return is_cloudops_admin or user_id in resolution_authoritative_ids
