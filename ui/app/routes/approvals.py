# Approval queue — authorization is gate-aware (record-type/pattern > record
# name > zone, strictly enforced); CLOUDOPS_ADMIN can always act (flagged as
# an override in the audit trail when they weren't already in the resolved
# gate's approver set). Approving enqueues the request for execution AND
# fires the worker immediately instead of waiting for the hourly safety net.
import logging

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from shared.auth.fastapi_deps import CurrentUser, get_current_user
from shared.database.session import get_session, get_session_factory
from shared.models.approvals import ApprovalAction, ApprovalRequest
from shared.models.auth import User
from shared.models.execution import AuditLog
from shared.models.requests import DnsRequest
from shared.models.zones import DnsZone, ZoneAdmin
from shared.policy.approval_gate import can_act_on_gate, resolve_approval_gate
from shared.workflows.notifications import enqueue_request_decision, send_pending_notifications, trigger_execution_now
from shared.workflows.queue import enqueue_request_items

from ui.app.schemas.approvals import ApprovalActionIn, ApprovalHistoryItemOut, ApprovalListItemOut

logger = logging.getLogger("approvals_api")

router = APIRouter(prefix="/api/approvals", tags=["approvals"])


def _administered_zone_ids(db: Session, user_id: int) -> list[int]:
    return [row[0] for row in db.execute(select(ZoneAdmin.zone_id).where(ZoneAdmin.user_id == user_id)).all()]


@router.get("", response_model=list[ApprovalListItemOut])
def list_pending_approvals(
    db: Session = Depends(get_session),
    user: CurrentUser = Depends(get_current_user),
):
    """Any role can hit this endpoint — what you SEE is governed by whether
    you're in the authoritative approver set for each pending request (or
    CLOUDOPS_ADMIN, who sees and can act on everything)."""
    rows = db.execute(
        select(ApprovalRequest, DnsRequest, DnsZone, User.username)
        .join(DnsRequest, DnsRequest.id == ApprovalRequest.request_id)
        .join(DnsZone, DnsZone.id == ApprovalRequest.zone_id)
        .join(User, User.id == DnsRequest.requestor_id)
        .where(ApprovalRequest.status == "PENDING")
        .order_by(ApprovalRequest.created_at.asc())
    ).all()

    is_cloudops = user.has_role("CLOUDOPS_ADMIN")
    items = []
    for ar, req, zone, username in rows:
        if is_cloudops:
            items.append((ar, req, zone, username))
            continue
        resolution = resolve_approval_gate(db, zone, req.items)
        if can_act_on_gate(user.user_id, False, resolution.authoritative_user_ids):
            items.append((ar, req, zone, username))

    return [
        ApprovalListItemOut(
            approval_request_id=ar.id,
            request_id=req.id,
            request_reference=req.public_reference,
            zone_id=req.zone_id,
            zone_name=zone.zone_name,
            requestor=username,
            justification=req.justification,
            created_at=ar.created_at.isoformat(),
        )
        for ar, req, zone, username in items
    ]


@router.get("/history", response_model=list[ApprovalHistoryItemOut])
def list_approval_history(
    db: Session = Depends(get_session),
    user: CurrentUser = Depends(get_current_user),
):
    """Approved/rejected requests that have left the pending queue — so
    approvers can still find what they already decided on instead of it
    just vanishing once actioned. CLOUDOPS_ADMIN sees everything; everyone
    else sees requests they personally decided on, plus anything they're
    still an authoritative/notified approver for under the current gate."""
    rows = db.execute(
        select(ApprovalRequest, DnsRequest, DnsZone, User.username)
        .join(DnsRequest, DnsRequest.id == ApprovalRequest.request_id)
        .join(DnsZone, DnsZone.id == ApprovalRequest.zone_id)
        .join(User, User.id == DnsRequest.requestor_id)
        .where(ApprovalRequest.status.in_(["APPROVED", "REJECTED"]))
        .order_by(ApprovalRequest.created_at.desc())
    ).all()

    is_cloudops = user.has_role("CLOUDOPS_ADMIN")
    decided_approval_ids = {
        row[0]
        for row in db.execute(
            select(ApprovalAction.approval_request_id).where(ApprovalAction.approver_id == user.user_id)
        ).all()
    }

    items: list[ApprovalHistoryItemOut] = []
    for ar, req, zone, username in rows:
        if not is_cloudops and ar.id not in decided_approval_ids:
            resolution = resolve_approval_gate(db, zone, req.items)
            if not can_act_on_gate(
                user.user_id, False, resolution.authoritative_user_ids | resolution.notify_user_ids
            ):
                continue

        decision_action = db.execute(
            select(ApprovalAction)
            .where(ApprovalAction.approval_request_id == ar.id)
            .order_by(ApprovalAction.id.desc())
        ).scalars().first()
        decided_by = None
        decided_at = None
        reason = None
        if decision_action is not None:
            approver = db.get(User, decision_action.approver_id)
            decided_by = approver.display_name if approver else None
            decided_at = decision_action.created_at.isoformat()
            reason = req.failure_reason if ar.status == "REJECTED" else None

        items.append(
            ApprovalHistoryItemOut(
                approval_request_id=ar.id,
                request_id=req.id,
                request_reference=req.public_reference,
                zone_id=req.zone_id,
                zone_name=zone.zone_name,
                requestor=username,
                justification=req.justification,
                created_at=ar.created_at.isoformat(),
                status=ar.status,
                decided_by=decided_by,
                decided_at=decided_at,
                reason=reason,
            )
        )

    return items


def _load_pending_approval(db: Session, approval_request_id: int) -> tuple[ApprovalRequest, DnsRequest, DnsZone]:
    approval = db.execute(
        select(ApprovalRequest).where(ApprovalRequest.id == approval_request_id).with_for_update()
    ).scalar_one_or_none()
    if approval is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Approval not found")
    if approval.status != "PENDING":
        raise HTTPException(status.HTTP_409_CONFLICT, f"Approval already {approval.status.lower()}")
    request_row = db.execute(
        select(DnsRequest).where(DnsRequest.id == approval.request_id).with_for_update()
    ).scalar_one_or_none()
    if request_row is None or request_row.status != "PENDING_APPROVAL":
        raise HTTPException(status.HTTP_409_CONFLICT, "Request is no longer awaiting approval")
    zone = db.get(DnsZone, request_row.zone_id)
    if zone is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "Request zone no longer exists")
    return approval, request_row, zone


@router.post("/{approval_request_id}/approve")
def approve_request(
    approval_request_id: int,
    background_tasks: BackgroundTasks,
    body: ApprovalActionIn = ApprovalActionIn(),
    db: Session = Depends(get_session),
    user: CurrentUser = Depends(get_current_user),
):
    approval, request_row, zone = _load_pending_approval(db, approval_request_id)
    resolution = resolve_approval_gate(db, zone, request_row.items)
    is_cloudops = user.has_role("CLOUDOPS_ADMIN")
    if not can_act_on_gate(user.user_id, is_cloudops, resolution.authoritative_user_ids):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "You are not an authoritative approver for this request")
    is_override = is_cloudops and user.user_id not in resolution.authoritative_user_ids

    approval.status = "APPROVED"
    db.add(
        ApprovalAction(
            approval_request_id=approval.id, approver_id=user.user_id, action="APPROVE", is_override=is_override
        )
    )
    request_row.status = "READY_TO_EXECUTE"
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
            extra={"gate_type": approval.gate_type, "is_override": is_override},
        )
    )
    db.commit()
    # Deliver the approval email as its own ordered step before the execution
    # job runs, so it can never arrive after the completion email.
    background_tasks.add_task(
        send_pending_notifications, get_session_factory(), request_id=request_row.id, event_types=("REQUEST_APPROVED",)
    )
    background_tasks.add_task(trigger_execution_now, request_row.id)
    logger.info(
        "DNS request approved",
        extra={
            "request_id": request_row.id,
            "actor_id": user.user_id,
            "action": "dns_request.approved",
            "state": request_row.status,
            "gate_type": approval.gate_type,
        },
    )
    return {"status": "APPROVED", "queued": True, "is_override": is_override}


@router.post("/{approval_request_id}/reject")
def reject_request(
    approval_request_id: int,
    background_tasks: BackgroundTasks,
    body: ApprovalActionIn = ApprovalActionIn(),
    db: Session = Depends(get_session),
    user: CurrentUser = Depends(get_current_user),
):
    approval, request_row, zone = _load_pending_approval(db, approval_request_id)
    resolution = resolve_approval_gate(db, zone, request_row.items)
    is_cloudops = user.has_role("CLOUDOPS_ADMIN")
    if not can_act_on_gate(user.user_id, is_cloudops, resolution.authoritative_user_ids):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "You are not an authoritative approver for this request")
    is_override = is_cloudops and user.user_id not in resolution.authoritative_user_ids

    approval.status = "REJECTED"
    db.add(
        ApprovalAction(
            approval_request_id=approval.id, approver_id=user.user_id, action="REJECT", is_override=is_override
        )
    )
    request_row.status = "REJECTED"
    request_row.failure_reason = body.reason or "Rejected by the approver."
    enqueue_request_decision(
        db, request_row, zone.zone_name, "REJECTED", request_row.items, request_row.failure_reason
    )
    db.add(
        AuditLog(
            request_id=request_row.id,
            user_id=user.user_id,
            action="REJECT_REQUEST",
            entity_type="approval_request",
            entity_id=str(approval.id),
            new_value={"status": "REJECTED"},
            extra={"reason": request_row.failure_reason, "gate_type": approval.gate_type, "is_override": is_override},
        )
    )
    db.commit()
    background_tasks.add_task(
        send_pending_notifications, get_session_factory(), request_id=request_row.id, event_types=("REQUEST_REJECTED",)
    )
    logger.info(
        "DNS request rejected",
        extra={
            "request_id": request_row.id,
            "actor_id": user.user_id,
            "action": "dns_request.rejected",
            "state": request_row.status,
            "gate_type": approval.gate_type,
        },
    )
    return {"status": "REJECTED", "is_override": is_override}
