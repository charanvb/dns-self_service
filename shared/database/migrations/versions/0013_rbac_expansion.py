"""RBAC expansion: record-level + record-type approver roles, approval gate
precedence tracking, record-approver assignment + change-request tables,
approval reminder tracking, and zone Micetro-presence tracking.

Revision ID: 0013_rbac_expansion
Revises: 0012_zone_conflict_key
Create Date: 2026-10-21
"""
import bcrypt
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0013_rbac_expansion"
down_revision = "0012_zone_conflict_key"
branch_labels = None
depends_on = None

TEST_PASSWORD = "Test@12345"

NEW_ROLES = [
    ("RECORD_APPROVER", "Eligible to be assigned as an approver for specific records"),
    ("AVANADE_APPROVER", "Approves record-type/name-pattern-restricted changes (MX, DMARC, DKIM, SPF, Autodiscover)"),
]

TEST_USERS = [
    ("recordapprover1", "recordapprover1@test.local", "Test Record Approver One", "RECORD_APPROVER"),
    ("recordapprover2", "recordapprover2@test.local", "Test Record Approver Two", "RECORD_APPROVER"),
    ("avanadeapprover1", "avanadeapprover1@test.local", "Test Avanade Approver One", "AVANADE_APPROVER"),
    ("avanadeapprover2", "avanadeapprover2@test.local", "Test Avanade Approver Two", "AVANADE_APPROVER"),
]


def upgrade() -> None:
    roles_table = sa.table("roles", sa.column("id", sa.BigInteger), sa.column("name", sa.String), sa.column("description", sa.String))
    conn = op.get_bind()
    op.bulk_insert(roles_table, [{"name": name, "description": desc} for name, desc in NEW_ROLES])

    # ---- approval_requests: which precedence tier decided this request needs approval ----
    op.add_column(
        "approval_requests",
        sa.Column("gate_type", sa.String(30), nullable=False, server_default="ZONE"),
    )
    op.alter_column("approval_requests", "gate_type", server_default=None)
    op.create_check_constraint(
        "ck_approval_requests_gate_type",
        "approval_requests",
        "gate_type IN ('ZONE', 'RECORD', 'RECORD_TYPE_OR_PATTERN')",
    )
    op.add_column("approval_requests", sa.Column("last_reminded_at", sa.DateTime(timezone=True), nullable=True))

    # ---- approval_actions: flags a CloudOps action that bypassed the normal gate ----
    op.add_column(
        "approval_actions",
        sa.Column("is_override", sa.Boolean, nullable=False, server_default=sa.false()),
    )
    op.alter_column("approval_actions", "is_override", server_default=None)

    # ---- dns_zones: track presence in the most recent Micetro sync ----
    op.add_column(
        "dns_zones",
        sa.Column("micetro_status", sa.String(10), nullable=False, server_default="ACTIVE"),
    )
    op.alter_column("dns_zones", "micetro_status", server_default=None)
    op.create_check_constraint(
        "ck_dns_zones_micetro_status", "dns_zones", "micetro_status IN ('ACTIVE', 'MISSING')"
    )
    op.add_column("dns_zones", sa.Column("missing_since", sa.DateTime(timezone=True), nullable=True))

    # ---- record_approvers: specific RECORD_APPROVER-role users assigned to a specific record name ----
    op.create_table(
        "record_approvers",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("zone_id", sa.BigInteger, sa.ForeignKey("dns_zones.id", ondelete="CASCADE"), nullable=False),
        sa.Column("fqdn", sa.String(512), nullable=False),
        sa.Column("user_id", sa.BigInteger, sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("zone_id", "fqdn", "user_id", name="uq_record_approvers_zone_fqdn_user"),
    )
    op.create_index("ix_record_approvers_zone_fqdn", "record_approvers", ["zone_id", "fqdn"])

    # ---- record_approver_change_requests: proposed changes to a record's approver list ----
    op.create_table(
        "record_approver_change_requests",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("zone_id", sa.BigInteger, sa.ForeignKey("dns_zones.id", ondelete="CASCADE"), nullable=False),
        sa.Column("fqdn", sa.String(512), nullable=False),
        sa.Column("proposed_by_id", sa.BigInteger, sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("proposed_user_ids", postgresql.JSONB, nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="PENDING"),
        sa.Column("decided_by_id", sa.BigInteger, sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("is_override", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("comment", sa.Text, nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(
            "status IN ('PENDING', 'APPROVED', 'REJECTED', 'CANCELLED')",
            name="ck_record_approver_change_requests_status",
        ),
    )
    op.create_index(
        "ix_record_approver_change_requests_zone_fqdn", "record_approver_change_requests", ["zone_id", "fqdn"]
    )

    # ---- seed test users for the two new roles ----
    password_hash = bcrypt.hashpw(TEST_PASSWORD.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")
    users_table = sa.table(
        "users",
        sa.column("id", sa.BigInteger),
        sa.column("username", sa.String),
        sa.column("email", sa.String),
        sa.column("display_name", sa.String),
        sa.column("password_hash", sa.String),
    )
    user_roles_table = sa.table(
        "user_roles", sa.column("user_id", sa.BigInteger), sa.column("role_id", sa.BigInteger)
    )
    role_ids = {
        row.name: row.id for row in conn.execute(sa.select(roles_table.c.name, roles_table.c.id)).all()
    }
    for username, email, display_name, role_name in TEST_USERS:
        result = conn.execute(
            sa.insert(users_table)
            .values(username=username, email=email, display_name=display_name, password_hash=password_hash)
            .returning(users_table.c.id)
        )
        user_id = result.scalar_one()
        conn.execute(sa.insert(user_roles_table).values(user_id=user_id, role_id=role_ids[role_name]))


def downgrade() -> None:
    conn = op.get_bind()
    usernames = [u[0] for u in TEST_USERS]
    conn.execute(
        sa.text("DELETE FROM user_roles WHERE user_id IN (SELECT id FROM users WHERE username = ANY(:u))").bindparams(u=usernames)
    )
    conn.execute(sa.text("DELETE FROM users WHERE username = ANY(:u)").bindparams(u=usernames))

    op.drop_table("record_approver_change_requests")
    op.drop_table("record_approvers")
    op.drop_constraint("ck_dns_zones_micetro_status", "dns_zones", type_="check")
    op.drop_column("dns_zones", "missing_since")
    op.drop_column("dns_zones", "micetro_status")
    op.drop_column("approval_actions", "is_override")
    op.drop_column("approval_requests", "last_reminded_at")
    op.drop_constraint("ck_approval_requests_gate_type", "approval_requests", type_="check")
    op.drop_column("approval_requests", "gate_type")
    conn.execute(sa.text("DELETE FROM roles WHERE name = ANY(:names)").bindparams(names=[n for n, _ in NEW_ROLES]))
