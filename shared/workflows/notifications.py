import logging
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import requests
from sqlalchemy import and_, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import sessionmaker

from shared.models.notifications import NotificationOutbox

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


def enqueue_submission_notifications(session, request, zone, requires_approval: bool) -> None:
    request_id = request.id
    approval_text = " It is waiting for administrator approval." if requires_approval else ""
    enqueue_notification(
        session,
        request_id,
        "REQUEST_SUBMITTED",
        _role_email("REQUESTOR"),
        f"DNS request #{request_id} submitted",
        f"DNS request #{request_id} for zone {zone.zone_name} was submitted with status "
        f"{request.status}.{approval_text}",
        f"request:{request_id}:submitted:requestor",
    )
    if requires_approval:
        enqueue_notification(
            session,
            request_id,
            "APPROVAL_REQUIRED",
            _role_email("ZONE_ADMIN"),
            f"DNS request #{request_id} needs approval",
            f"DNS request #{request_id} for zone {zone.zone_name} is waiting for administrator approval.",
            f"request:{request_id}:approval-required",
        )


def enqueue_request_decision(
    session, request_id: int, zone_name: str, decision: str, reason: str | None = None
) -> None:
    approved = decision == "APPROVED"
    verb = "approved" if approved else "rejected"
    message = f"DNS request #{request_id} for zone {zone_name} was {verb}."
    if reason and not approved:
        message += f" Reason: {reason}"
    enqueue_notification(
        session,
        request_id,
        f"REQUEST_{decision}",
        _role_email("REQUESTOR"),
        f"DNS request #{request_id} {verb}",
        message,
        f"request:{request_id}:{decision.lower()}:requestor",
    )


def enqueue_request_result(
    session, request_id: int, zone_name: str, status: str, reason: str | None = None
) -> None:
    if status == "COMPLETED":
        event_type = "REQUEST_COMPLETED"
        subject = f"DNS request #{request_id} completed"
        message = f"DNS request #{request_id} for zone {zone_name} completed successfully."
        roles = ("REQUESTOR",)
    else:
        event_type = "REQUEST_FAILED"
        subject = f"DNS request #{request_id} needs attention"
        message = f"DNS request #{request_id} for zone {zone_name} ended with status {status}."
        if reason:
            message += f" Details: {reason}"
        roles = ("REQUESTOR", "CLOUDOPS_ADMIN")

    for role in roles:
        enqueue_notification(
            session,
            request_id,
            event_type,
            _role_email(role),
            subject,
            message,
            f"request:{request_id}:{status.lower()}:{role.lower()}",
        )


def send_pending_notifications(
    session_factory: sessionmaker,
    limit: int = 100,
    lease_seconds: int = 60,
) -> int:
    webhook_url = os.environ.get("LOGIC_APP_WEBHOOK_URL", "").strip()
    if not webhook_url:
        logger.warning(
            "notification delivery is not configured",
            extra={"action": "notification.webhook_missing", "state": "SKIPPED"},
        )
        return 0

    now = datetime.now(timezone.utc)
    claimed: list[_ClaimedNotification] = []
    with session_factory.begin() as session:
        rows = session.scalars(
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
                )
            )
            .order_by(NotificationOutbox.available_at, NotificationOutbox.id)
            .with_for_update(skip_locked=True)
            .limit(limit)
        ).all()
        for row in rows:
            lease_token = str(uuid4())
            row.status = "PROCESSING"
            row.lease_token = lease_token
            row.lease_expires_at = now + timedelta(seconds=lease_seconds)
            row.attempt_count += 1
            claimed.append(
                _ClaimedNotification(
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
            )

    sent = 0
    for notification in claimed:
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
                    "notification delivered",
                    extra={
                        "request_id": notification.request_id,
                        "operation_id": notification.id,
                        "action": "notification.sent",
                        "state": "SENT",
                        "event_type": notification.event_type,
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
            "notification delivery failed",
            extra={
                "request_id": notification.request_id,
                "operation_id": notification.id,
                "action": "notification.delivery_failed",
                "state": next_status,
                "event_type": notification.event_type,
                "error_type": error_type,
                "delivery_error": error,
            },
        )

    logger.info(
        "notification batch finished",
        extra={"action": "notification.batch_finished", "state": "COMPLETED", "sent_count": sent},
    )
    return sent