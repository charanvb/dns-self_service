"""Drop VALIDATED and APPROVED from dns_requests.status CHECK constraint — never
assigned anywhere in the app (the flow goes SUBMITTED straight to
PENDING_APPROVAL/READY_TO_EXECUTE), confirmed stale by code review.

Revision ID: 0015_drop_unused_statuses
Revises: 0014_avanade_policy_seed
Create Date: 2026-10-21
"""
from alembic import op

revision = "0015_drop_unused_statuses"
down_revision = "0014_avanade_policy_seed"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_constraint("ck_dns_requests_status", "dns_requests", type_="check")
    op.create_check_constraint(
        "ck_dns_requests_status",
        "dns_requests",
        "status IN ('SUBMITTED', 'VALIDATING', 'REJECTED', 'PENDING_APPROVAL', "
        "'READY_TO_EXECUTE', 'BACKUP_IN_PROGRESS', 'BACKUP_FAILED', 'PROCESSING', "
        "'COMPLETED', 'RETRY_PENDING', 'NEEDS_RECONCILIATION', 'FAILED', 'PARTIAL_FAILURE', "
        "'CANCELLED')",
    )


def downgrade() -> None:
    op.drop_constraint("ck_dns_requests_status", "dns_requests", type_="check")
    op.create_check_constraint(
        "ck_dns_requests_status",
        "dns_requests",
        "status IN ('SUBMITTED', 'VALIDATING', 'REJECTED', 'VALIDATED', 'PENDING_APPROVAL', "
        "'APPROVED', 'READY_TO_EXECUTE', 'BACKUP_IN_PROGRESS', 'BACKUP_FAILED', 'PROCESSING', "
        "'COMPLETED', 'RETRY_PENDING', 'NEEDS_RECONCILIATION', 'FAILED', 'PARTIAL_FAILURE', "
        "'CANCELLED')",
    )
