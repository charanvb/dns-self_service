import os
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import BackgroundTasks
from sqlalchemy import create_engine, func, select, update
from sqlalchemy.orm import sessionmaker

from shared.database.base import Base
from shared.models.execution import AuditLog, DnsZoneBackup
from shared.models import (
    ApprovalRequest,
    DnsRequest,
    DnsRequestItem,
    DnsRequestReferenceCounter,
    DnsZone,
    NotificationOutbox,
    SystemConfig,
    User,
    WorkflowAttempt,
    WorkflowConflictLock,
    WorkflowOutbox,
    ZoneAdmin,
)
from shared.auth.fastapi_deps import CurrentUser
from shared.models.approvals import ApprovalAction
from ui.app.routes.approvals import approve_request
from ui.app.routes.requests import create_request
from ui.app.schemas.approvals import ApprovalActionIn
from ui.app.schemas.requests import CreateRequestIn, RequestItemIn
from shared.dns_provider.base import RecordDTO
from shared.executor.engine import _execute_one_item
from shared.workflows.queue import (
    StaleWorkflowClaim,
    claim_next_work,
    enqueue_request_items,
    finish_work_attempt,
)
from shared.observability.audit import install_audit_log_export
from shared.workflows.execution import _process_claim
from shared.workflows.notifications import send_pending_notifications
from shared.workflows.references import allocate_request_reference
from shared.workflows.azure_backup import AzureZoneBackupResult
from shared.workflows.zone_backup import ensure_request_zone_backup


@pytest.fixture
def session_factory():
    database_url = os.environ.get("TEST_DATABASE_URL")
    if not database_url:
        pytest.skip("Set TEST_DATABASE_URL to run PostgreSQL workflow integration tests")

    engine = create_engine(database_url, pool_size=5, max_overflow=5)
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    try:
        yield factory
    finally:
        Base.metadata.drop_all(engine)
        engine.dispose()


def _seed_request(factory, records, global_serialization=False, zone_name="example.com", micetro_ref="dnsZones/1"):
    with factory.begin() as session:
        user = User(
            username=f"queue-test-user-{uuid4().hex[:8]}",
            email=f"queue-test-user-{uuid4().hex[:8]}@example.com",
            display_name="Queue Test User",
            password_hash="not-used-in-tests",
        )
        zone = DnsZone(zone_name=zone_name, micetro_ref=micetro_ref, requires_approval=False)
        session.add_all([user, zone])
        session.flush()

        request = DnsRequest(
            requestor_id=user.id,
            zone_id=zone.id,
            public_reference=f"DNS{uuid4().hex[:8].upper()}",
            status="READY_TO_EXECUTE",
        )
        session.add(request)
        session.flush()

        items = [
            DnsRequestItem(
                request_id=request.id,
                action="CREATE",
                record_type=record_type,
                fqdn=fqdn,
                new_value={"ipv4": "192.0.2.1"},
                status="PENDING",
            )
            for fqdn, record_type in records
        ]
        request.items = items
        session.flush()
        enqueue_request_items(session, request, zone)

        if global_serialization:
            session.add(
                SystemConfig(
                    key="dns_global_serialization_enabled",
                    value="true",
                    description="test global serialization",
                )
            )

        return request.id, [item.id for item in items]


def test_request_and_outbox_rows_rollback_together(session_factory):
    class AbortTransaction(Exception):
        pass

    with pytest.raises(AbortTransaction):
        with session_factory.begin() as session:
            user = User(
                username="rollback-user",
                email="rollback-user@example.com",
                display_name="Rollback User",
                password_hash="not-used-in-tests",
            )
            zone = DnsZone(zone_name="rollback.example", micetro_ref="dnsZones/rollback")
            session.add_all([user, zone])
            session.flush()
            request = DnsRequest(
                requestor_id=user.id,
                zone_id=zone.id,
                public_reference="DNS01010002",
                status="READY_TO_EXECUTE",
            )
            session.add(request)
            session.flush()
            item = DnsRequestItem(
                request_id=request.id,
                action="CREATE",
                record_type="A",
                fqdn="host.rollback.example",
                new_value={"ipv4": "192.0.2.1"},
            )
            request.items = [item]
            session.flush()
            enqueue_request_items(session, request, zone)
            raise AbortTransaction

    with session_factory() as session:
        assert session.scalar(select(func.count()).select_from(DnsRequest)) == 0
        assert session.scalar(select(func.count()).select_from(WorkflowOutbox)) == 0


def test_auto_approved_submission_commits_request_and_outbox_together(session_factory, monkeypatch):
    monkeypatch.setenv("NOTIFICATION_REQUESTOR_EMAIL", "requestor@unilever.example")
    with session_factory() as session:
        user = User(
            username="auto-user",
            email="auto-user@example.com",
            display_name="Auto User",
            password_hash="not-used-in-tests",
        )
        zone = DnsZone(
            zone_name="example.com",
            micetro_ref="dnsZones/1",
            requires_approval=False,
        )
        session.add_all([user, zone])
        session.commit()
        zone_id = zone.id
        user_id = user.id

        provider = MagicMock()
        provider.find_records_by_name.return_value = []
        with patch("ui.app.routes.requests.MicetroProvider", return_value=provider):
            result = create_request(
                CreateRequestIn(
                    zone_id=zone_id,
                    items=[
                        RequestItemIn(
                            action="CREATE",
                            record_type="A",
                            fqdn="api.example.com",
                            value={"ipv4": "192.0.2.4"},
                        )
                    ],
                ),
                background_tasks=BackgroundTasks(),
                db=session,
                user=CurrentUser(user_id=user_id, username="auto-user", roles=["CLOUDOPS_ADMIN"]),
            )

        assert result.status == "READY_TO_EXECUTE"
        assert re.fullmatch(r"DNS\d{8,}", result.reference)
        provider.create_record.assert_not_called()

    with session_factory() as session:
        request = session.get(DnsRequest, result.id)
        item = session.scalar(select(DnsRequestItem).where(DnsRequestItem.request_id == result.id))
        event = session.scalar(select(WorkflowOutbox).where(WorkflowOutbox.request_item_id == item.id))
        notification = session.scalar(
            select(NotificationOutbox).where(NotificationOutbox.request_id == result.id)
        )
        assert request.status == "READY_TO_EXECUTE"
        assert item.status == "PENDING"
        assert event.status == "PENDING"
        assert notification.event_type == "REQUEST_SUBMITTED"
        assert notification.recipient_email == "requestor@unilever.example"
        assert notification.subject == f"{request.public_reference} | Request received"
        assert "CREATE" in notification.message
        assert "api.example.com" in notification.message
        assert "300s" in notification.message
        assert "IPv4 address" in notification.message
        assert "192.0.2.4" in notification.message
        assert "Please do not reply" in notification.message


def test_admin_approval_commits_outbox_before_worker_execution(session_factory, monkeypatch):
    monkeypatch.setenv("NOTIFICATION_REQUESTOR_EMAIL", "requestor@unilever.example")
    with session_factory() as session:
        user = User(
            username="approver",
            email="approver@example.com",
            display_name="Approver",
            password_hash="not-used-in-tests",
        )
        zone = DnsZone(zone_name="example.com", micetro_ref="dnsZones/1", requires_approval=True)
        session.add_all([user, zone])
        session.flush()
        request = DnsRequest(
            requestor_id=user.id,
            zone_id=zone.id,
            public_reference="DNS01010003",
            status="PENDING_APPROVAL",
        )
        session.add(request)
        session.flush()
        item = DnsRequestItem(
            request_id=request.id,
            action="CREATE",
            record_type="A",
            fqdn="api.example.com",
            new_value={"ipv4": "192.0.2.4"},
            status="PENDING",
        )
        approval = ApprovalRequest(request_id=request.id, zone_id=zone.id, status="PENDING")
        session.add_all([item, approval, ZoneAdmin(zone_id=zone.id, user_id=user.id)])
        session.commit()
        request_id, approval_id, user_id = request.id, approval.id, user.id

        result = approve_request(
            approval_id,
            BackgroundTasks(),
            ApprovalActionIn(),
            session,
            CurrentUser(user_id=user_id, username="approver", roles=["ZONE_ADMIN"]),
        )
        assert result["queued"] is True
        session.expunge_all()

    with session_factory() as session:
        request = session.get(DnsRequest, request_id)
        item = session.scalar(select(DnsRequestItem).where(DnsRequestItem.request_id == request_id))
        approval = session.get(ApprovalRequest, approval_id)
        action = session.scalar(select(ApprovalAction).where(ApprovalAction.approval_request_id == approval_id))
        event = session.scalar(select(WorkflowOutbox).where(WorkflowOutbox.request_item_id == item.id))
        audit = session.scalar(
            select(AuditLog).where(AuditLog.request_id == request_id, AuditLog.action == "APPROVE_REQUEST")
        )
        notification = session.scalar(
            select(NotificationOutbox).where(NotificationOutbox.request_id == request_id)
        )
        assert request.status == "READY_TO_EXECUTE"
        assert approval.status == "APPROVED"
        assert action.action == "APPROVE"
        assert event.status == "PENDING"
        assert audit is not None
        assert notification.event_type == "REQUEST_APPROVED"


def test_notification_sender_posts_logic_app_contract_and_marks_sent(session_factory, monkeypatch):
    request_id, _ = _seed_request(session_factory, [])
    with session_factory() as session:
        request = session.get(DnsRequest, request_id)
        reference = request.public_reference
    notification = NotificationOutbox(
        request_id=request_id,
        idempotency_key=f"request:{request_id}:submitted:requestor",
        event_type="REQUEST_SUBMITTED",
        recipient_email="requestor@unilever.example",
        subject=f"{reference} | Request received",
        message="Hello,<br><br>We received your request.",
        attachments=[],
    )
    with session_factory.begin() as session:
        session.add(notification)
        session.flush()
        notification_id = notification.id

    monkeypatch.setenv("LOGIC_APP_WEBHOOK_URL", "https://logic-app.example/trigger")
    response = MagicMock()
    with patch("shared.workflows.notifications.requests.post", return_value=response) as post:
        assert send_pending_notifications(session_factory) == 1

    post.assert_called_once_with(
        "https://logic-app.example/trigger",
        json={
            "ToEmail": "requestor@unilever.example",
            "Subject": f"{reference} | Request received",
            "Message": "Hello,<br><br>We received your request.",
        },
        timeout=20,
    )
    with session_factory() as session:
        saved = session.get(NotificationOutbox, notification_id)
        assert saved.status == "SENT"
        assert saved.lease_token is None


def test_notification_sender_delivers_submission_before_completion(session_factory, monkeypatch):
    request_id, _ = _seed_request(session_factory, [])
    with session_factory() as session:
        request = session.get(DnsRequest, request_id)
        reference = request.public_reference
    now = datetime.now(timezone.utc)
    with session_factory.begin() as session:
        session.add_all(
            [
                NotificationOutbox(
                    request_id=request_id,
                    idempotency_key=f"request:{request_id}:submitted:requestor",
                    event_type="REQUEST_SUBMITTED",
                    recipient_email="requestor@unilever.example",
                    subject=f"{reference} | Request received",
                    message="Request received.",
                    available_at=now - timedelta(minutes=1),
                ),
                NotificationOutbox(
                    request_id=request_id,
                    idempotency_key=f"request:{request_id}:completed:requestor",
                    event_type="REQUEST_COMPLETED",
                    recipient_email="requestor@unilever.example",
                    subject=f"{reference} | DNS changes completed",
                    message="Request completed.",
                    available_at=now,
                ),
            ]
        )

    monkeypatch.setenv("LOGIC_APP_WEBHOOK_URL", "https://logic-app.example/trigger")
    responses = [MagicMock(), MagicMock()]
    with patch("shared.workflows.notifications.requests.post", side_effect=responses) as post:
        assert send_pending_notifications(session_factory) == 2

    assert [call.kwargs["json"]["Subject"] for call in post.call_args_list] == [
        f"{reference} | Request received",
        f"{reference} | DNS changes completed",
    ]


def test_submission_notification_run_only_delivers_initial_request_events(session_factory, monkeypatch):
    request_id, _ = _seed_request(session_factory, [])
    with session_factory() as session:
        request = session.get(DnsRequest, request_id)
        reference = request.public_reference
    with session_factory.begin() as session:
        session.add_all(
            [
                NotificationOutbox(
                    request_id=request_id,
                    idempotency_key=f"request:{request_id}:submitted:requestor",
                    event_type="REQUEST_SUBMITTED",
                    recipient_email="requestor@unilever.example",
                    subject=f"{reference} | Request received",
                    message="Request received.",
                    available_at=datetime.now(timezone.utc),
                ),
                NotificationOutbox(
                    request_id=request_id,
                    idempotency_key=f"request:{request_id}:completed:requestor",
                    event_type="REQUEST_COMPLETED",
                    recipient_email="requestor@unilever.example",
                    subject=f"{reference} | DNS changes completed",
                    message="Request completed.",
                    available_at=datetime.now(timezone.utc),
                ),
            ]
        )

    monkeypatch.setenv("LOGIC_APP_WEBHOOK_URL", "https://logic-app.example/trigger")
    response = MagicMock()
    with patch("shared.workflows.notifications.requests.post", return_value=response) as post:
        sent = send_pending_notifications(
            session_factory,
            request_id=request_id,
            event_types=("REQUEST_SUBMITTED", "APPROVAL_REQUIRED"),
        )

    assert sent == 1
    post.assert_called_once()
    assert post.call_args.kwargs["json"]["Subject"] == f"{reference} | Request received"
    with session_factory() as session:
        notifications = session.scalars(
            select(NotificationOutbox)
            .where(NotificationOutbox.request_id == request_id)
            .order_by(NotificationOutbox.id)
        ).all()
        assert [notification.status for notification in notifications] == ["SENT", "PENDING"]


def test_public_request_references_use_a_daily_two_digit_counter(session_factory):
    with session_factory.begin() as session:
        first = allocate_request_reference(session)
        second = allocate_request_reference(session)

    assert first.startswith("DNS")
    assert first[3:9].isdigit()
    assert first.endswith("01")
    assert second == f"{first[:-2]}02"


def test_public_request_reference_grows_past_two_digits_without_a_cap(session_factory):
    # Deliberately uncapped (see shared/workflows/references.py) — past 99/day
    # the sequence just grows to 3+ digits instead of raising/blocking.
    with session_factory.begin() as session:
        session.add(
            DnsRequestReferenceCounter(
                request_date=datetime.now(timezone(timedelta(hours=5, minutes=30))).date(),
                last_number=99,
            )
        )
        session.flush()
        reference = allocate_request_reference(session)

    assert reference.endswith("100")


def test_enqueue_is_idempotent_per_request_item(session_factory):
    request_id, item_ids = _seed_request(session_factory, [("api.example.com", "A")])
    with session_factory.begin() as session:
        request = session.get(DnsRequest, request_id)
        zone = session.get(DnsZone, request.zone_id)
        enqueue_request_items(session, request, zone)

    with session_factory() as session:
        assert session.scalar(
            select(func.count()).select_from(WorkflowOutbox).where(
                WorkflowOutbox.request_item_id == item_ids[0]
            )
        ) == 1


def test_two_workers_cannot_claim_the_same_item(session_factory):
    _seed_request(session_factory, [("api.example.com", "A")])
    barrier = Barrier(2)

    def claim(worker_id):
        barrier.wait(timeout=5)
        return claim_next_work(session_factory, worker_id)

    with ThreadPoolExecutor(max_workers=2) as pool:
        claims = list(pool.map(claim, ["worker-a", "worker-b"]))

    assert sum(result is not None for result in claims) == 1


def test_items_in_same_zone_are_always_serialized(session_factory):
    # Per migration 0012_zone_conflict_key, items are only parallel ACROSS
    # zones now — everything within one zone (even unrelated names/types)
    # runs serially via the always-held zone_conflict_key lock.
    _, item_ids = _seed_request(
        session_factory,
        [
            ("api.example.com", "A"),
            ("API.EXAMPLE.COM.", "A"),
            ("api.example.com", "CNAME"),
            ("mail.example.com", "A"),
        ],
    )

    first = claim_next_work(session_factory, "worker-a")
    assert first is not None
    assert first.operation_id == item_ids[0]
    assert claim_next_work(session_factory, "worker-b") is None


def test_different_zones_can_run_in_parallel(session_factory):
    _, zone_a_items = _seed_request(
        session_factory, [("api.example.com", "A")], zone_name="zone-a.example", micetro_ref="dnsZones/a"
    )
    _, zone_b_items = _seed_request(
        session_factory, [("api.example.com", "A")], zone_name="zone-b.example", micetro_ref="dnsZones/b"
    )

    first = claim_next_work(session_factory, "worker-a")
    second = claim_next_work(session_factory, "worker-b")

    assert first is not None
    assert second is not None
    assert {first.operation_id, second.operation_id} == {zone_a_items[0], zone_b_items[0]}
    assert claim_next_work(session_factory, "worker-c") is None


def test_expired_lease_is_reclaimed_and_stale_fence_cannot_finish(session_factory):
    _seed_request(session_factory, [("api.example.com", "A")])
    old_claim = claim_next_work(session_factory, "worker-a")
    assert old_claim is not None

    expired_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    with session_factory.begin() as session:
        session.execute(
            update(WorkflowOutbox)
            .where(WorkflowOutbox.id == old_claim.outbox_id)
            .values(lease_expires_at=expired_at)
        )
        session.execute(
            update(WorkflowAttempt)
            .where(WorkflowAttempt.attempt_id == old_claim.attempt_id)
            .values(lease_expires_at=expired_at)
        )
        session.execute(
            update(WorkflowConflictLock)
            .where(WorkflowConflictLock.attempt_id == old_claim.attempt_id)
            .values(lease_expires_at=expired_at)
        )

    new_claim = claim_next_work(session_factory, "worker-b")
    assert new_claim is not None
    assert new_claim.fencing_token == old_claim.fencing_token + 1

    with pytest.raises(StaleWorkflowClaim):
        finish_work_attempt(session_factory, old_claim, "COMPLETED")

    finish_work_attempt(session_factory, new_claim, "COMPLETED")
    with session_factory() as session:
        outbox = session.get(WorkflowOutbox, new_claim.outbox_id)
        assert outbox.status == "COMPLETED"


def test_global_serialization_setting_blocks_independent_records(session_factory):
    _seed_request(
        session_factory,
        [("api.example.com", "A"), ("mail.example.com", "A")],
        global_serialization=True,
    )

    assert claim_next_work(session_factory, "worker-a") is not None
    assert claim_next_work(session_factory, "worker-b") is None


def test_disabling_global_serialization_waits_for_existing_global_lease(session_factory):
    _seed_request(
        session_factory,
        [("api.example.com", "A"), ("mail.example.com", "A")],
        global_serialization=True,
    )
    assert claim_next_work(session_factory, "worker-a") is not None

    with session_factory.begin() as session:
        setting = session.get(SystemConfig, "dns_global_serialization_enabled")
        setting.value = "false"

    assert claim_next_work(session_factory, "worker-b") is None


def test_worker_executes_claim_and_records_terminal_state(session_factory):
    request_id, item_ids = _seed_request(session_factory, [("api.example.com", "A")])
    claim = claim_next_work(session_factory, "worker-a")
    provider = MagicMock()
    provider.find_records_by_name.return_value = []

    with (
        patch("shared.workflows.execution.MicetroProvider", return_value=provider),
        patch("shared.workflows.execution.ensure_request_zone_backup") as ensure_backup,
    ):
        _process_claim(claim, session_factory)
    ensure_backup.assert_called_once()

    provider.create_record.assert_called_once()
    with session_factory() as session:
        request = session.get(DnsRequest, request_id)
        item = session.get(DnsRequestItem, item_ids[0])
        outbox = session.scalar(select(WorkflowOutbox).where(WorkflowOutbox.request_item_id == item.id))
        attempts = session.scalars(
            select(WorkflowAttempt).where(WorkflowAttempt.outbox_id == outbox.id)
        ).all()
        assert request.status == "COMPLETED"
        assert item.status == "SUCCEEDED"
        assert outbox.status == "COMPLETED"
        assert len(attempts) == 1 and attempts[0].status == "SUCCEEDED"


def test_backup_failure_prevents_dns_mutation(session_factory):
    request_id, item_ids = _seed_request(session_factory, [("api.example.com", "A")])
    claim = claim_next_work(session_factory, "worker-a")
    provider = MagicMock()

    with (
        patch("shared.workflows.execution.MicetroProvider", return_value=provider),
        patch(
            "shared.workflows.execution.ensure_request_zone_backup",
            side_effect=RuntimeError("Azure snapshot failed"),
        ),
    ):
        _process_claim(claim, session_factory)

    provider.create_record.assert_not_called()
    with session_factory() as session:
        request = session.get(DnsRequest, request_id)
        item = session.get(DnsRequestItem, item_ids[0])
        assert request.status == "FAILED"
        assert item.status == "FAILED"
        assert item.error_message == "Azure snapshot failed"


def test_provider_success_then_worker_crash_does_not_repeat_create(session_factory):
    _seed_request(session_factory, [("api.example.com", "A")])
    first_claim = claim_next_work(session_factory, "worker-a")
    assert first_claim is not None
    provider = MagicMock()
    provider.find_records_by_name.return_value = []
    with session_factory() as session:
        item = session.get(DnsRequestItem, first_claim.operation_id)
        request = session.get(DnsRequest, first_claim.request_id)
        zone = session.get(DnsZone, request.zone_id)
        _execute_one_item(provider, zone, item)

    provider.find_records_by_name.return_value = [
        RecordDTO(
            ref="dnsRecords/created-after-crash",
            zone_ref="dnsZones/1",
            name="api.example.com",
            record_type="A",
            ttl="300",
            data="192.0.2.1",
        )
    ]
    expired_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    with session_factory.begin() as session:
        session.execute(
            update(WorkflowOutbox)
            .where(WorkflowOutbox.id == first_claim.outbox_id)
            .values(lease_expires_at=expired_at)
        )
        session.execute(
            update(WorkflowAttempt)
            .where(WorkflowAttempt.attempt_id == first_claim.attempt_id)
            .values(lease_expires_at=expired_at)
        )
        session.execute(
            update(WorkflowConflictLock)
            .where(WorkflowConflictLock.attempt_id == first_claim.attempt_id)
            .values(lease_expires_at=expired_at)
        )

    second_claim = claim_next_work(session_factory, "worker-b")
    assert second_claim is not None
    with (
        patch("shared.workflows.execution.MicetroProvider", return_value=provider),
        patch("shared.workflows.execution.ensure_request_zone_backup"),
    ):
        _process_claim(second_claim, session_factory)

    provider.create_record.assert_called_once()
    with session_factory() as session:
        outbox = session.get(WorkflowOutbox, second_claim.outbox_id)
        item = session.get(DnsRequestItem, second_claim.operation_id)
        assert outbox.status == "NEEDS_RECONCILIATION"
        assert item.status == "NEEDS_RECONCILIATION"


def test_zone_backup_and_soa_update_are_done_once_per_request(session_factory):
    request_id, _ = _seed_request(session_factory, [])
    with session_factory() as session:
        request = session.get(DnsRequest, request_id)
        zone = session.get(DnsZone, request.zone_id)

    backup_result = AzureZoneBackupResult(
        blob_url="https://backup.blob.core.windows.net/dnsexport/example.json",
        record_set_count=12,
        filename="example.json",
        resource_group="qa-dns-rg",
        soa_record_id="/subscriptions/sub/resourceGroups/qa-dns-rg/providers/Microsoft.Network/dnsZones/example.com/SOA/@",
        soa_serial_old="2026101800",
        soa_serial_new="2026101900",
    )
    with patch("shared.workflows.zone_backup.backup_azure_zone", return_value=backup_result) as backup:
        location = ensure_request_zone_backup(session_factory, request_id, zone)
        second_location = ensure_request_zone_backup(session_factory, request_id, zone)

    assert location == backup_result.blob_url
    assert second_location == location
    backup.assert_called_once_with(zone.zone_name, request.public_reference)
    with session_factory() as session:
        rows = session.scalars(select(DnsZoneBackup).where(DnsZoneBackup.request_id == request_id)).all()
        assert len(rows) == 1
        assert rows[0].status == "COMPLETED"
        assert rows[0].backup_location == backup_result.blob_url
        backup_audit = session.scalar(
            select(AuditLog).where(
                AuditLog.request_id == request_id,
                AuditLog.action == "BACKUP_AZURE_ZONE",
            )
        )
        soa_audit = session.scalar(
            select(AuditLog).where(
                AuditLog.request_id == request_id,
                AuditLog.action == "UPDATE_AZURE_SOA_SERIAL",
            )
        )
        assert backup_audit is not None
        assert soa_audit.entity_id == backup_result.soa_record_id
        assert soa_audit.old_value == {"serial": "2026101800"}
        assert soa_audit.new_value == {"serial": "2026101900"}


def test_audit_log_is_exported_only_after_commit(session_factory, caplog):
    install_audit_log_export()

    with caplog.at_level("INFO", logger="audit"):
        with session_factory.begin() as session:
            session.add(
                AuditLog(
                    action="TEST_WORKFLOW_ACTION",
                    entity_type="workflow_test",
                    entity_id="7",
                    user_id=None,
                    request_id=None,
                )
            )

    emitted = [record for record in caplog.records if record.name == "audit"]
    assert len(emitted) == 1
    assert emitted[0].action == "TEST_WORKFLOW_ACTION"
    assert emitted[0].entity_type == "workflow_test"

    class AbortTransaction(Exception):
        pass

    caplog.clear()
    with caplog.at_level("INFO", logger="audit"):
        with pytest.raises(AbortTransaction):
            with session_factory.begin() as session:
                session.add(
                    AuditLog(
                        action="ROLLED_BACK_ACTION",
                        entity_type="workflow_test",
                        entity_id="8",
                        user_id=None,
                        request_id=None,
                    )
                )
                raise AbortTransaction

    assert not [record for record in caplog.records if record.name == "audit"]