# Record-level approver assignment + change-approval workflow. Any authenticated
# user can VIEW a record's current approvers and PROPOSE a change; applying a
# change requires sign-off from a CURRENT approver (if any exist) or a
# CLOUDOPS_ADMIN override (audit-logged as such) — first-ever assignment for a
# record applies immediately since there's no one to ask permission from yet.
import logging

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from shared.auth.fastapi_deps import CurrentUser, get_current_user
from shared.database.session import get_session
from shared.models.auth import ROLE_RECORD_APPROVER, Role, User, UserRole
from shared.models.execution import AuditLog
from shared.models.record_approvers import RecordApprover, RecordApproverChangeRequest
from shared.models.zones import DnsZone
from shared.workflows.notifications import enqueue_record_approver_notifications

from ui.app.schemas.record_approvers import (
    ProposeRecordApproversIn,
    RecordApproverChangeActionIn,
    RecordApproverChangeOut,
    RecordApproverOut,
    RecordApproverUserOut,
)

logger = logging.getLogger("record_approvers_api")

router = APIRouter(prefix="/api", tags=["record-approvers"])


def _normalize_fqdn(fqdn: str) -> str:
    return fqdn.strip().rstrip(".").lower()


def _user_out(user: User) -> RecordApproverUserOut:
    return RecordApproverUserOut(id=user.id, username=user.username, display_name=user.display_name, email=user.email)


@router.get("/record-approvers/eligible-users", response_model=list[RecordApproverUserOut])
def list_eligible_record_approvers(
    db: Session = Depends(get_session),
    _user: CurrentUser = Depends(get_current_user),
):
    """Users holding RECORD_APPROVER — anyone can see this list so a requestor
    can pick candidates when proposing approvers for their own record."""
    rows = db.execute(
        select(User)
        .join(UserRole, UserRole.user_id == User.id)
        .join(Role, Role.id == UserRole.role_id)
        .where(Role.name == ROLE_RECORD_APPROVER, User.is_active.is_(True))
        .order_by(User.username)
    ).scalars().all()
    return [_user_out(u) for u in rows]


@router.get("/zones/{zone_id}/record-approvers", response_model=RecordApproverOut)
def get_record_approvers(
    zone_id: int,
    fqdn: str = Query(..., max_length=512),
    db: Session = Depends(get_session),
    _user: CurrentUser = Depends(get_current_user),
):
    zone = db.get(DnsZone, zone_id)
    if zone is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Zone not found")
    fqdn_clean = _normalize_fqdn(fqdn)
    approvers = db.execute(
        select(User)
        .join(RecordApprover, RecordApprover.user_id == User.id)
        .where(RecordApprover.zone_id == zone_id, RecordApprover.fqdn == fqdn_clean)
        .order_by(User.username)
    ).scalars().all()
    pending = db.execute(
        select(RecordApproverChangeRequest.id).where(
            RecordApproverChangeRequest.zone_id == zone_id,
            RecordApproverChangeRequest.fqdn == fqdn_clean,
            RecordApproverChangeRequest.status == "PENDING",
        )
    ).scalar_one_or_none()
    return RecordApproverOut(
        zone_id=zone_id, fqdn=fqdn_clean, approvers=[_user_out(u) for u in approvers], pending_change_id=pending
    )


@router.post("/zones/{zone_id}/record-approvers/propose", response_model=RecordApproverChangeOut)
def propose_record_approvers(
    zone_id: int,
    body: ProposeRecordApproversIn,
    db: Session = Depends(get_session),
    user: CurrentUser = Depends(get_current_user),
):
    zone = db.get(DnsZone, zone_id)
    if zone is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Zone not found")
    fqdn_clean = _normalize_fqdn(body.fqdn)

    if body.user_ids:
        eligible_ids = set(
            db.execute(
                select(User.id)
                .join(UserRole, UserRole.user_id == User.id)
                .join(Role, Role.id == UserRole.role_id)
                .where(Role.name == ROLE_RECORD_APPROVER, User.id.in_(body.user_ids))
            ).scalars().all()
        )
        if eligible_ids != set(body.user_ids):
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "Every proposed approver must hold the RECORD_APPROVER role"
            )

    existing = db.execute(
        select(RecordApprover).where(RecordApprover.zone_id == zone_id, RecordApprover.fqdn == fqdn_clean)
    ).scalars().all()
    existing_user_ids = {ra.user_id for ra in existing}

    is_cloudops = user.has_role("CLOUDOPS_ADMIN")
    if not existing_user_ids or is_cloudops:
        # Nobody to ask permission from yet (or CloudOps overriding) — apply immediately.
        for ra in existing:
            db.delete(ra)
        db.flush()
        for uid in body.user_ids:
            db.add(RecordApprover(zone_id=zone_id, fqdn=fqdn_clean, user_id=uid))
        change = RecordApproverChangeRequest(
            zone_id=zone_id,
            fqdn=fqdn_clean,
            proposed_by_id=user.user_id,
            proposed_user_ids=body.user_ids,
            status="APPROVED",
            decided_by_id=user.user_id,
            comment=body.comment,
            is_override=bool(existing_user_ids) and is_cloudops,
        )
        db.add(change)
        db.add(
            AuditLog(
                user_id=user.user_id,
                action="RECORD_APPROVERS_CHANGED",
                entity_type="record_approver",
                entity_id=f"{zone_id}:{fqdn_clean}",
                new_value={"user_ids": body.user_ids},
                old_value={"user_ids": sorted(existing_user_ids)},
                extra={"is_override": change.is_override},
            )
        )
        db.commit()
        proposed_users = db.execute(select(User).where(User.id.in_(body.user_ids))).scalars().all()
        return RecordApproverChangeOut(
            id=change.id, zone_id=zone_id, zone_name=zone.zone_name, fqdn=fqdn_clean,
            proposed_by=user.username, proposed_users=[_user_out(u) for u in proposed_users],
            current_users=[_user_out(u) for u in proposed_users], status="APPROVED",
            comment=body.comment, created_at=change.created_at,
        )

    # Current approvers exist and a non-CloudOps user is proposing a change —
    # needs sign-off from one of them before it applies.
    change = RecordApproverChangeRequest(
        zone_id=zone_id, fqdn=fqdn_clean, proposed_by_id=user.user_id,
        proposed_user_ids=body.user_ids, status="PENDING", comment=body.comment,
    )
    db.add(change)
    db.flush()
    current_users = db.execute(select(User).where(User.id.in_(existing_user_ids))).scalars().all()
    enqueue_record_approver_notifications(db, zone, fqdn_clean, change, current_users)
    db.add(
        AuditLog(
            user_id=user.user_id,
            action="RECORD_APPROVERS_CHANGE_PROPOSED",
            entity_type="record_approver_change_request",
            entity_id=str(change.id),
            new_value={"user_ids": body.user_ids},
        )
    )
    db.commit()
    proposed_users = db.execute(select(User).where(User.id.in_(body.user_ids))).scalars().all()
    return RecordApproverChangeOut(
        id=change.id, zone_id=zone_id, zone_name=zone.zone_name, fqdn=fqdn_clean,
        proposed_by=user.username, proposed_users=[_user_out(u) for u in proposed_users],
        current_users=[_user_out(u) for u in current_users], status="PENDING",
        comment=body.comment, created_at=change.created_at,
    )


@router.get("/record-approver-changes", response_model=list[RecordApproverChangeOut])
def list_pending_record_approver_changes(
    db: Session = Depends(get_session),
    user: CurrentUser = Depends(get_current_user),
):
    """Pending changes the current user can decide on (they're a CURRENT
    approver for that record) — or everything, for CLOUDOPS_ADMIN."""
    rows = db.execute(
        select(RecordApproverChangeRequest, DnsZone, User.username)
        .join(DnsZone, DnsZone.id == RecordApproverChangeRequest.zone_id)
        .join(User, User.id == RecordApproverChangeRequest.proposed_by_id)
        .where(RecordApproverChangeRequest.status == "PENDING")
        .order_by(RecordApproverChangeRequest.created_at.asc())
    ).all()
    is_cloudops = user.has_role("CLOUDOPS_ADMIN")
    results = []
    for change, zone, proposed_by_username in rows:
        current = db.execute(
            select(User).where(
                User.id.in_(
                    select(RecordApprover.user_id).where(
                        RecordApprover.zone_id == change.zone_id, RecordApprover.fqdn == change.fqdn
                    )
                )
            )
        ).scalars().all()
        current_ids = {u.id for u in current}
        if not is_cloudops and user.user_id not in current_ids:
            continue
        proposed_users = db.execute(select(User).where(User.id.in_(change.proposed_user_ids))).scalars().all()
        results.append(
            RecordApproverChangeOut(
                id=change.id, zone_id=change.zone_id, zone_name=zone.zone_name, fqdn=change.fqdn,
                proposed_by=proposed_by_username, proposed_users=[_user_out(u) for u in proposed_users],
                current_users=[_user_out(u) for u in current], status=change.status,
                comment=change.comment, created_at=change.created_at,
            )
        )
    return results


def _load_pending_change(db: Session, change_id: int) -> RecordApproverChangeRequest:
    change = db.execute(
        select(RecordApproverChangeRequest).where(RecordApproverChangeRequest.id == change_id).with_for_update()
    ).scalar_one_or_none()
    if change is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Change request not found")
    if change.status != "PENDING":
        raise HTTPException(status.HTTP_409_CONFLICT, f"Change already {change.status.lower()}")
    return change


@router.post("/record-approver-changes/{change_id}/approve")
def approve_record_approver_change(
    change_id: int,
    db: Session = Depends(get_session),
    user: CurrentUser = Depends(get_current_user),
):
    change = _load_pending_change(db, change_id)
    current_ids = set(
        db.execute(
            select(RecordApprover.user_id).where(
                RecordApprover.zone_id == change.zone_id, RecordApprover.fqdn == change.fqdn
            )
        ).scalars().all()
    )
    is_cloudops = user.has_role("CLOUDOPS_ADMIN")
    is_override = is_cloudops and user.user_id not in current_ids
    if not (is_cloudops or user.user_id in current_ids):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only a current approver for this record can decide this")

    existing = db.execute(
        select(RecordApprover).where(
            RecordApprover.zone_id == change.zone_id, RecordApprover.fqdn == change.fqdn
        )
    ).scalars().all()
    for ra in existing:
        db.delete(ra)
    db.flush()
    for uid in change.proposed_user_ids:
        db.add(RecordApprover(zone_id=change.zone_id, fqdn=change.fqdn, user_id=uid))

    change.status = "APPROVED"
    change.decided_by_id = user.user_id
    change.is_override = is_override
    db.add(
        AuditLog(
            user_id=user.user_id,
            action="RECORD_APPROVERS_CHANGE_APPROVED",
            entity_type="record_approver_change_request",
            entity_id=str(change.id),
            new_value={"user_ids": change.proposed_user_ids},
            extra={"is_override": is_override},
        )
    )
    db.commit()
    return {"status": "APPROVED", "is_override": is_override}


@router.post("/record-approver-changes/{change_id}/reject")
def reject_record_approver_change(
    change_id: int,
    body: RecordApproverChangeActionIn = RecordApproverChangeActionIn(),
    db: Session = Depends(get_session),
    user: CurrentUser = Depends(get_current_user),
):
    change = _load_pending_change(db, change_id)
    current_ids = set(
        db.execute(
            select(RecordApprover.user_id).where(
                RecordApprover.zone_id == change.zone_id, RecordApprover.fqdn == change.fqdn
            )
        ).scalars().all()
    )
    is_cloudops = user.has_role("CLOUDOPS_ADMIN")
    if not (is_cloudops or user.user_id in current_ids):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only a current approver for this record can decide this")

    change.status = "REJECTED"
    change.decided_by_id = user.user_id
    change.comment = body.reason or change.comment
    db.add(
        AuditLog(
            user_id=user.user_id,
            action="RECORD_APPROVERS_CHANGE_REJECTED",
            entity_type="record_approver_change_request",
            entity_id=str(change.id),
            extra={"reason": body.reason},
        )
    )
    db.commit()
    return {"status": "REJECTED"}
