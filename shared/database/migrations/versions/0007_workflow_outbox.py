"""Add durable workflow outbox and execution ownership tables.

Revision ID: 0007_workflow_outbox
Revises: 0006_seed_default_policy
Create Date: 2026-10-16
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0007_workflow_outbox"
down_revision = "0006_seed_default_policy"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_constraint("ck_dns_requests_status", "dns_requests", type_="check")
    op.create_check_constraint(
        "ck_dns_requests_status",
        "dns_requests",
        "status IN ('SUBMITTED', 'VALIDATING', 'REJECTED', 'VALIDATED', 'PENDING_APPROVAL', "
        "'APPROVED', 'READY_TO_EXECUTE', 'BACKUP_IN_PROGRESS', 'BACKUP_FAILED', 'PROCESSING', "
        "'COMPLETED', 'RETRY_PENDING', 'NEEDS_RECONCILIATION', 'FAILED', 'PARTIAL_FAILURE')",
    )
    op.drop_constraint("ck_dns_request_items_status", "dns_request_items", type_="check")
    op.create_check_constraint(
        "ck_dns_request_items_status",
        "dns_request_items",
        "status IN ('PENDING', 'PROCESSING', 'RETRY_PENDING', 'NEEDS_RECONCILIATION', "
        "'SUCCEEDED', 'FAILED', 'SKIPPED', 'CONFLICT')",
    )

    op.create_table(
        "workflow_outbox",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("event_id", sa.String(36), nullable=False, unique=True),
        sa.Column("event_type", sa.String(64), nullable=False),
        sa.Column("idempotency_key", sa.String(255), nullable=False, unique=True),
        sa.Column("request_id", sa.BigInteger, sa.ForeignKey("dns_requests.id", ondelete="CASCADE"), nullable=False),
        sa.Column(
            "request_item_id",
            sa.BigInteger,
            sa.ForeignKey("dns_request_items.id", ondelete="CASCADE"),
            nullable=False,
            unique=True,
        ),
        sa.Column("conflict_key", sa.String(700), nullable=False),
        sa.Column("payload", postgresql.JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("status", sa.String(32), nullable=False, server_default="PENDING"),
        sa.Column("attempt_count", sa.BigInteger, nullable=False, server_default="0"),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("lease_owner", sa.String(255), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("attempt_id", sa.String(36), nullable=True),
        sa.Column("fencing_token", sa.BigInteger, nullable=False, server_default="0"),
        sa.Column("last_error", sa.Text, nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(
            "status IN ('PENDING', 'PROCESSING', 'RETRY_PENDING', 'COMPLETED', 'FAILED', "
            "'NEEDS_RECONCILIATION', 'CANCELLED')",
            name="ck_workflow_outbox_status",
        ),
    )
    op.create_index("ix_workflow_outbox_ready", "workflow_outbox", ["status", "available_at", "id"])
    op.create_index("ix_workflow_outbox_lease", "workflow_outbox", ["status", "lease_expires_at"])
    op.create_index("ix_workflow_outbox_conflict", "workflow_outbox", ["conflict_key", "status"])

    op.create_table(
        "workflow_attempts",
        sa.Column("attempt_id", sa.String(36), primary_key=True),
        sa.Column("outbox_id", sa.BigInteger, sa.ForeignKey("workflow_outbox.id", ondelete="CASCADE"), nullable=False),
        sa.Column("owner", sa.String(255), nullable=False),
        sa.Column("fencing_token", sa.BigInteger, nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="RUNNING"),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error_message", sa.Text, nullable=True),
        sa.Column("provider_result", postgresql.JSONB, nullable=True),
        sa.CheckConstraint(
            "status IN ('RUNNING', 'SUCCEEDED', 'FAILED', 'AMBIGUOUS', 'ABANDONED')",
            name="ck_workflow_attempts_status",
        ),
    )
    op.create_index("ix_workflow_attempts_outbox_id", "workflow_attempts", ["outbox_id", "started_at"])

    op.create_table(
        "workflow_conflict_locks",
        sa.Column("lock_key", sa.String(700), primary_key=True),
        sa.Column("outbox_id", sa.BigInteger, sa.ForeignKey("workflow_outbox.id", ondelete="CASCADE"), nullable=False),
        sa.Column("attempt_id", sa.String(36), nullable=False),
        sa.Column("owner", sa.String(255), nullable=False),
        sa.Column("fencing_token", sa.BigInteger, nullable=False),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("acquired_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_workflow_conflict_locks_outbox_id", "workflow_conflict_locks", ["outbox_id"])

    system_config = sa.table(
        "system_config",
        sa.column("key", sa.String),
        sa.column("value", sa.String),
        sa.column("description", sa.String),
    )
    op.bulk_insert(
        system_config,
        [
            {
                "key": "dns_global_serialization_enabled",
                "value": "false",
                "description": (
                    "When true, only one DNS operation may execute globally. When false, "
                    "independent record operations can run concurrently while per-record locks remain active."
                ),
            }
        ],
    )


def downgrade() -> None:
    op.execute("DELETE FROM system_config WHERE key = 'dns_global_serialization_enabled'")
    op.drop_index("ix_workflow_conflict_locks_outbox_id", table_name="workflow_conflict_locks")
    op.drop_table("workflow_conflict_locks")
    op.drop_index("ix_workflow_attempts_outbox_id", table_name="workflow_attempts")
    op.drop_table("workflow_attempts")
    op.drop_index("ix_workflow_outbox_conflict", table_name="workflow_outbox")
    op.drop_index("ix_workflow_outbox_lease", table_name="workflow_outbox")
    op.drop_index("ix_workflow_outbox_ready", table_name="workflow_outbox")
    op.drop_table("workflow_outbox")
    op.drop_constraint("ck_dns_request_items_status", "dns_request_items", type_="check")
    op.create_check_constraint(
        "ck_dns_request_items_status",
        "dns_request_items",
        "status IN ('PENDING', 'SUCCEEDED', 'FAILED', 'SKIPPED', 'CONFLICT')",
    )
    op.drop_constraint("ck_dns_requests_status", "dns_requests", type_="check")
    op.create_check_constraint(
        "ck_dns_requests_status",
        "dns_requests",
        "status IN ('SUBMITTED', 'VALIDATING', 'REJECTED', 'VALIDATED', 'PENDING_APPROVAL', "
        "'APPROVED', 'READY_TO_EXECUTE', 'BACKUP_IN_PROGRESS', 'BACKUP_FAILED', 'PROCESSING', "
        "'COMPLETED', 'FAILED', 'PARTIAL_FAILURE')",
    )