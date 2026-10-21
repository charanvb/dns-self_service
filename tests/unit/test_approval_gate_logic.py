"""Regression tests for the approval-gate bugs fixed on 2026-10-21:
1. Record-level approvers weren't matched because resolve_approval_gate was
   evaluated against raw/unvalidated input, and fqdn casing wasn't normalized.
2. SPF (and other content-pattern) policies silently skipped DELETE items,
   which carry no .value payload, letting Avanade-restricted deletes auto-approve.

No live DB is needed: DnsZone/DnsPolicy/PolicyRule are plain SQLAlchemy model
instances here (never persisted), and the only session-touching helpers in
approval_gate.py are monkeypatched.
"""
import unittest
from unittest.mock import MagicMock, patch

from shared.models.policies import DnsPolicy, PolicyRule
from shared.models.zones import DnsZone
from shared.policy.approval_gate import GATE_RECORD, GATE_RECORD_TYPE_OR_PATTERN, resolve_approval_gate
from shared.policy.engine import PolicyEngine


def _avanade_rules():
    """Mirrors shared/database/migrations/versions/0014_avanade_policy_seed.py exactly."""
    policy = DnsPolicy(id=1, name="Avanade Managed Records", is_active=True)
    rules = [
        PolicyRule(policy=policy, rule_type="restricted_record_type",
                   config={"record_types": ["MX"], "action": "REQUIRE_APPROVAL", "approver_role": "AVANADE_APPROVER"}),
        PolicyRule(policy=policy, rule_type="name_pattern_approval",
                   config={"pattern": r"^_dmarc\.", "action": "REQUIRE_APPROVAL", "approver_role": "AVANADE_APPROVER"}),
        PolicyRule(policy=policy, rule_type="name_pattern_approval",
                   config={"pattern": r"\._domainkey\.", "action": "REQUIRE_APPROVAL", "approver_role": "AVANADE_APPROVER"}),
        PolicyRule(policy=policy, rule_type="name_pattern_approval",
                   config={"pattern": r"^autodiscover\.", "action": "REQUIRE_APPROVAL", "approver_role": "AVANADE_APPROVER"}),
        PolicyRule(policy=policy, rule_type="content_pattern_approval",
                   config={"field": "text", "pattern": r"^v=spf1", "action": "REQUIRE_APPROVAL", "approver_role": "AVANADE_APPROVER"}),
    ]
    return rules


def _item(action, record_type, fqdn, new_value=None, expected_current_value=None):
    item = MagicMock()
    item.action = action
    item.record_type = record_type
    item.fqdn = fqdn
    item.new_value = new_value
    item.expected_current_value = expected_current_value
    del item.value  # DnsRequestItem has no `.value` attribute, only `.new_value`
    return item


class TestAvanadePolicyEngineMatching(unittest.TestCase):
    """shared.policy.engine.PolicyEngine in isolation — no DB."""

    def setUp(self):
        self.engine = PolicyEngine(MagicMock())
        patcher = patch.object(PolicyEngine, "_active_rules", return_value=_avanade_rules())
        patcher.start()
        self.addCleanup(patcher.stop)
        self.zone = DnsZone(id=1, zone_name="example.com", requires_approval=False)

    def test_mx_create_requires_avanade_approval(self):
        result = self.engine.evaluate_item(self.zone, "CREATE", "MX", "example.com", {"priority": 10, "target": "mail.example.com"})
        self.assertTrue(result.requires_approval)
        self.assertIn("AVANADE_APPROVER", result.approver_roles)

    def test_dmarc_name_pattern_requires_approval(self):
        result = self.engine.evaluate_item(self.zone, "CREATE", "TXT", "_dmarc.example.com", {"text": "v=DMARC1; p=reject"})
        self.assertTrue(result.requires_approval)
        self.assertIn("AVANADE_APPROVER", result.approver_roles)

    def test_spf_create_requires_avanade_approval(self):
        result = self.engine.evaluate_item(self.zone, "CREATE", "TXT", "example.com", {"text": "v=spf1 include:example.com -all"})
        self.assertTrue(result.requires_approval)
        self.assertIn("AVANADE_APPROVER", result.approver_roles)

    def test_unrelated_txt_does_not_require_approval(self):
        result = self.engine.evaluate_item(self.zone, "CREATE", "TXT", "example.com", {"text": "google-site-verification=abc"})
        self.assertFalse(result.requires_approval)


class TestResolveApprovalGateDeleteFallback(unittest.TestCase):
    """The core bug: DELETE items have no .value, so content_pattern_approval
    (SPF) must fall back to the record's previous value to still catch it."""

    def setUp(self):
        self.zone = DnsZone(id=1, zone_name="example.com", requires_approval=False)
        patcher_rules = patch.object(PolicyEngine, "_active_rules", return_value=_avanade_rules())
        patcher_rules.start()
        self.addCleanup(patcher_rules.stop)
        patcher_users = patch(
            "shared.policy.approval_gate._users_with_role",
            side_effect=lambda session, role: {99} if role == "AVANADE_APPROVER" else set(),
        )
        patcher_users.start()
        self.addCleanup(patcher_users.stop)
        patcher_approvers = patch("shared.policy.approval_gate._record_approver_ids", return_value=set())
        patcher_approvers.start()
        self.addCleanup(patcher_approvers.stop)
        patcher_admins = patch("shared.policy.approval_gate._zone_admin_ids", return_value=set())
        patcher_admins.start()
        self.addCleanup(patcher_admins.stop)

    def test_spf_delete_requires_avanade_approval(self):
        item = _item(
            "DELETE", "TXT", "example.com",
            expected_current_value={"ref": "dnsRecords/1", "record_type": "TXT", "ttl": "300",
                                     "value": "v=spf1 include:spf.protection.outlook.com -all"},
        )
        resolution = resolve_approval_gate(MagicMock(), self.zone, [item])
        self.assertTrue(resolution.requires_approval, "SPF DELETE must still require Avanade approval")
        self.assertEqual(resolution.gate_type, GATE_RECORD_TYPE_OR_PATTERN)
        self.assertIn(99, resolution.authoritative_user_ids)

    def test_non_spf_txt_delete_does_not_require_avanade_approval(self):
        item = _item(
            "DELETE", "TXT", "example.com",
            expected_current_value={"ref": "dnsRecords/2", "record_type": "TXT", "ttl": "300",
                                     "value": "google-site-verification=abc123"},
        )
        resolution = resolve_approval_gate(MagicMock(), self.zone, [item])
        self.assertFalse(resolution.requires_approval)

    def test_a_record_delete_does_not_false_positive_on_text_fallback(self):
        # An A record's raw value ("10.0.0.1") must never be matched against
        # the TXT-only "field: text" SPF pattern via the fallback.
        item = _item(
            "DELETE", "A", "server.example.com",
            expected_current_value={"ref": "dnsRecords/3", "record_type": "A", "ttl": "300", "value": "10.0.0.1"},
        )
        resolution = resolve_approval_gate(MagicMock(), self.zone, [item])
        self.assertFalse(resolution.requires_approval)


class TestResolveApprovalGateRecordApproverNormalization(unittest.TestCase):
    """The other half of the bug: record-approver lookups must be case/dot
    normalized so an assigned approver is found regardless of how the fqdn
    was typed (and stored) along the way."""

    def setUp(self):
        self.zone = DnsZone(id=1, zone_name="example.com", requires_approval=False)
        patcher_rules = patch.object(PolicyEngine, "_active_rules", return_value=[])
        patcher_rules.start()
        self.addCleanup(patcher_rules.stop)
        patcher_users = patch("shared.policy.approval_gate._users_with_role", return_value=set())
        patcher_users.start()
        self.addCleanup(patcher_users.stop)
        patcher_admins = patch("shared.policy.approval_gate._zone_admin_ids", return_value=set())
        patcher_admins.start()
        self.addCleanup(patcher_admins.stop)

    def test_record_approver_matched_despite_casing_and_trailing_dot(self):
        # Simulates RecordApprover stored normalized ("api.example.com") while
        # the submitted item's fqdn preserves user-typed case/trailing dot.
        with patch(
            "shared.policy.approval_gate._record_approver_ids",
            side_effect=lambda session, zone_id, fqdn: {7} if fqdn.strip().rstrip(".").lower() == "api.example.com" else set(),
        ):
            item = _item("MODIFY", "A", "API.Example.Com.", new_value={"ipv4": "10.0.0.5"})
            resolution = resolve_approval_gate(MagicMock(), self.zone, [item])
        self.assertTrue(resolution.requires_approval)
        self.assertEqual(resolution.gate_type, GATE_RECORD)
        self.assertIn(7, resolution.authoritative_user_ids)


if __name__ == "__main__":
    unittest.main()
