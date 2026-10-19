# ZONE_ADMIN/CLOUDOPS_ADMIN approval queue — approve enqueues the request for
# worker execution; reject stops the request and records why.
import logging

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from shared.auth.fastapi_deps import CurrentUser, require_roles
from shared.database.session import get_session
from shared.models.approvals import ApprovalAction, ApprovalRequest
from shared.models.auth import User
from shared.models.execution import AuditLog
from shared.models.requests import DnsRequest
from shared.models.zones import DnsZone, ZoneAdmin
from shared.workflows.notifications import enqueue_request_decision
from shared.workflows.queue import enqueue_request_items

from ui.app.schemas.approvals import ApprovalActionIn, ApprovalListItemOut

logger = logging.getLogger("approvals_api")

router = APIRouter(prefix="/api/approvals", tags=["approvals"])


def _administered_zone_ids(db: Session, user_id: int) -> list[int]:
    return [row[0] for row in db.execute(select(ZoneAdmin.zone_id).where(ZoneAdmin.user_id == user_id)).all()]


def _can_act_on_zone(db: Session, user: CurrentUser, zone_id: int) -> bool:
    if user.has_role("CLOUDOPS_ADMIN"):
        return True
    return zone_id in _administered_zone_ids(db, user.user_id)


@router.get("", response_model=list[ApprovalListItemOut])
def list_pending_approvals(
    db: Session = Depends(get_session),
    user: CurrentUser = Depends(require_roles("ZONE_ADMIN", "CLOUDOPS_ADMIN")),
):
    query = (
        select(ApprovalRequest, DnsRequest, DnsZone.zone_name, User.username)
        .join(DnsRequest, DnsRequest.id == ApprovalRequest.request_id)
        .join(DnsZone, DnsZone.id == ApprovalRequest.zone_id)
        .join(User, User.id == DnsRequest.requestor_id)
        .where(ApprovalRequest.status == "PENDING")
        .order_by(ApprovalRequest.created_at.asc())
    )
    if not user.has_role("CLOUDOPS_ADMIN"):
        zone_ids = _administered_zone_ids(db, user.user_id)
        if not zone_ids:
            return []
        query = query.where(ApprovalRequest.zone_id.in_(zone_ids))

    rows = db.execute(query).all()
    return [
        ApprovalListItemOut(
            approval_request_id=ar.id,
            request_id=req.id,
            request_reference=req.public_reference,
            zone_id=req.zone_id,
            zone_name=zone_name,
            requestor=username,
            justification=req.justification,
            created_at=ar.created_at.isoformat(),
        )
        for ar, req, zone_name, username in rows
    ]


@router.post("/{approval_request_id}/approve")
def approve_request(
    approval_request_id: int,
    body: ApprovalActionIn = ApprovalActionIn(),
    db: Session = Depends(get_session),
    user: CurrentUser = Depends(require_roles("ZONE_ADMIN", "CLOUDOPS_ADMIN")),
):
    approval = db.execute(
        select(ApprovalRequest)
        .where(ApprovalRequest.id == approval_request_id)
        .with_for_update()
    ).scalar_one_or_none()
    if approval is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Approval not found")
    if not _can_act_on_zone(db, user, approval.zone_id):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Not an administrator for this zone")
    if approval.status != "PENDING":
        raise HTTPException(status.HTTP_409_CONFLICT, f"Approval already {approval.status.lower()}")

    request_row = db.execute(
        select(DnsRequest).where(DnsRequest.id == approval.request_id).with_for_update()
    ).scalar_one_or_none()
    if request_row is None or request_row.status != "PENDING_APPROVAL":
        raise HTTPException(status.HTTP_409_CONFLICT, "Request is no longer awaiting approval")

    approval.status = "APPROVED"
    db.add(ApprovalAction(approval_request_id=approval.id, approver_id=user.user_id, action="APPROVE"))
    request_row.status = "READY_TO_EXECUTE"
    zone = db.get(DnsZone, request_row.zone_id)
    if zone is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "Request zone no longer exists")
    enqueue_request_items(db, request_row, zone)
    enqueue_request_decision(db, request_row, zone.zone_name, "APPROVED", request_row.items)
    db.add(
        AuditLog(
            request_id=request_row.id,
            user_id=user.user_id,
            action="APPROVE_REQUEST",
            entity_type="approval_request",
            entity_id=str(approval.id),
            new_value={"status": "APPROVED"},
        )
    )
    db.commit()
    logger.info(
        "DNS request approved",
        extra={
            "request_id": request_row.id,
            "actor_id": user.user_id,
            "action": "dns_request.approved",
            "state": request_row.status,
        },
    )
    return {"status": "APPROVED", "queued": True}


@router.post("/{approval_request_id}/reject")
def reject_request(
    approval_request_id: int,
    body: ApprovalActionIn = ApprovalActionIn(),
    db: Session = Depends(get_session),
    user: CurrentUser = Depends(require_roles("ZONE_ADMIN", "CLOUDOPS_ADMIN")),
):
    approval = db.execute(
        select(ApprovalRequest)
        .where(ApprovalRequest.id == approval_request_id)
        .with_for_update()
    ).scalar_one_or_none()
    if approval is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Approval not found")
    if not _can_act_on_zone(db, user, approval.zone_id):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Not an administrator for this zone")
    if approval.status != "PENDING":
        raise HTTPException(status.HTTP_409_CONFLICT, f"Approval already {approval.status.lower()}")

    request_row = db.execute(
        select(DnsRequest)
        .where(DnsRequest.id == approval.request_id)
        .with_for_update()
    ).scalar_one_or_none()
    if request_row is None or request_row.status != "PENDING_APPROVAL":
        raise HTTPException(status.HTTP_409_CONFLICT, "Request is no longer awaiting approval")

    approval.status = "REJECTED"
    db.add(ApprovalAction(approval_request_id=approval.id, approver_id=user.user_id, action="REJECT"))
    request_row.status = "REJECTED"
    request_row.failure_reason = body.reason or "Rejected by zone administrator."
    zone = db.get(DnsZone, request_row.zone_id)
    if zone is not None:
        enqueue_request_decision(
            db,
            request_row,
            zone.zone_name,
            "REJECTED",
            request_row.items,
            request_row.failure_reason,
        )
    db.add(
        AuditLog(
            request_id=request_row.id,
            user_id=user.user_id,
            action="REJECT_REQUEST",
            entity_type="approval_request",
            entity_id=str(approval.id),
            new_value={"status": "REJECTED"},
            extra={"reason": request_row.failure_reason},
        )
    )
    db.commit()
    logger.info(
        "DNS request rejected",
        extra={
            "request_id": request_row.id,
            "actor_id": user.user_id,
            "action": "dns_request.rejected",
            "state": request_row.status,
        },
    )
    return {"status": "REJECTED"}
