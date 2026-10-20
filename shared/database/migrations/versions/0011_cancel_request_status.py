"""Add CANCELLED status to dns_requests (requestor-initiated cancellation while PENDING_APPROVAL).

Revision ID: 0011_cancel_request_status
Revises: 0010_request_public_reference
Create Date: 2026-10-20
"""
from alembic import op

revision = "0011_cancel_request_status"
down_revision = "0010_request_public_reference"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_constraint("ck_dns_requests_status", "dns_requests", type_="check")
    op.create_check_constraint(
        "ck_dns_requests_status",
        "dns_requests",
        "status IN ('SUBMITTED', 'VALIDATING', 'REJECTED', 'VALIDATED', 'PENDING_APPROVAL', "
        "'APPROVED', 'READY_TO_EXECUTE', 'BACKUP_IN_PROGRESS', 'BACKUP_FAILED', 'PROCESSING', "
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
        "'COMPLETED', 'RETRY_PENDING', 'NEEDS_RECONCILIATION', 'FAILED', 'PARTIAL_FAILURE')",
    )
