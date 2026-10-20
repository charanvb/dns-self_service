# Evaluates a DNS request item against DB-driven rules (dns_policies/policy_rules)
# and zone settings, returning whether it's allowed and/or needs approval.
import re
from dataclasses import dataclass, field

from sqlalchemy.orm import Session

from shared.models.policies import DnsPolicy, PolicyRule
from shared.models.zones import DnsZone
from shared.support import contact_support


@dataclass
class PolicyResult:
    allowed: bool = True
    requires_approval: bool = False
    reasons: list[str] = field(default_factory=list)
    matched_policies: list[str] = field(default_factory=list)
    # Approver roles named by matching record-type/name-pattern rules (e.g.
    # "AVANADE_APPROVER") — used by shared.policy.approval_gate to resolve
    # who's authoritative, on top of this result's allowed/approval verdict.
    approver_roles: set[str] = field(default_factory=set)

    def merge(self, other: "PolicyResult") -> None:
        if not other.allowed:
            self.allowed = False
        if other.requires_approval:
            self.requires_approval = True
        for reason in other.reasons:
            if reason not in self.reasons:
                self.reasons.append(reason)
        for policy in other.matched_policies:
            if policy not in self.matched_policies:
                self.matched_policies.append(policy)
        self.approver_roles |= other.approver_roles


class PolicyEngine:
    """Centralized, DB-driven policy evaluation — business rules live in
    dns_policies/policy_rules, manageable by CLOUDOPS_ADMIN, instead of being
    scattered as hard-coded checks across endpoints."""

    def __init__(self, session: Session):
        self.session = session

    def _active_rules(self) -> list[PolicyRule]:
        return (
            self.session.query(PolicyRule)
            .join(DnsPolicy)
            .filter(DnsPolicy.is_active.is_(True), PolicyRule.is_active.is_(True))
            .all()
        )

    def evaluate_item(
        self, zone: DnsZone, action: str, record_type: str, fqdn: str, value: dict | None = None
    ) -> PolicyResult:
        result = PolicyResult()

        if zone.requires_approval:
            result.requires_approval = True
            result.matched_policies.append("zone_requires_approval")
            result.reasons.append(
                f"Changes to '{zone.zone_name}' always need Zone Admin sign-off — your request has been "
                "sent for review and you'll be notified once it's approved or rejected."
            )

        for rule in self._active_rules():
            if rule.rule_type == "restricted_record_type":
                types = set(rule.config.get("record_types", []))
                if record_type in types:
                    self._apply_rule_outcome(result, rule, f"{record_type} records")
            elif rule.rule_type == "name_pattern_approval":
                pattern = rule.config.get("pattern", "")
                if pattern and re.search(pattern, fqdn, re.IGNORECASE):
                    self._apply_rule_outcome(result, rule, f"'{fqdn}' (matches a restricted name pattern)")
            elif rule.rule_type == "content_pattern_approval" and value:
                # Matches by VALUE content, not name — needed for things like SPF
                # ("v=spf1 ..."), which can live at any name, not a fixed pattern.
                field_name = rule.config.get("field", "text")
                pattern = rule.config.get("pattern", "")
                field_value = str(value.get(field_name, ""))
                if pattern and field_value and re.search(pattern, field_value, re.IGNORECASE):
                    self._apply_rule_outcome(result, rule, f"'{fqdn}' (matches a restricted content pattern)")

        return result

    def _apply_rule_outcome(self, result: PolicyResult, rule: PolicyRule, subject: str) -> None:
        policy_name = rule.policy.name
        approver_role = rule.config.get("approver_role")
        if rule.config.get("action", "REQUIRE_APPROVAL") == "REJECT":
            result.allowed = False
            result.reasons.append(
                f"{subject} aren't allowed through self-service here (policy "
                f"'{policy_name}'). {contact_support('To request this change,')}"
            )
        else:
            result.requires_approval = True
            if approver_role:
                result.approver_roles.add(approver_role)
            approver_label = approver_role.replace("_", " ").title() if approver_role else "Zone Admin"
            result.reasons.append(
                f"{subject} need {approver_label} approval here (policy '{policy_name}') — "
                "your request has been sent for review."
            )
        result.matched_policies.append(policy_name)

    def evaluate_request(self, zone: DnsZone, items) -> PolicyResult:
        """Aggregates per-item results across the whole request — if ANY item
        is disallowed, the whole request is rejected; if ANY item requires
        approval, the whole request needs approval."""
        aggregate = PolicyResult()
        for item in items:
            value = getattr(item, "value", None)
            if value is None:
                value = getattr(item, "new_value", None)
            aggregate.merge(self.evaluate_item(zone, item.action, item.record_type, item.fqdn, value))
        return aggregate
