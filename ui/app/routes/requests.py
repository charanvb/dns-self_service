# Core request-creation/listing API — validates each item (FQDN/TTL/record-type
# rules + policy engine + rate limit), persists the request, then either marks it
# ready for the Executor or routes it to approval.
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from shared.auth.fastapi_deps import CurrentUser, get_current_user
from shared.database.session import get_session, get_session_factory
from shared.micetro.encoding import encode as encode_record_value
from shared.micetro.provider import MicetroProvider
from shared.models.approvals import ApprovalAction, ApprovalRequest
from shared.models.auth import User
from shared.models.execution import AuditLog
from shared.models.requests import DnsRequest, DnsRequestItem
from shared.models.zones import DnsZone, ZoneAdmin
from shared.policy.approval_gate import resolve_approval_gate
from shared.policy.rate_limit import RateLimitExceeded, check_request_rate_limit
from shared.validation.common import ValidationError, validate_fqdn, validate_ttl
from shared.validation.registry import SUPPORTED_RECORD_TYPES, validate_record_value
from shared.workflows.references import allocate_request_reference
from shared.workflows.notifications import (
    enqueue_approval_required_for_users,
    enqueue_request_decision,
    enqueue_submission_notifications,
    send_pending_notifications,
    trigger_execution_now,
    trigger_submission_notification_delivery,
)
from shared.workflows.queue import enqueue_request_items
from shared.support import contact_support

from ui.app.schemas import CreateRequestIn, RequestItemOut, RequestOut
from ui.app.schemas.requests import TimelineEventOut

import logging

logger = logging.getLogger("requests_api")

router = APIRouter(prefix="/api/requests", tags=["requests"])

DEFAULT_TTL = 300


def _is_spf_value(text: str) -> bool:
    return text.strip().lower().startswith("v=spf1")


@router.post("", response_model=RequestOut, status_code=status.HTTP_201_CREATED)
def create_request(
    body: CreateRequestIn,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_session),
    user: CurrentUser = Depends(get_current_user),
):
    zone = db.get(DnsZone, body.zone_id)
    if zone is None or not zone.is_active:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            "This domain isn't managed by DNS Self-Service. " + contact_support("To get it onboarded,"),
        )

    try:
        check_request_rate_limit(db, user.user_id, user.roles)
    except RateLimitExceeded as exc:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, str(exc))

    request_row = DnsRequest(
        requestor_id=user.user_id,
        zone_id=zone.id,
        public_reference=allocate_request_reference(db),
        status="SUBMITTED",
        justification=body.justification,
    )
    db.add(request_row)
    db.flush()  # assign request_row.id without committing yet

    provider = MicetroProvider()
    # Cached per (fqdn, record_type) lookup to avoid redundant Micetro calls
    # while validating items within the same request.
    targeted_records_cache: dict[tuple[str, str | None], list] = {}

    def get_records_for_name(fqdn_name: str, record_type: str | None = None):
        cache_key = (fqdn_name, record_type)
        if cache_key not in targeted_records_cache:
            targeted_records_cache[cache_key] = provider.find_records_by_name(
                zone.micetro_ref, fqdn=fqdn_name, record_type=record_type, zone_name=zone.zone_name
            )
        return targeted_records_cache[cache_key]

    item_rows: list[DnsRequestItem] = []
    # Tracks (fqdn, record_type) pairs already queued for CREATE earlier in
    # THIS SAME request — the live-Micetro duplicate check below only catches
    # records that already exist in Micetro, not two new items in one request
    # both trying to create the same name+type.
    create_keys_seen: set[tuple[str, str]] = set()
    try:
        for item in body.items:
            if item.record_type not in SUPPORTED_RECORD_TYPES:
                raise ValidationError("record_type", f"Unsupported record type: {item.record_type}")

            # "@" is the conventional DNS zone-file alias for the apex — treat
            # it exactly as if the user left the label blank, not as a literal
            # (invalid) label.
            fqdn_raw = item.fqdn.strip()
            if fqdn_raw.split(".")[0] == "@":
                fqdn_raw = zone.zone_name

            validate_fqdn(fqdn_raw, zone.zone_name, record_type=item.record_type)
            ttl = validate_ttl(item.ttl if item.ttl is not None else DEFAULT_TTL)

            # Zone apex holds critical NS/SOA/root records. CNAME can never
            # coexist with those (or anything else) at a name per the DNS spec,
            # so it's always blocked at the apex. Every other type is allowed
            # at the apex — reaching it requires the explicit "@" alias (handled
            # above) rather than an accidental match.
            fqdn_clean = fqdn_raw.rstrip(".").lower()
            is_apex = fqdn_clean == zone.zone_name.rstrip(".").lower()
            if is_apex and item.record_type == "CNAME":
                raise ValidationError(
                    "fqdn",
                    "A CNAME record can't be created at the zone root — it would conflict with the "
                    "required NS/SOA records there. Use an A/AAAA record instead, or CNAME a subdomain.",
                )

            expected_current_value = None
            new_value = None

            if item.action == "CREATE":
                new_value = validate_record_value(item.record_type, item.value)
                # DNS allows several independent values at the same name for
                # these types (round-robin A/AAAA, multiple MX, multiple TXT) —
                # dedupe by exact encoded value instead of blocking on type.
                allows_multiple_values = item.record_type in ("A", "AAAA", "MX", "TXT")
                encoded_value = encode_record_value(item.record_type, new_value)

                if allows_multiple_values:
                    create_key = (fqdn_clean, item.record_type, encoded_value)
                else:
                    create_key = (fqdn_clean, item.record_type)
                if create_key in create_keys_seen:
                    raise ValidationError(
                        "fqdn",
                        f"This request already has another CREATE for a {item.record_type} record at "
                        f"'{fqdn_raw}'. Combine them into one change.",
                    )

                # CNAME can't coexist with ANY other record at the same name
                # (DNS spec) — check both directions regardless of which type
                # already exists there.
                existing_at_name = get_records_for_name(fqdn_clean, None)
                existing_at_name = [r for r in existing_at_name if r.name.rstrip(".").lower() == fqdn_clean]
                if item.record_type == "CNAME" and existing_at_name:
                    raise ValidationError(
                        "fqdn",
                        f"'{fqdn_raw}' already has other record(s) ({', '.join(sorted({r.record_type for r in existing_at_name}))}) "
                        "— a CNAME can't coexist with any other record type at the same name. Remove the "
                        "others first, or use a different name.",
                    )
                if item.record_type != "CNAME" and any(r.record_type == "CNAME" for r in existing_at_name):
                    raise ValidationError(
                        "fqdn",
                        f"'{fqdn_raw}' already has a CNAME record — no other record type can be added at "
                        "the same name. Remove the CNAME first, or use a different name.",
                    )

                records = get_records_for_name(fqdn_clean, item.record_type)
                logger.info(
                    "duplicate-check zone=%s fqdn_clean=%r type=%s live_record_count=%d sample=%r",
                    zone.zone_name, fqdn_clean, item.record_type, len(records),
                    [(r.name, r.record_type) for r in records[:10]],
                )
                duplicate = next(
                    (
                        r for r in records
                        if r.name.rstrip(".").lower() == fqdn_clean and r.record_type == item.record_type
                        and (not allows_multiple_values or r.data == encoded_value)
                    ),
                    None,
                )
                logger.info("duplicate-check result=%s", "FOUND:" + duplicate.ref if duplicate else "none")
                if duplicate is not None:
                    raise ValidationError(
                        "fqdn",
                        f"A {item.record_type} record already exists for '{fqdn_raw}'"
                        + (" with this exact value" if allows_multiple_values else "")
                        + " in Micetro. Use a Modify request instead of Create.",
                    )
                create_keys_seen.add(create_key)

                # SPF-specific rule (independent of the exact type+name duplicate
                # check above): only one SPF record is allowed per name, even if
                # its exact text differs from the one being created.
                if item.record_type == "TXT" and _is_spf_value(new_value.get("text", "")):
                    txt_records = get_records_for_name(fqdn_clean, "TXT")
                    spf_exists = any(
                        r.name.rstrip(".").lower() == fqdn_clean
                        and r.record_type in ("TXT", "SPF")
                        and _is_spf_value(r.data)
                        for r in txt_records
                    )
                    if spf_exists:
                        raise ValidationError(
                            "value",
                            f"'{fqdn_raw}' already has an SPF record, and only one is allowed per name — "
                            "use a Modify request to change the existing one instead of creating a new one.",
                        )
            else:
                # MODIFY / DELETE must reference a live Micetro record, fetched
                # fresh here (not the Postgres cache) to avoid any discrepancy.
                if not item.source_record_ref:
                    raise ValidationError("source_record_ref", "Select an existing record to modify/delete")
                try:
                    source = provider.get_record(item.source_record_ref, zone_name=zone.zone_name)
                except Exception:
                    raise ValidationError(
                        "source_record_ref",
                        "Could not find that record in Micetro — it may have changed. Please refresh and retry.",
                    )
                expected_current_value = {
                    "ref": source.ref,
                    "record_type": source.record_type,
                    "ttl": source.ttl,
                    "value": source.data,
                }
                if item.action == "MODIFY":
                    new_value = validate_record_value(item.record_type, item.value)

                    # Same SPF-duplicate rule as CREATE, applied here too —
                    # otherwise editing an unrelated TXT record into a second
                    # SPF record at a name that already has one would bypass
                    # the CREATE-only check entirely. Excludes the record
                    # being modified itself (that one's intentionally changing).
                    if item.record_type == "TXT" and _is_spf_value(new_value.get("text", "")):
                        txt_records = get_records_for_name(fqdn_clean, "TXT")
                        spf_exists = any(
                            r.ref != source.ref
                            and r.name.rstrip(".").lower() == fqdn_clean
                            and r.record_type in ("TXT", "SPF")
                            and _is_spf_value(r.data)
                            for r in txt_records
                        )
                        if spf_exists:
                            raise ValidationError(
                                "value",
                                f"'{fqdn_raw}' already has a different SPF record, and only one is "
                                "allowed per name — edit that one instead.",
                            )

            item_rows.append(
                DnsRequestItem(
                    request_id=request_row.id,
                    action=item.action,
                    record_type=item.record_type,
                    fqdn=fqdn_raw.rstrip("."),
                    ttl=ttl,
                    new_value=new_value,
                    expected_current_value=expected_current_value,
                    status="PENDING",
                )
            )
    except ValidationError as exc:
        db.rollback()
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, {"field": exc.field, "message": exc.message})

    # Use the normalized/persisted item_rows (trailing dot stripped, "@" already
    # resolved to the zone apex, real values attached) — NOT the raw body.items
    # — so record-approver/policy matching sees the same fqdn+value the rest
    # of the system does instead of silently missing matches.
    gate = resolve_approval_gate(db, zone, item_rows)
    policy_result = gate.policy_result
    if not policy_result.allowed:
        db.rollback()
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            {"field": "policy", "message": " ".join(policy_result.reasons) or "Rejected by policy."},
        )

    if gate.requires_approval:
        request_row.status = "PENDING_APPROVAL"
        db.add(
            ApprovalRequest(
                request_id=request_row.id, zone_id=zone.id, status="PENDING", gate_type=gate.gate_type
            )
        )
    else:
        request_row.status = "READY_TO_EXECUTE"

    db.add_all(item_rows)
    db.flush()
    if not gate.requires_approval:
        enqueue_request_items(db, request_row, zone)
    enqueue_submission_notifications(db, request_row, zone, gate.requires_approval, item_rows)
    if gate.requires_approval and gate.notify_user_ids:
        notify_users = db.execute(select(User).where(User.id.in_(gate.notify_user_ids))).scalars().all()
        enqueue_approval_required_for_users(
            db, request_row, zone, notify_users, gate.authoritative_user_ids, item_rows
        )
    db.add(
        AuditLog(
            request_id=request_row.id,
            user_id=user.user_id,
            action="SUBMIT_REQUEST",
            entity_type="dns_request",
            entity_id=str(request_row.id),
            new_value={
                "status": request_row.status,
                "zone_id": zone.id,
                "item_count": len(item_rows),
                "gate_type": gate.gate_type if gate.requires_approval else None,
            },
            extra={
                "items": [
                    {"fqdn": row.fqdn, "action": row.action, "record_type": row.record_type}
                    for row in item_rows
                ]
            },
        )
    )
    db.commit()
    db.refresh(request_row)
    for row in item_rows:
        db.refresh(row)
    background_tasks.add_task(trigger_submission_notification_delivery, request_row.id)
    if not gate.requires_approval:
        background_tasks.add_task(trigger_execution_now, request_row.id)

    logger.info(
        "DNS request accepted",
        extra={
            "request_id": request_row.id,
            "actor_id": user.user_id,
            "action": "dns_request.accepted",
            "state": request_row.status,
        },
    )

    return RequestOut(
        id=request_row.id,
        reference=request_row.public_reference,
        zone_id=request_row.zone_id,
        status=request_row.status,
        justification=request_row.justification,
        items=[RequestItemOut.from_model(r) for r in item_rows],
        policy_reasons=policy_result.reasons,
    )


@router.get("")
def list_my_requests(
    db: Session = Depends(get_session),
    user: CurrentUser = Depends(get_current_user),
):
    rows = db.execute(
        select(DnsRequest, DnsZone.zone_name)
        .join(DnsZone, DnsZone.id == DnsRequest.zone_id)
        .where(DnsRequest.requestor_id == user.user_id)
        .order_by(DnsRequest.created_at.desc())
    ).all()
    return [
        {
            "id": r.id,
            "reference": r.public_reference,
            "zone_name": zone_name,
            "status": r.status,
            "created_at": r.created_at.isoformat(),
        }
        for r, zone_name in rows
    ]


@router.get("/{request_id}", response_model=RequestOut)
def get_request(
    request_id: int,
    db: Session = Depends(get_session),
    user: CurrentUser = Depends(get_current_user),
):
    request_row = db.get(DnsRequest, request_id)
    if request_row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Request not found")

    is_owner = request_row.requestor_id == user.user_id
    is_cloudops = user.has_role("CLOUDOPS_ADMIN")
    is_zone_admin = user.has_role("ZONE_ADMIN") and db.execute(
        select(ZoneAdmin.id).where(
            ZoneAdmin.zone_id == request_row.zone_id, ZoneAdmin.user_id == user.user_id
        )
    ).first() is not None

    latest_approval = (
        db.execute(
            select(ApprovalRequest)
            .where(ApprovalRequest.request_id == request_id)
            .order_by(ApprovalRequest.id.desc())
        )
        .scalars()
        .first()
    )

    is_notified_approver = False
    can_decide = False
    if latest_approval is not None and latest_approval.status == "PENDING":
        zone_for_check = db.get(DnsZone, request_row.zone_id)
        if zone_for_check is not None:
            resolution = resolve_approval_gate(db, zone_for_check, request_row.items)
            is_notified_approver = user.user_id in resolution.notify_user_ids
            can_decide = is_cloudops or user.user_id in resolution.authoritative_user_ids
    if not (is_owner or is_cloudops or is_zone_admin or is_notified_approver):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Not authorized to view this request")

    zone = db.get(DnsZone, request_row.zone_id)
    requestor = db.get(User, request_row.requestor_id)

    decided_by: str | None = None
    decided_at = None
    if latest_approval is not None and latest_approval.status in ("APPROVED", "REJECTED"):
        decision_action = (
            db.execute(
                select(ApprovalAction)
                .where(ApprovalAction.approval_request_id == latest_approval.id)
                .order_by(ApprovalAction.id.desc())
            )
            .scalars()
            .first()
        )
        if decision_action is not None:
            approver = db.get(User, decision_action.approver_id)
            decided_by = approver.display_name if approver else None
            decided_at = decision_action.created_at
    elif latest_approval is None and request_row.status not in ("SUBMITTED", "VALIDATING", "REJECTED"):
        # No approval gate applied at all — the request moved straight to
        # execution, i.e. it was auto-approved.
        decided_by = "Auto-approved"
        decided_at = request_row.created_at

    return RequestOut(
        id=request_row.id,
        reference=request_row.public_reference,
        zone_id=request_row.zone_id,
        zone_name=zone.zone_name if zone else None,
        status=request_row.status,
        justification=request_row.justification,
        created_at=request_row.created_at,
        requested_by=requestor.display_name if requestor else None,
        requested_by_email=requestor.email if requestor else None,
        decided_by=decided_by,
        decided_at=decided_at,
        items=[RequestItemOut.from_model(r) for r in request_row.items],
        approval_request_id=latest_approval.id if latest_approval else None,
        approval_status=latest_approval.status if latest_approval else None,
        failure_reason=request_row.failure_reason,
        can_cancel=is_owner and request_row.status == "PENDING_APPROVAL",
        can_decide=can_decide,
        gate_type=latest_approval.gate_type if latest_approval else None,
    )


@router.get("/{request_id}/timeline", response_model=list[TimelineEventOut])
def get_request_timeline(
    request_id: int,
    db: Session = Depends(get_session),
    user: CurrentUser = Depends(get_current_user),
):
    """Unifies AuditLog + DnsZoneBackup + NotificationOutbox into one
    chronological feed — submitted -> routed/approved -> backup -> execution
    -> notification sent — so the whole lifecycle is readable at a glance."""
    request_row = db.get(DnsRequest, request_id)
    if request_row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Request not found")
    is_owner = request_row.requestor_id == user.user_id
    is_cloudops = user.has_role("CLOUDOPS_ADMIN")
    is_zone_admin = user.has_role("ZONE_ADMIN") and db.execute(
        select(ZoneAdmin.id).where(
            ZoneAdmin.zone_id == request_row.zone_id, ZoneAdmin.user_id == user.user_id
        )
    ).first() is not None

    is_notified_approver = False
    latest_approval_for_auth = db.execute(
        select(ApprovalRequest).where(ApprovalRequest.request_id == request_id).order_by(ApprovalRequest.id.desc())
    ).scalars().first()
    if latest_approval_for_auth is not None:
        zone_for_check = db.get(DnsZone, request_row.zone_id)
        if zone_for_check is not None:
            resolution = resolve_approval_gate(db, zone_for_check, request_row.items)
            is_notified_approver = (
                user.user_id in resolution.notify_user_ids or user.user_id in resolution.authoritative_user_ids
            )
    if not (is_owner or is_cloudops or is_zone_admin or is_notified_approver):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Not authorized to view this request")

    events: list[TimelineEventOut] = []

    audit_rows = db.execute(
        select(AuditLog, User.display_name)
        .outerjoin(User, User.id == AuditLog.user_id)
        .where(AuditLog.request_id == request_id)
        .order_by(AuditLog.created_at.asc())
    ).all()
    _ACTION_LABELS = {
        "SUBMIT_REQUEST": "Request submitted",
        "APPROVE_REQUEST": "Request approved",
        "REJECT_REQUEST": "Request rejected",
        "CANCEL_REQUEST": "Request cancelled",
    }
    for log, display_name in audit_rows:
        if log.action.startswith("EXECUTE_"):
            extra = log.extra or {}
            label = f"{log.action.replace('EXECUTE_', '').title()} executed for {extra.get('fqdn', '')}"
            detail = f"{extra.get('record_type', '')} — result: {extra.get('status', '')}"
            events.append(
                TimelineEventOut(
                    timestamp=log.created_at, label=label, detail=detail, actor="system", category="execution"
                )
            )
            continue
        label = _ACTION_LABELS.get(log.action, log.action.replace("_", " ").title())
        detail = None
        if log.action == "REJECT_REQUEST" and log.extra:
            detail = log.extra.get("reason")
        if log.action == "APPROVE_REQUEST" and log.extra and log.extra.get("is_override"):
            detail = "Approved by CloudOps override"
        events.append(
            TimelineEventOut(
                timestamp=log.created_at, label=label, detail=detail,
                actor=display_name or "system", category="approval",
            )
        )

    latest_approval = latest_approval_for_auth
    if latest_approval is not None:
        events.append(
            TimelineEventOut(
                timestamp=latest_approval.created_at,
                label=f"Routed for {latest_approval.gate_type.replace('_', ' ').title()} approval",
                actor="system",
                category="approval",
            )
        )
    else:
        events.append(
            TimelineEventOut(
                timestamp=request_row.created_at,
                label="Auto-approved (no approval required)",
                actor="system",
                category="approval",
            )
        )

    from shared.models.execution import DnsZoneBackup

    backup_rows = db.execute(
        select(DnsZoneBackup).where(DnsZoneBackup.request_id == request_id).order_by(DnsZoneBackup.triggered_at.asc())
    ).scalars().all()
    for backup in backup_rows:
        events.append(
            TimelineEventOut(
                timestamp=backup.triggered_at, label="Zone backup triggered",
                detail=backup.backup_location, actor="system", category="backup",
            )
        )
        if backup.completed_at:
            events.append(
                TimelineEventOut(
                    timestamp=backup.completed_at, label=f"Zone backup {backup.status.lower()}",
                    detail=backup.error_message, actor="system", category="backup",
                )
            )

    from shared.models.notifications import NotificationOutbox

    notification_rows = db.execute(
        select(NotificationOutbox)
        .where(NotificationOutbox.request_id == request_id, NotificationOutbox.status == "SENT")
        .order_by(NotificationOutbox.updated_at.asc())
    ).scalars().all()
    for notification in notification_rows:
        events.append(
            TimelineEventOut(
                timestamp=notification.updated_at,
                label=f"Email sent: {notification.subject}",
                detail=f"To {notification.recipient_email}",
                actor="system",
                category="notification",
            )
        )

    events.sort(key=lambda e: e.timestamp)
    return events


@router.post("/{request_id}/cancel", response_model=RequestOut)
def cancel_request(
    request_id: int,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_session),
    user: CurrentUser = Depends(get_current_user),
):
    """Lets the original requestor withdraw a request that's still waiting
    for Zone Admin approval — nothing has been queued for execution yet at
    that stage, so this is a pure bookkeeping change (no Micetro call)."""
    request_row = db.execute(
        select(DnsRequest).where(DnsRequest.id == request_id).with_for_update()
    ).scalar_one_or_none()
    if request_row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Request not found")
    if request_row.requestor_id != user.user_id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only the requestor can cancel this request")
    if request_row.status != "PENDING_APPROVAL":
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Only requests still awaiting approval can be cancelled. "
            "Once a request is approved it's already queued for execution.",
        )

    request_row.status = "CANCELLED"
    request_row.failure_reason = "Cancelled by requestor."
    approval = db.execute(
        select(ApprovalRequest)
        .where(ApprovalRequest.request_id == request_id, ApprovalRequest.status == "PENDING")
        .with_for_update()
    ).scalar_one_or_none()
    if approval is not None:
        approval.status = "CANCELLED"
    for item in request_row.items:
        item.status = "SKIPPED"

    zone = db.get(DnsZone, request_row.zone_id)
    if zone is not None:
        enqueue_request_decision(
            db, request_row, zone.zone_name, "CANCELLED", request_row.items, request_row.failure_reason
        )
    db.add(
        AuditLog(
            request_id=request_row.id,
            user_id=user.user_id,
            action="CANCEL_REQUEST",
            entity_type="dns_request",
            entity_id=str(request_row.id),
            new_value={"status": "CANCELLED"},
        )
    )
    db.commit()
    db.refresh(request_row)
    background_tasks.add_task(
        send_pending_notifications, get_session_factory(), request_id=request_row.id, event_types=("REQUEST_CANCELLED",)
    )
    logger.info(
        "DNS request cancelled by requestor",
        extra={
            "request_id": request_row.id,
            "actor_id": user.user_id,
            "action": "dns_request.cancelled",
            "state": request_row.status,
        },
    )
    return RequestOut(
        id=request_row.id,
        reference=request_row.public_reference,
        zone_id=request_row.zone_id,
        status=request_row.status,
        justification=request_row.justification,
        items=[RequestItemOut.from_model(r) for r in request_row.items],
        failure_reason=request_row.failure_reason,
        can_cancel=False,
    )
