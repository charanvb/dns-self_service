"""Add owner-name conflict locks for cross-type DNS incompatibilities.

Revision ID: 0008_name_conflict_key
Revises: 0007_workflow_outbox
Create Date: 2026-10-16
"""
from alembic import op
import sqlalchemy as sa

revision = "0008_name_conflict_key"
down_revision = "0007_workflow_outbox"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("workflow_outbox", sa.Column("name_conflict_key", sa.String(64), nullable=True))
    op.execute(
        "UPDATE workflow_outbox "
        "SET name_conflict_key = 'legacy-owner-lock' "
        "WHERE name_conflict_key IS NULL"
    )
    op.alter_column("workflow_outbox", "name_conflict_key", nullable=False)
    op.drop_index("ix_workflow_outbox_conflict", table_name="workflow_outbox")
    op.create_index(
        "ix_workflow_outbox_conflict",
        "workflow_outbox",
        ["conflict_key", "name_conflict_key", "status"],
    )


def downgrade() -> None:
    op.drop_index("ix_workflow_outbox_conflict", table_name="workflow_outbox")
    op.create_index(
        "ix_workflow_outbox_conflict", "workflow_outbox", ["conflict_key", "status"]
    )
    op.drop_column("workflow_outbox", "name_conflict_key")