"""Add human-readable DNS request references.

Revision ID: 0010_request_public_reference
Revises: 0009_notification_outbox
Create Date: 2026-10-18
"""
import sqlalchemy as sa
from alembic import op

revision = "0010_request_public_reference"
down_revision = "0009_notification_outbox"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "dns_request_reference_counters",
        sa.Column("request_date", sa.Date, primary_key=True),
        sa.Column("last_number", sa.Integer, nullable=False),
    )
    op.add_column("dns_requests", sa.Column("public_reference", sa.String(16), nullable=True))
    op.execute(
        "WITH numbered AS ("
        "  SELECT id, (created_at AT TIME ZONE 'Asia/Kolkata')::date AS request_date, "
        "         ROW_NUMBER() OVER ("
        "           PARTITION BY (created_at AT TIME ZONE 'Asia/Kolkata')::date ORDER BY id"
        "         ) AS day_number "
        "  FROM dns_requests"
        ") "
        "UPDATE dns_requests AS request "
        "SET public_reference = 'DNS' || TO_CHAR(request.created_at AT TIME ZONE 'Asia/Kolkata', 'DDMMYY') "
        "  || LPAD(numbered.day_number::text, 2, '0') "
        "FROM numbered WHERE numbered.id = request.id"
    )
    op.execute(
        "INSERT INTO dns_request_reference_counters (request_date, last_number) "
        "SELECT (created_at AT TIME ZONE 'Asia/Kolkata')::date, COUNT(*)::integer "
        "FROM dns_requests GROUP BY (created_at AT TIME ZONE 'Asia/Kolkata')::date"
    )
    op.alter_column("dns_requests", "public_reference", nullable=False)
    op.create_unique_constraint(
        "uq_dns_requests_public_reference", "dns_requests", ["public_reference"]
    )


def downgrade() -> None:
    op.drop_constraint("uq_dns_requests_public_reference", "dns_requests", type_="unique")
    op.drop_column("dns_requests", "public_reference")
    op.drop_table("dns_request_reference_counters")