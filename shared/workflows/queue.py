import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import and_, delete, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session, sessionmaker

from shared.models.execution import AuditLog, ExecutionLog
from shared.models.requests import DnsRequest, DnsRequestItem
from shared.models.system import SystemConfig
from shared.models.zones import DnsZone
from shared.workflows.notifications import enqueue_request_result
from shared.models.workflows import WorkflowAttempt, WorkflowConflictLock, WorkflowOutbox
from shared.models.zones import DnsZone
from shared.workflows.keys import dns_conflict_key, dns_name_conflict_key, dns_zone_conflict_key

logger = logging.getLogger("workflow.queue")
_GLOBAL_CONFLICT_KEY = "__DNS_GLOBAL__"
_READY_STATUSES = ("PENDING", "RETRY_PENDING")
_FINISH_STATUSES = ("COMPLETED", "RETRY_PENDING", "FAILED", "NEEDS_RECONCILIATION", "CANCELLED")
_READY_REQUEST_STATUSES = ("READY_TO_EXECUTE", "PROCESSING")
_READY_ITEM_STATUSES = ("PENDING", "PROCESSING", "RETRY_PENDING")
_ACTIVE_ITEM_STATUSES = ("PENDING", "PROCESSING", "RETRY_PENDING")


@dataclass(frozen=True)
class WorkflowClaim:
    outbox_id: int
    request_id: int
    operation_id: int
    attempt_id: str
    worker_id: str
    fencing_token: int
    attempt_number: int
    conflict_key: str
    lease_expires_at: datetime


class StaleWorkflowClaim(RuntimeError):
    pass


class _ConflictLockBusy(Exception):
    pass


def enqueue_request_items(session: Session, request: DnsRequest, zone: DnsZone) -> None:
    """Add one idempotent queue event per request item to the caller's transaction."""
    now = datetime.now(timezone.utc)
    events = [
        {
            "event_id": str(uuid4()),
            "event_type": "DNS_ITEM_EXECUTE",
            "idempotency_key": f"dns-item:{item.id}:v1",
            "request_id": request.id,
            "request_item_id": item.id,
            "conflict_key": dns_conflict_key("micetro", zone.micetro_ref, item.fqdn, item.record_type),
            "name_conflict_key": dns_name_conflict_key("micetro", zone.micetro_ref, item.fqdn),
            "zone_conflict_key": dns_zone_conflict_key("micetro", zone.micetro_ref),
            "payload": {"request_id": request.id, "request_item_id": item.id},
            "status": "PENDING",
            "attempt_count": 0,
            "available_at": now,
            "fencing_token": 0,
            "created_at": now,
            "updated_at": now,
        }
        for item in session.scalars(
            select(DnsRequestItem)
            .where(DnsRequestItem.request_id == request.id)
            .order_by(DnsRequestItem.id)
        ).all()
    ]
    if events:
        statement = pg_insert(WorkflowOutbox).values(events).on_conflict_do_nothing(
            index_elements=["idempotency_key"]
        )
        session.execute(statement)


def _global_serialization_enabled(session: Session) -> bool:
    value = session.scalar(
        select(SystemConfig.value).where(SystemConfig.key == "dns_global_serialization_enabled")
    )
    return value == "true"


def claim_next_work(
    session_factory: sessionmaker,
    worker_id: str,
    lease_seconds: int = 120,
) -> WorkflowClaim | None:
    """Claim one ready item with a DB lease, per-record lock, and fencing token."""
    now = datetime.now(timezone.utc)
    lease_expires_at = now + timedelta(seconds=lease_seconds)
    claim: WorkflowClaim | None = None

    with session_factory() as session:
        try:
            with session.begin():
                global_lock = _global_serialization_enabled(session)
                lock_is_active = select(WorkflowConflictLock.lock_key).where(
                    WorkflowConflictLock.lease_expires_at > now,
                    or_(
                        WorkflowConflictLock.lock_key == WorkflowOutbox.conflict_key,
                        WorkflowConflictLock.lock_key == WorkflowOutbox.name_conflict_key,
                        WorkflowConflictLock.lock_key == WorkflowOutbox.zone_conflict_key,
                        WorkflowConflictLock.lock_key == _GLOBAL_CONFLICT_KEY,
                    ),
                ).exists()
                eligible = or_(
                    WorkflowOutbox.status.in_(_READY_STATUSES),
                    and_(
                        WorkflowOutbox.status == "PROCESSING",
                        WorkflowOutbox.lease_expires_at <= now,
                    ),
                )
                task = session.execute(
                    select(WorkflowOutbox)
                    .join(DnsRequest, DnsRequest.id == WorkflowOutbox.request_id)
                    .join(DnsRequestItem, DnsRequestItem.id == WorkflowOutbox.request_item_id)
                    .where(
                        eligible,
                        WorkflowOutbox.available_at <= now,
                        ~lock_is_active,
                        DnsRequest.status.in_(_READY_REQUEST_STATUSES),
                        DnsRequestItem.status.in_(_READY_ITEM_STATUSES),
                    )
                    .order_by(WorkflowOutbox.available_at, WorkflowOutbox.id)
                    .with_for_update(of=WorkflowOutbox, skip_locked=True)
                    .limit(1)
                ).scalar_one_or_none()
                if task is None:
                    return None

                if task.attempt_id:
                    session.execute(
                        update(WorkflowAttempt)
                        .where(
                            WorkflowAttempt.attempt_id == task.attempt_id,
                            WorkflowAttempt.status == "RUNNING",
                        )
                        .values(
                            status="ABANDONED",
                            completed_at=now,
                            error_message="Lease expired before the previous attempt completed.",
                        )
                    )

                attempt_id = str(uuid4())
                fencing_token = task.fencing_token + 1
                # zone_conflict_key is always held — different zones execute in
                # parallel, but items within the same zone always run serially.
                lock_keys = [task.conflict_key, task.name_conflict_key, task.zone_conflict_key]
                if global_lock:
                    lock_keys.append(_GLOBAL_CONFLICT_KEY)

                for lock_key in sorted(lock_keys):
                    insert_lock = pg_insert(WorkflowConflictLock).values(
                        lock_key=lock_key,
                        outbox_id=task.id,
                        attempt_id=attempt_id,
                        owner=worker_id,
                        fencing_token=fencing_token,
                        lease_expires_at=lease_expires_at,
                        acquired_at=now,
                    )
                    acquired = session.execute(
                        insert_lock.on_conflict_do_update(
                            index_elements=["lock_key"],
                            set_={
                                "outbox_id": task.id,
                                "attempt_id": attempt_id,
                                "owner": worker_id,
                                "fencing_token": fencing_token,
                                "lease_expires_at": lease_expires_at,
                                "acquired_at": now,
                            },
                            where=WorkflowConflictLock.lease_expires_at <= now,
                        ).returning(WorkflowConflictLock.lock_key)
                    ).scalar_one_or_none()
                    if acquired is None:
                        raise _ConflictLockBusy

                task.status = "PROCESSING"
                task.lease_owner = worker_id
                task.lease_expires_at = lease_expires_at
                task.attempt_id = attempt_id
                task.fencing_token = fencing_token
                task.attempt_count += 1
                task.last_error = None
                item = session.get(DnsRequestItem, task.request_item_id)
                request = session.get(DnsRequest, task.request_id)
                item.status = "PROCESSING"
                request.status = "PROCESSING"
                session.add(
                    WorkflowAttempt(
                        attempt_id=attempt_id,
                        outbox_id=task.id,
                        owner=worker_id,
                        fencing_token=fencing_token,
                        status="RUNNING",
                        started_at=now,
                        heartbeat_at=now,
                        lease_expires_at=lease_expires_at,
                    )
                )
                claim = WorkflowClaim(
                    outbox_id=task.id,
                    request_id=task.request_id,
                    operation_id=task.request_item_id,
                    attempt_id=attempt_id,
                    worker_id=worker_id,
                    fencing_token=fencing_token,
                    attempt_number=task.attempt_count,
                    conflict_key=task.conflict_key,
                    lease_expires_at=lease_expires_at,
                )
                # Captured as plain strings (not ORM attribute access) so they're
                # still usable in the log call below after the session closes.
                claimed_reference = request.public_reference
                claimed_fqdn = item.fqdn
                claimed_record_type = item.record_type
                claimed_action = item.action
        except _ConflictLockBusy:
            return None

    if claim:
        logger.info(
            "workflow item claimed: %s %s on %s (request %s)",
            claimed_action, claimed_record_type, claimed_fqdn, claimed_reference,
            extra={
                "request_id": claim.request_id,
                "request_reference": claimed_reference,
                "operation_id": claim.operation_id,
                "attempt_id": claim.attempt_id,
                "worker_id": claim.worker_id,
                "fqdn": claimed_fqdn,
                "record_type": claimed_record_type,
                "action": "workflow.claimed",
                "state": "PROCESSING",
            },
        )
    return claim


def renew_work_lease(session_factory: sessionmaker, claim: WorkflowClaim, lease_seconds: int = 120) -> bool:
    now = datetime.now(timezone.utc)
    lease_expires_at = now + timedelta(seconds=lease_seconds)
    with session_factory.begin() as session:
        task_updated = session.execute(
            update(WorkflowOutbox)
            .where(
                WorkflowOutbox.id == claim.outbox_id,
                WorkflowOutbox.status == "PROCESSING",
                WorkflowOutbox.attempt_id == claim.attempt_id,
                WorkflowOutbox.fencing_token == claim.fencing_token,
            )
            .values(lease_expires_at=lease_expires_at, updated_at=now)
        ).rowcount
        if task_updated != 1:
            return False

        attempt_updated = session.execute(
            update(WorkflowAttempt)
            .where(
                WorkflowAttempt.attempt_id == claim.attempt_id,
                WorkflowAttempt.status == "RUNNING",
                WorkflowAttempt.fencing_token == claim.fencing_token,
            )
            .values(heartbeat_at=now, lease_expires_at=lease_expires_at)
        ).rowcount
        if attempt_updated != 1:
            raise StaleWorkflowClaim(f"Attempt {claim.attempt_id} no longer owns its workflow item")

        session.execute(
            update(WorkflowConflictLock)
            .where(
                WorkflowConflictLock.attempt_id == claim.attempt_id,
                WorkflowConflictLock.fencing_token == claim.fencing_token,
            )
            .values(lease_expires_at=lease_expires_at)
        )

    return True


def finish_work_attempt(
    session_factory: sessionmaker,
    claim: WorkflowClaim,
    status: str,
    error_message: str | None = None,
    provider_result: dict | None = None,
    item_status_override: str | None = None,
    retry_at: datetime | None = None,
) -> None:
    if status not in _FINISH_STATUSES:
        raise ValueError(f"Unsupported workflow finish status: {status}")

    now = datetime.now(timezone.utc)
    attempt_status = {
        "COMPLETED": "SUCCEEDED",
        "RETRY_PENDING": "FAILED",
        "FAILED": "FAILED",
        "NEEDS_RECONCILIATION": "AMBIGUOUS",
        "CANCELLED": "ABANDONED",
    }[status]
    item_status = item_status_override or {
        "COMPLETED": "SUCCEEDED",
        "RETRY_PENDING": "RETRY_PENDING",
        "FAILED": "FAILED",
        "NEEDS_RECONCILIATION": "NEEDS_RECONCILIATION",
        "CANCELLED": "SKIPPED",
    }[status]
    with session_factory.begin() as session:
        task_updated = session.execute(
            update(WorkflowOutbox)
            .where(
                WorkflowOutbox.id == claim.outbox_id,
                WorkflowOutbox.status == "PROCESSING",
                WorkflowOutbox.attempt_id == claim.attempt_id,
                WorkflowOutbox.fencing_token == claim.fencing_token,
            )
            .values(
                status=status,
                lease_owner=None,
                lease_expires_at=None,
                last_error=error_message,
                available_at=retry_at if status == "RETRY_PENDING" and retry_at else WorkflowOutbox.available_at,
                updated_at=now,
            )
        ).rowcount
        if task_updated != 1:
            raise StaleWorkflowClaim(f"Attempt {claim.attempt_id} lost ownership before completion")

        attempt_updated = session.execute(
            update(WorkflowAttempt)
            .where(
                WorkflowAttempt.attempt_id == claim.attempt_id,
                WorkflowAttempt.status == "RUNNING",
                WorkflowAttempt.fencing_token == claim.fencing_token,
            )
            .values(
                status=attempt_status,
                completed_at=now,
                error_message=error_message,
                provider_result=provider_result,
                heartbeat_at=now,
            )
        ).rowcount
        if attempt_updated != 1:
            raise StaleWorkflowClaim(f"Attempt {claim.attempt_id} lost ownership before completion")

        request = session.execute(
            select(DnsRequest).where(DnsRequest.id == claim.request_id).with_for_update()
        ).scalar_one()
        item = session.get(DnsRequestItem, claim.operation_id)
        item.status = item_status
        item.error_message = error_message
        finished_reference = request.public_reference
        finished_fqdn = item.fqdn
        finished_record_type = item.record_type
        finished_item_action = item.action
        session.add(
            ExecutionLog(
                request_item_id=item.id,
                provider="micetro",
                result="SUCCESS" if item_status == "SUCCEEDED" else "FAILURE",
                response_payload=provider_result,
                error_message=error_message,
            )
        )
        session.add(
            AuditLog(
                request_id=request.id,
                action=f"EXECUTE_{item.action}",
                entity_type="dns_request_item",
                entity_id=str(item.id),
                new_value=item.new_value,
                extra={
                    "status": item.status,
                    "fqdn": item.fqdn,
                    "record_type": item.record_type,
                    "attempt_id": claim.attempt_id,
                    "fencing_token": claim.fencing_token,
                },
            )
        )

        request_items = session.scalars(
            select(DnsRequestItem)
            .where(DnsRequestItem.request_id == request.id)
            .order_by(DnsRequestItem.id)
        ).all()
        sibling_statuses = [request_item.status for request_item in request_items]
        if any(state in _ACTIVE_ITEM_STATUSES for state in sibling_statuses):
            request.status = "PROCESSING"
        elif "NEEDS_RECONCILIATION" in sibling_statuses:
            request.status = "NEEDS_RECONCILIATION"
        elif any(state in ("FAILED", "CONFLICT") for state in sibling_statuses):
            request.status = "PARTIAL_FAILURE" if "SUCCEEDED" in sibling_statuses else "FAILED"
        elif all(state in ("SUCCEEDED", "SKIPPED") for state in sibling_statuses):
            request.status = "COMPLETED"

        if request.status in ("COMPLETED", "FAILED", "PARTIAL_FAILURE", "NEEDS_RECONCILIATION"):
            zone = session.get(DnsZone, request.zone_id)
            if zone is not None:
                enqueue_request_result(
                    session,
                    request,
                    zone.zone_name,
                    request.status,
                    request_items,
                    error_message,
                )

        session.execute(
            delete(WorkflowConflictLock).where(
                WorkflowConflictLock.attempt_id == claim.attempt_id,
                WorkflowConflictLock.fencing_token == claim.fencing_token,
            )
        )

    logger.info(
        "workflow item finished: %s %s on %s (request %s) -> %s",
        finished_item_action, finished_record_type, finished_fqdn, finished_reference, status,
        extra={
            "request_id": claim.request_id,
            "request_reference": finished_reference,
            "operation_id": claim.operation_id,
            "attempt_id": claim.attempt_id,
            "worker_id": claim.worker_id,
            "fqdn": finished_fqdn,
            "record_type": finished_record_type,
            "action": "workflow.finished",
            "state": status,
            "outcome": "SUCCESS" if status == "COMPLETED" else "FAILURE",
        },
    )