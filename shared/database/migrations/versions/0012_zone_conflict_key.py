"""Add zone_conflict_key to workflow_outbox (parallel-across-zones execution).

Revision ID: 0012_zone_conflict_key
Revises: 0011_cancel_request_status
Create Date: 2026-10-21
"""
import sqlalchemy as sa
from alembic import op

revision = "0012_zone_conflict_key"
down_revision = "0011_cancel_request_status"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "workflow_outbox",
        sa.Column("zone_conflict_key", sa.String(64), nullable=False, server_default=""),
    )
    op.alter_column("workflow_outbox", "zone_conflict_key", server_default=None)


def downgrade() -> None:
    op.drop_column("workflow_outbox", "zone_conflict_key")
