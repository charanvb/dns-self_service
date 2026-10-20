"""Seed the "Avanade Managed Records" policy: MX (record-type) plus DMARC/DKIM/
Autodiscover (name-pattern) and SPF (content-pattern) all routed to the
AVANADE_APPROVER role.

Revision ID: 0014_avanade_policy_seed
Revises: 0013_rbac_expansion
Create Date: 2026-10-21
"""
import json

import sqlalchemy as sa
from alembic import op

revision = "0014_avanade_policy_seed"
down_revision = "0013_rbac_expansion"
branch_labels = None
depends_on = None

POLICY_NAME = "Avanade Managed Records"


def upgrade() -> None:
    conn = op.get_bind()
    policies_table = sa.table(
        "dns_policies",
        sa.column("id", sa.BigInteger),
        sa.column("name", sa.String),
        sa.column("description", sa.String),
        sa.column("is_active", sa.Boolean),
    )
    policy_id = conn.execute(
        sa.insert(policies_table)
        .values(
            name=POLICY_NAME,
            description=(
                "MX, DMARC, DKIM, SPF, and Autodiscover changes require sign-off from the "
                "Avanade team regardless of zone/record-level approvers."
            ),
            is_active=True,
        )
        .returning(policies_table.c.id)
    ).scalar_one()

    rules = [
        {
            "policy_id": policy_id,
            "rule_type": "restricted_record_type",
            "config": {"record_types": ["MX"], "action": "REQUIRE_APPROVAL", "approver_role": "AVANADE_APPROVER"},
            "is_active": True,
        },
        {
            "policy_id": policy_id,
            "rule_type": "name_pattern_approval",
            "config": {"pattern": r"^_dmarc\.", "action": "REQUIRE_APPROVAL", "approver_role": "AVANADE_APPROVER"},
            "is_active": True,
        },
        {
            "policy_id": policy_id,
            "rule_type": "name_pattern_approval",
            "config": {
                "pattern": r"\._domainkey\.",
                "action": "REQUIRE_APPROVAL",
                "approver_role": "AVANADE_APPROVER",
            },
            "is_active": True,
        },
        {
            "policy_id": policy_id,
            "rule_type": "name_pattern_approval",
            "config": {
                "pattern": r"^autodiscover\.",
                "action": "REQUIRE_APPROVAL",
                "approver_role": "AVANADE_APPROVER",
            },
            "is_active": True,
        },
        {
            "policy_id": policy_id,
            "rule_type": "content_pattern_approval",
            "config": {
                "field": "text",
                "pattern": r"^v=spf1",
                "action": "REQUIRE_APPROVAL",
                "approver_role": "AVANADE_APPROVER",
            },
            "is_active": True,
        },
    ]
    for rule in rules:
        conn.execute(
            sa.text(
                "INSERT INTO policy_rules (policy_id, rule_type, config, is_active) "
                "VALUES (:policy_id, :rule_type, CAST(:config AS JSONB), :is_active)"
            ),
            {**rule, "config": json.dumps(rule["config"])},
        )


def downgrade() -> None:
    conn = op.get_bind()
    conn.execute(
        sa.text("DELETE FROM policy_rules WHERE policy_id IN (SELECT id FROM dns_policies WHERE name = :name)"),
        {"name": POLICY_NAME},
    )
    conn.execute(sa.text("DELETE FROM dns_policies WHERE name = :name"), {"name": POLICY_NAME})
