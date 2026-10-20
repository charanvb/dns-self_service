import logging
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from html import escape
from uuid import uuid4

import requests
from sqlalchemy import and_, exists, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import aliased, sessionmaker

from shared.models.notifications import NotificationOutbox
from shared.workflows.job_trigger import trigger_worker_job

APPROVAL_REMINDER_INTERVAL_CONFIG_KEY = "approval_reminder_interval_hours"
DEFAULT_APPROVAL_REMINDER_INTERVAL_HOURS = 24
# Placeholder for a future auto-expire feature — not enforced yet (per explicit
# instruction to leave the actual expiry logic for later), just configurable now.
APPROVAL_AUTO_EXPIRE_CONFIG_KEY = "approval_auto_expire_hours"

logger = logging.getLogger("workflow.notifications")

_ROLE_EMAIL_ENV = {
    "REQUESTOR": "NOTIFICATION_REQUESTOR_EMAIL",
    "ZONE_ADMIN": "NOTIFICATION_ZONE_ADMIN_EMAIL",
    "CLOUDOPS_ADMIN": "NOTIFICATION_CLOUDOPS_ADMIN_EMAIL",
}


@dataclass(frozen=True)
class _ClaimedNotification:
    id: int
    request_id: int
    event_type: str
    recipient_email: str
    subject: str
    message: str
    attachments: list
    attempt_count: int
    lease_token: str


def _role_email(role: str) -> str | None:
    return os.environ.get(_ROLE_EMAIL_ENV[role], "").strip() or None


def _format_value(value: dict | None) -> str:
    if not value:
        return "Not specified"
    labels = {
        "ipv4": "IPv4 address",
        "ipv6": "IPv6 address",
        "text": "TXT value",
        "target": "Target",
        "priority": "Priority",
    }
    return "; ".join(
        f"{escape(labels.get(str(key).lower(), str(key).replace('_', ' ').title()))}: "
        f"{escape(str(item))}"
        for key, item in value.items()
    )


_STATUS_COLORS = {
    "COMPLETED": "#1a7f45",
    "APPROVED": "#1a7f45",
    "SUCCEEDED": "#1a7f45",
    "SUBMITTED": "#0a5ad6",
    "PENDING_APPROVAL": "#0a5ad6",
    "READY_TO_EXECUTE": "#0a5ad6",
    "PROCESSING": "#0a5ad6",
    "REJECTED": "#c0392b",
    "FAILED": "#c0392b",
    "NEEDS_RECONCILIATION": "#a6650f",
    "PARTIAL_FAILURE": "#a6650f",
    "CANCELLED": "#636c76",
}
_BRAND_BLUE = "#0a5ad6"
_FONT_STACK = "'Unilever Shilling', Arial, Helvetica, sans-serif"


def _record_details_table(items: list, include_status: bool = False) -> str:
    """Table-based record-change summary — table layout + inline styles are
    used throughout (not <style> blocks or flex/grid) because that's what
    actually renders consistently across Outlook/Gmail/Apple Mail."""
    if not items:
        return "<p style=\"margin:0;color:#636c76;\">No record details available.</p>"

    rows = []
    for item in items:
        action_color = {"CREATE": "#1a7f45", "MODIFY": "#8a6d00", "DELETE": "#c0392b"}.get(item.action, "#636c76")
        details = [f"<strong>TTL:</strong> {item.ttl}s" if item.ttl is not None else ""]
        previous_value = (item.expected_current_value or {}).get("value")
        if item.action in ("MODIFY", "DELETE") and previous_value:
            details.append(f"<strong>Was:</strong> {escape(str(previous_value))}")
        if item.action in ("CREATE", "MODIFY"):
            details.append(f"<strong>Value:</strong> {_format_value(item.new_value)}")
        if include_status:
            status_color = _STATUS_COLORS.get(item.status, "#636c76")
            details.append(
                f"<strong>Result:</strong> "
                f"<span style=\"color:{status_color};font-weight:600;\">{escape(item.status.replace('_', ' ').title())}</span>"
            )
            if item.error_message:
                details.append(f"<strong>Error:</strong> {escape(item.error_message)}")
        detail_html = "<br>".join(d for d in details if d)
        rows.append(
            f"""<tr>
              <td style="padding:10px 12px;border-bottom:1px solid #eef0f4;vertical-align:top;white-space:nowrap;">
                <span style="display:inline-block;padding:2px 8px;border-radius:10px;font-size:11px;font-weight:700;
                  color:#ffffff;background:{action_color};">{escape(item.action)}</span><br>
                <span style="font-size:11px;color:#636c76;font-weight:600;">{escape(item.record_type)}</span>
              </td>
              <td style="padding:10px 12px;border-bottom:1px solid #eef0f4;vertical-align:top;">
                <div style="font-family:ui-monospace,Menlo,Consolas,monospace;font-weight:600;">{escape(item.fqdn)}</div>
                <div style="font-size:12px;color:#636c76;margin-top:4px;">{detail_html}</div>
              </td>
            </tr>"""
        )
    return (
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        'style="border-collapse:collapse;margin-top:8px;border:1px solid #eef0f4;border-radius:8px;overflow:hidden;">'
        + "".join(rows)
        + "</table>"
    )


def _email_message(
    request,
    zone_name: str,
    introduction: str,
    items: list,
    status: str | None = None,
    reason: str | None = None,
    include_item_status: bool = False,
) -> str:
    """Table-based, inline-CSS HTML email — renders cleanly in Outlook/Gmail/
    Apple Mail, which strip <style> blocks and modern CSS (flex/grid)."""
    reference = escape(request.public_reference)
    status_color = _STATUS_COLORS.get(status, _BRAND_BLUE)
    status_badge = (
        f'<span style="display:inline-block;padding:4px 12px;border-radius:999px;font-size:12px;'
        f'font-weight:700;color:#ffffff;background:{status_color};">{escape(status.replace("_", " ").title())}</span>'
        if status
        else ""
    )
    reason_block = (
        f"""<tr><td style="padding:16px 24px 0;">
          <div style="background:#fdecea;border:1px solid #f3c6c0;border-radius:8px;padding:12px 16px;font-size:14px;color:#1b1f24;">
            <strong>Details:</strong> {escape(reason)}
          </div>
        </td></tr>"""
        if reason
        else ""
    )
    return f"""<!DOCTYPE html>
<html>
<body style="margin:0;padding:0;background:#f6f8fa;font-family:{_FONT_STACK};">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f6f8fa;padding:24px 0;">
    <tr><td align="center">
      <table role="presentation" width="600" cellpadding="0" cellspacing="0"
        style="background:#ffffff;border-radius:10px;overflow:hidden;box-shadow:0 1px 3px rgba(16,24,40,0.08);">
        <tr>
          <td style="background:{_BRAND_BLUE};padding:20px 24px;">
            <span style="color:#ffffff;font-size:18px;font-weight:700;">DNS Self-Service</span>
          </td>
        </tr>
        <tr><td style="padding:24px 24px 0;">
          <p style="margin:0 0 4px;font-size:15px;color:#1b1f24;">Hello,</p>
          <p style="margin:0 0 16px;font-size:15px;color:#1b1f24;">{escape(introduction)}</p>
          <table role="presentation" cellpadding="0" cellspacing="0" style="font-size:14px;color:#1b1f24;margin-bottom:12px;">
            <tr><td style="padding:2px 0;"><strong>Request reference:</strong>&nbsp;{reference}</td></tr>
            <tr><td style="padding:2px 0;"><strong>Zone:</strong>&nbsp;{escape(zone_name)}</td></tr>
            {f'<tr><td style="padding:6px 0;"><strong>Status:</strong>&nbsp;{status_badge}</td></tr>' if status else ""}
          </table>
          <p style="margin:16px 0 0;font-size:13px;font-weight:700;color:#636c76;text-transform:uppercase;letter-spacing:0.04em;">
            Requested DNS changes
          </p>
          {_record_details_table(items, include_item_status)}
        </td></tr>
        {reason_block}
        <tr><td style="padding:20px 24px 24px;">
          <p style="margin:0;font-size:13px;color:#636c76;">Regards,<br>Cloud Ops Team</p>
        </td></tr>
        <tr><td style="background:#f6f8fa;padding:14px 24px;border-top:1px solid #eef0f4;">
          <p style="margin:0;font-size:11px;color:#9aa1ab;">
            This is an automated notification from DNS Self-Service. Please do not reply directly to this email.
            Need help? Contact CloudOps.
          </p>
        </td></tr>
      </table>
    </td></tr>
  </table>
</body>
</html>"""


def enqueue_notification(
    session,
    request_id: int,
    event_type: str,
    recipient_email: str | None,
    subject: str,
    message: str,
    idempotency_key: str,
) -> None:
    if not recipient_email:
        logger.warning(
            "notification skipped because role recipient is not configured",
            extra={"request_id": request_id, "action": "notification.recipient_missing", "state": "SKIPPED"},
        )
        return

    statement = pg_insert(NotificationOutbox).values(
        request_id=request_id,
        event_type=event_type,
        recipient_email=recipient_email,
        subject=subject,
        message=message,
        attachments=[],
        idempotency_key=idempotency_key,
        status="PENDING",
        attempt_count=0,
        available_at=datetime.now(timezone.utc),
    )
    session.execute(statement.on_conflict_do_nothing(index_elements=["idempotency_key"]))


def enqueue_submission_notifications(session, request, zone, requires_approval: bool, items: list) -> None:
    request_id = request.id
    reference = request.public_reference
    status = "PENDING_APPROVAL" if requires_approval else request.status
    message = _email_message(
        request,
        zone.zone_name,
        "We have received your request to update the DNS records below.",
        items,
        status,
    )
    if requires_approval:
        message += "<p>Your request is waiting for administrator approval.</p>"
    enqueue_notification(
        session,
        request_id,
        "REQUEST_SUBMITTED",
        _role_email("REQUESTOR"),
        f"{reference} | Request received",
        message,
        f"request:{request_id}:submitted:requestor",
    )
    # Approval-required emails go to the specific resolved approver(s) for this
    # request, not a role-wide mailbox — see enqueue_approval_required_for_users().


def enqueue_approval_required_for_users(
    session, request, zone, notify_users: list, authoritative_user_ids: set[int], items: list
) -> None:
    """One email per resolved approver/visibility recipient, addressed to
    their own mailbox — lets record- and record-type-level approvers (named
    individuals, not a shared role mailbox) actually receive their request."""
    request_id = request.id
    reference = request.public_reference
    for recipient in notify_users:
        can_act = recipient.id in authoritative_user_ids
        introduction = (
            "A DNS change request requires your review and approval."
            if can_act
            else "A DNS change request below involves a record/zone you're associated with — for your "
            "visibility only; another approver is authoritative for this one."
        )
        message = _email_message(request, zone.zone_name, introduction, items, "PENDING_APPROVAL")
        if not can_act:
            message += "<p><em>No action needed from you unless the authoritative approver is unavailable.</em></p>"
        enqueue_notification(
            session,
            request_id,
            "APPROVAL_REQUIRED",
            recipient.email,
            f"{reference} | Approval required" if can_act else f"{reference} | For your visibility",
            message,
            f"request:{request_id}:approval-required:{recipient.id}",
        )


def enqueue_record_approver_notifications(session, zone, fqdn: str, change, current_users: list) -> None:
    """Record-approver change requests aren't tied to a DnsRequest, so they
    can't go through the NotificationOutbox (which requires one) — sent as a
    best-effort direct webhook call instead of the durable retry queue."""
    webhook_url = os.environ.get("LOGIC_APP_WEBHOOK_URL", "").strip()
    if not webhook_url:
        logger.warning(
            "record approver change notification skipped — webhook not configured",
            extra={"action": "notification.webhook_missing", "state": "SKIPPED"},
        )
        return
    subject = f"Approver change requested for {fqdn} in {zone.zone_name}"
    message = (
        f"Hello,<br><br>A change to the approver list for <strong>{escape(fqdn)}</strong> in zone "
        f"<strong>{escape(zone.zone_name)}</strong> has been proposed and needs your sign-off (you're a "
        "current approver for this record).<br><br>"
        + (f"<strong>Comment:</strong> {escape(change.comment)}<br><br>" if change.comment else "")
        + "Review and approve/reject it from the Approvals page.<br><br>Regards,<br>Cloud Ops Team<br><br>"
        "<em>This is an automated notification. Please do not reply.</em>"
    )
    for recipient in current_users:
        try:
            response = requests.post(
                webhook_url, json={"ToEmail": recipient.email, "Subject": subject, "Message": message}, timeout=20
            )
            response.raise_for_status()
        except Exception:
            logger.exception(
                "record approver change notification failed to send",
                extra={"action": "notification.record_approver_change_failed", "state": "FAILED"},
            )


def enqueue_request_decision(
    session, request, zone_name: str, decision: str, items: list, reason: str | None = None
) -> None:
    verb = {"APPROVED": "approved", "REJECTED": "rejected", "CANCELLED": "cancelled"}.get(
        decision, decision.lower()
    )
    request_id = request.id
    reference = request.public_reference
    enqueue_notification(
        session,
        request_id,
        f"REQUEST_{decision}",
        _role_email("REQUESTOR"),
        f"{reference} | Request {verb}",
        _email_message(
            request,
            zone_name,
            f"Your DNS change request has been {verb}.",
            items,
            decision,
            reason,
        ),
        f"request:{request_id}:{decision.lower()}:requestor",
    )


def enqueue_request_result(
    session, request, zone_name: str, status: str, items: list, reason: str | None = None
) -> None:
    request_id = request.id
    reference = request.public_reference
    if status == "COMPLETED":
        event_type = "REQUEST_COMPLETED"
        subject = f"{reference} | DNS changes completed"
        introduction = "The requested DNS changes have been completed successfully."
        roles = ("REQUESTOR",)
    else:
        event_type = "REQUEST_FAILED"
        subject = f"{reference} | DNS request needs attention"
        introduction = "The DNS request needs attention and did not complete successfully."
        roles = ("REQUESTOR", "CLOUDOPS_ADMIN")

    for role in roles:
        enqueue_notification(
            session,
            request_id,
            event_type,
            _role_email(role),
            subject,
            _email_message(
                request,
                zone_name,
                introduction,
                items,
                status,
                reason,
                include_item_status=True,
            ),
            f"request:{request_id}:{status.lower()}:{role.lower()}",
        )


def send_pending_notifications(
    session_factory: sessionmaker,
    limit: int = 100,
    lease_seconds: int = 60,
    request_id: int | None = None,
    event_types: tuple[str, ...] | None = None,
) -> int:
    webhook_url = os.environ.get("LOGIC_APP_WEBHOOK_URL", "").strip()
    if not webhook_url:
        logger.warning(
            "notification delivery is not configured",
            extra={"action": "notification.webhook_missing", "state": "SKIPPED"},
        )
        return 0

    now = datetime.now(timezone.utc)
    sent = 0
    processed = 0
    blocked_requests: set[int] = set()
    while processed < limit:
        now = datetime.now(timezone.utc)
        earlier_notification = aliased(NotificationOutbox)
        has_earlier_unsent = exists(
            select(earlier_notification.id).where(
                earlier_notification.request_id == NotificationOutbox.request_id,
                earlier_notification.id < NotificationOutbox.id,
                earlier_notification.status.in_(
                    ("PENDING", "PROCESSING", "RETRY_PENDING")
                ),
            )
        )
        with session_factory.begin() as session:
            query = (
                select(NotificationOutbox)
                .where(
                    or_(
                        and_(
                            NotificationOutbox.status.in_(("PENDING", "RETRY_PENDING")),
                            NotificationOutbox.available_at <= now,
                        ),
                        and_(
                            NotificationOutbox.status == "PROCESSING",
                            NotificationOutbox.lease_expires_at <= now,
                        ),
                    ),
                    ~has_earlier_unsent,
                )
            )
            if request_id is not None:
                query = query.where(NotificationOutbox.request_id == request_id)
            if event_types is not None:
                query = query.where(NotificationOutbox.event_type.in_(event_types))
            if blocked_requests:
                query = query.where(NotificationOutbox.request_id.not_in(blocked_requests))
            row = session.scalars(
                query.order_by(NotificationOutbox.available_at, NotificationOutbox.id)
                .with_for_update(skip_locked=True)
                .limit(1)
            ).first()
            if row is None:
                break
            lease_token = str(uuid4())
            row.status = "PROCESSING"
            row.lease_token = lease_token
            row.lease_expires_at = now + timedelta(seconds=lease_seconds)
            row.attempt_count += 1
            notification = _ClaimedNotification(
                id=row.id,
                request_id=row.request_id,
                event_type=row.event_type,
                recipient_email=row.recipient_email,
                subject=row.subject,
                message=row.message,
                attachments=row.attachments,
                attempt_count=row.attempt_count,
                lease_token=lease_token,
            )
        processed += 1
        payload = {
            "ToEmail": notification.recipient_email,
            "Subject": notification.subject,
            "Message": notification.message,
        }
        if notification.attachments:
            payload["Attachments"] = notification.attachments
        try:
            response = requests.post(webhook_url, json=payload, timeout=20)
            response.raise_for_status()
        except requests.exceptions.HTTPError as exc:
            error_type = type(exc).__name__
            status_code = exc.response.status_code if exc.response is not None else "unknown"
            error = f"Logic App returned HTTP {status_code}."
            retry_seconds = min(60 * (2 ** min(notification.attempt_count - 1, 10)), 86400)
            next_status = "RETRY_PENDING"
        except requests.exceptions.RequestException as exc:
            error_type = type(exc).__name__
            error = f"Logic App request failed ({type(exc).__name__})."
            retry_seconds = min(60 * (2 ** min(notification.attempt_count - 1, 10)), 86400)
            next_status = "RETRY_PENDING"
        else:
            with session_factory.begin() as session:
                updated = session.execute(
                    update(NotificationOutbox)
                    .where(
                        NotificationOutbox.id == notification.id,
                        NotificationOutbox.status == "PROCESSING",
                        NotificationOutbox.lease_token == notification.lease_token,
                    )
                    .values(status="SENT", lease_expires_at=None, lease_token=None, last_error=None)
                ).rowcount
            if updated:
                sent += 1
                logger.info(
                    "notification delivered: %s to %s (request %s)",
                    notification.event_type, notification.recipient_email, notification.request_id,
                    extra={
                        "request_id": notification.request_id,
                        "operation_id": notification.id,
                        "action": "notification.sent",
                        "state": "SENT",
                        "event_type": notification.event_type,
                        "recipient_email": notification.recipient_email,
                    },
                )
            continue

        with session_factory.begin() as session:
            session.execute(
                update(NotificationOutbox)
                .where(
                    NotificationOutbox.id == notification.id,
                    NotificationOutbox.status == "PROCESSING",
                    NotificationOutbox.lease_token == notification.lease_token,
                )
                .values(
                    status=next_status,
                    lease_expires_at=None,
                    lease_token=None,
                    available_at=datetime.now(timezone.utc) + timedelta(seconds=retry_seconds),
                    last_error=error,
                )
            )
        logger.error(
            "notification delivery failed: %s to %s (request %s)",
            notification.event_type, notification.recipient_email, notification.request_id,
            extra={
                "request_id": notification.request_id,
                "operation_id": notification.id,
                "action": "notification.delivery_failed",
                "state": next_status,
                "event_type": notification.event_type,
                "recipient_email": notification.recipient_email,
                "error_type": error_type,
                "delivery_error": error,
            },
        )
        blocked_requests.add(notification.request_id)

    logger.info(
        "notification batch finished",
        extra={"action": "notification.batch_finished", "state": "COMPLETED", "sent_count": sent},
    )
    return sent


def trigger_submission_notification_delivery(request_id: int) -> None:
    trigger_worker_job(
        "NOTIFICATION_JOB_RUN_URL",
        ["-m", "shared.worker", "--mode", "notifications", "--request-id", str(request_id)],
        {"request_id": request_id},
    )


def trigger_execution_now(request_id: int | None = None) -> None:
    """Fires the worker job in queue mode right away instead of waiting for the
    hourly safety-net scheduler — called right after a request becomes
    READY_TO_EXECUTE (on submit with no approval needed, or on approval)."""
    trigger_worker_job(
        "EXECUTION_JOB_RUN_URL",
        ["-m", "shared.worker", "--mode", "queue"],
        {"request_id": request_id},
    )


def send_approval_reminders(session_factory: sessionmaker) -> int:
    """Re-notifies the authoritative approver(s) of requests that have been
    PENDING_APPROVAL for longer than the configurable reminder interval
    (default 24h, see admin_policies.html) — at most once per interval per
    request. Returns the number of requests reminded."""
    from shared.models.approvals import ApprovalRequest
    from shared.models.requests import DnsRequest
    from shared.models.system import SystemConfig
    from shared.models.zones import DnsZone
    from shared.policy.approval_gate import resolve_approval_gate

    with session_factory() as session:
        interval_row = session.get(SystemConfig, APPROVAL_REMINDER_INTERVAL_CONFIG_KEY)
        try:
            interval_hours = int(interval_row.value) if interval_row else DEFAULT_APPROVAL_REMINDER_INTERVAL_HOURS
        except (TypeError, ValueError):
            interval_hours = DEFAULT_APPROVAL_REMINDER_INTERVAL_HOURS
        cutoff = datetime.now(timezone.utc) - timedelta(hours=interval_hours)

        pending = session.execute(
            select(ApprovalRequest, DnsRequest, DnsZone)
            .join(DnsRequest, DnsRequest.id == ApprovalRequest.request_id)
            .join(DnsZone, DnsZone.id == ApprovalRequest.zone_id)
            .where(
                ApprovalRequest.status == "PENDING",
                or_(
                    ApprovalRequest.last_reminded_at.is_(None),
                    ApprovalRequest.last_reminded_at < cutoff,
                ),
                ApprovalRequest.created_at < cutoff,
            )
        ).all()

        reminded = 0
        now = datetime.now(timezone.utc)
        for approval, request, zone in pending:
            resolution = resolve_approval_gate(session, zone, request.items)
            if not resolution.authoritative_user_ids:
                continue
            from shared.models.auth import User

            recipients = session.execute(
                select(User).where(User.id.in_(resolution.authoritative_user_ids))
            ).scalars().all()
            age_hours = int((now - approval.created_at).total_seconds() // 3600)
            message = _email_message(
                request,
                zone.zone_name,
                f"Reminder: this DNS change request has been awaiting your approval for about {age_hours} hours.",
                request.items,
                "PENDING_APPROVAL",
            )
            for recipient in recipients:
                enqueue_notification(
                    session,
                    request.id,
                    "APPROVAL_REMINDER",
                    recipient.email,
                    f"{request.public_reference} | Reminder: approval still pending",
                    message,
                    f"request:{request.id}:reminder:{now.date().isoformat()}:{recipient.id}",
                )
            approval.last_reminded_at = now
            reminded += 1
        session.commit()
        logger.info(
            "approval reminder batch finished",
            extra={"action": "notification.reminder_batch_finished", "state": "COMPLETED", "reminded_count": reminded},
        )
        return reminded