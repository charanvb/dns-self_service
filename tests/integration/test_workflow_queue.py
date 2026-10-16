import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier

import pytest
from sqlalchemy import create_engine, func, select, update
from sqlalchemy.orm import sessionmaker

from shared.database.base import Base
from shared.models.execution import AuditLog
from shared.models import (
    DnsRequest,
    DnsRequestItem,
    DnsZone,
    SystemConfig,
    User,
    WorkflowAttempt,
    WorkflowConflictLock,
    WorkflowOutbox,
)
from shared.workflows.queue import (
    StaleWorkflowClaim,
    claim_next_work,
    enqueue_request_items,
    finish_work_attempt,
)
from shared.observability.audit import install_audit_log_export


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


def _seed_request(factory, records, global_serialization=False):
    with factory.begin() as session:
        user = User(
            username="queue-test-user",
            email="queue-test-user@example.com",
            display_name="Queue Test User",
            password_hash="not-used-in-tests",
        )
        zone = DnsZone(zone_name="example.com", micetro_ref="dnsZones/1", requires_approval=False)
        session.add_all([user, zone])
        session.flush()

        request = DnsRequest(requestor_id=user.id, zone_id=zone.id, status="READY_TO_EXECUTE")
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
            request = DnsRequest(requestor_id=user.id, zone_id=zone.id, status="READY_TO_EXECUTE")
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


def test_two_workers_cannot_claim_the_same_item(session_factory):
    _seed_request(session_factory, [("api.example.com", "A")])
    barrier = Barrier(2)

    def claim(worker_id):
        barrier.wait(timeout=5)
        return claim_next_work(session_factory, worker_id)

    with ThreadPoolExecutor(max_workers=2) as pool:
        claims = list(pool.map(claim, ["worker-a", "worker-b"]))

    assert sum(result is not None for result in claims) == 1


def test_same_record_is_locked_but_independent_record_can_run(session_factory):
    _seed_request(
        session_factory,
        [
            ("api.example.com", "A"),
            ("API.EXAMPLE.COM.", "A"),
            ("mail.example.com", "A"),
        ],
    )

    first = claim_next_work(session_factory, "worker-a")
    second = claim_next_work(session_factory, "worker-b")

    assert first is not None
    assert second is not None
    assert first.conflict_key != second.conflict_key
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