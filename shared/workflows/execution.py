import logging
import os
from threading import Event, Thread
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import requests
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from shared.database.session import get_session_factory
from shared.executor.engine import DriftConflictError, _execute_one_item
from shared.micetro.encoding import encode
from shared.micetro.provider import MicetroProvider
from shared.models.approvals import ApprovalRequest
from shared.models.requests import DnsRequest, DnsRequestItem
from shared.models.zones import DnsZone
from shared.workflows.queue import (
    WorkflowClaim,
    claim_next_work,
    finish_work_attempt,
    renew_work_lease,
)
from shared.workflows.zone_backup import ensure_request_zone_backup

logger = logging.getLogger("workflow.execution")


class _LeaseHeartbeat:
    def __init__(self, session_factory: sessionmaker, claim: WorkflowClaim, lease_seconds: int = 300):
        self.session_factory = session_factory
        self.claim = claim
        self.lease_seconds = lease_seconds
        self.interval_seconds = max(5, min(60, lease_seconds // 3))
        self.stop_event = Event()
        self.lease_lost = Event()
        self.thread = Thread(target=self._run, name=f"lease-{claim.attempt_id}", daemon=True)

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        self.thread.join(timeout=self.interval_seconds + 5)

    def _run(self) -> None:
        while not self.stop_event.wait(self.interval_seconds):
            try:
                if not renew_work_lease(self.session_factory, self.claim, self.lease_seconds):
                    self.lease_lost.set()
                    return
            except Exception:
                self.lease_lost.set()
                logger.exception(
                    "workflow lease renewal failed",
                    extra={
                        "request_id": self.claim.request_id,
                        "operation_id": self.claim.operation_id,
                        "attempt_id": self.claim.attempt_id,
                        "worker_id": self.claim.worker_id,
                        "action": "workflow.lease_renewal_failed",
                        "state": "LEASE_AT_RISK",
                    },
                )
                return


def _load_claim_context(claim: WorkflowClaim, session_factory: sessionmaker):
    session = session_factory()
    try:
        request = session.get(DnsRequest, claim.request_id)
        item = session.get(DnsRequestItem, claim.operation_id)
        if request is None or item is None:
            raise RuntimeError("Claim references a missing request or item")
        zone = session.get(DnsZone, request.zone_id)
        if zone is None:
            raise RuntimeError(f"Request {request.id} references a missing zone")
        approval = session.execute(
            select(ApprovalRequest.status).where(ApprovalRequest.request_id == request.id)
        ).scalar_one_or_none()
        if approval is not None and approval != "APPROVED":
            return None
        if request.status not in ("READY_TO_EXECUTE", "PROCESSING"):
            return None
        return zone, item
    finally:
        session.close()


def _retry_preflight(provider: MicetroProvider, zone: DnsZone, item: DnsRequestItem) -> tuple[str | None, str | None]:
    """Only retry when a prior expired attempt left the provider state unchanged."""
    expected = item.expected_current_value or {}
    desired_data = encode(item.record_type, item.new_value or {}) if item.action != "DELETE" else None

    if item.action == "CREATE":
        records = provider.find_records_by_name(
            zone.micetro_ref, fqdn=item.fqdn, record_type=item.record_type, zone_name=zone.zone_name
        )
        same_name = [
            record for record in records
            if record.name.rstrip(".").lower() == item.fqdn.rstrip(".").lower()
        ]
        if any(record.data == desired_data for record in same_name):
            return "NEEDS_RECONCILIATION", "Desired record exists after an incomplete attempt; actor is unknown."
        if same_name:
            return "FAILED", "A conflicting record exists after an incomplete attempt."
        return None, None

    ref = expected.get("ref")
    if not ref:
        return "NEEDS_RECONCILIATION", "Missing before-state reference for an incomplete attempt."
    try:
        current = provider.get_record(ref, zone_name=zone.zone_name)
    except requests.exceptions.HTTPError as exc:
        if exc.response is not None and exc.response.status_code == 404:
            if item.action == "DELETE":
                # Already gone — the incomplete attempt (or a competing
                # request) already achieved the desired end state.
                return None, None
            return "NEEDS_RECONCILIATION", "Record no longer exists after an incomplete attempt; inspect before retrying."
        raise
    expected_value_matches = (
        current.data == expected.get("value")
        and str(current.ttl) == str(expected.get("ttl"))
    )
    if not expected_value_matches:
        return "NEEDS_RECONCILIATION", "Provider state changed after an incomplete attempt; inspect before retrying."
    return None, None


def _process_claim(claim: WorkflowClaim, session_factory: sessionmaker | None = None) -> None:
    session_factory = session_factory or get_session_factory()
    heartbeat = _LeaseHeartbeat(session_factory, claim)
    status = "FAILED"
    error_message = None
    item_status_override = None
    retry_at = None
    heartbeat.start()
    try:
        context = _load_claim_context(claim, session_factory)
        if context is None:
            status = "CANCELLED"
            error_message = "Request is no longer approved for execution."
        else:
            zone, item = context
            provider = MicetroProvider()
            ensure_request_zone_backup(session_factory, claim.request_id, zone)
            if claim.attempt_number > 1:
                retry_status, retry_message = _retry_preflight(provider, zone, item)
                if retry_status:
                    status = retry_status
                    error_message = retry_message
                    item_status_override = "CONFLICT" if retry_status == "FAILED" else None
                else:
                    _execute_one_item(provider, zone, item)
                    status = "COMPLETED"
            else:
                _execute_one_item(provider, zone, item)
                status = "COMPLETED"
    except DriftConflictError as exc:
        status = "FAILED"
        error_message = str(exc)
        item_status_override = "CONFLICT"
    except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as exc:
        logger.exception(
            "DNS provider outcome is uncertain",
            extra={
                "request_id": claim.request_id,
                "operation_id": claim.operation_id,
                "attempt_id": claim.attempt_id,
                "action": "workflow.provider_outcome_uncertain",
                "state": "NEEDS_RECONCILIATION",
                "provider": "micetro",
            },
        )
        status = "NEEDS_RECONCILIATION"
        error_message = str(exc)
    except requests.exceptions.HTTPError as exc:
        status_code = exc.response.status_code if exc.response is not None else None
        if status_code is not None and status_code >= 500:
            state = "NEEDS_RECONCILIATION"
        elif status_code in (408, 429):
            state = "RETRY_PENDING"
            retry_at = datetime.now(timezone.utc) + timedelta(seconds=min(2 ** claim.attempt_number, 300))
        else:
            state = "FAILED"
        status = state
        error_message = str(exc)
    except Exception as exc:
        logger.exception(
            "DNS workflow operation failed",
            extra={
                "request_id": claim.request_id,
                "operation_id": claim.operation_id,
                "attempt_id": claim.attempt_id,
                "action": "workflow.operation_failed",
                "state": "FAILED",
                "provider": "micetro",
            },
        )
        status = "FAILED"
        error_message = str(exc)
    finally:
        heartbeat.stop()

    if heartbeat.lease_lost.is_set():
        logger.warning(
            "worker lost workflow lease; leaving item for recovery",
            extra={
                "request_id": claim.request_id,
                "operation_id": claim.operation_id,
                "attempt_id": claim.attempt_id,
                "worker_id": claim.worker_id,
                "action": "workflow.lease_lost",
                "state": "NEEDS_RECONCILIATION",
            },
        )
        return

    finish_work_attempt(
        session_factory,
        claim,
        status,
        error_message=error_message,
        item_status_override=item_status_override,
        retry_at=retry_at,
    )


def run_queue_batch(
    max_items: int = 20,
    lease_seconds: int = 300,
    session_factory: sessionmaker | None = None,
) -> int:
    session_factory = session_factory or get_session_factory()
    worker_id = f"{os.environ.get('CLOUD_RUN_EXECUTION', 'local')}:{uuid4()}"
    processed = 0
    for _ in range(max_items):
        claim = claim_next_work(session_factory, worker_id, lease_seconds=lease_seconds)
        if claim is None:
            break
        _process_claim(claim, session_factory)
        processed += 1
    logger.info(
        "workflow batch finished",
        extra={"worker_id": worker_id, "action": "workflow.batch_finished", "state": "COMPLETED",
               "outcome": "SUCCESS", "operation_count": processed},
    )
    return processed
