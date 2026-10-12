# DNS Self-Service Portal - Client Demo Guide

## 1. Purpose of This Guide

This guide helps present the portal clearly to client stakeholders:
- What problem it solves.
- How users interact with it.
- What controls protect DNS operations.
- What is already live vs what is planned.

Use this as a talk track during demos and review meetings.

## 2. Business Story in One Minute

Current DNS changes are often operationally risky because change control can be inconsistent.
The portal introduces a governed self-service model:
- Requestors submit DNS changes through guided forms.
- Policies and validation prevent unsafe requests.
- Approvals are enforced where needed.
- Executions are tracked and fully auditable.

Result: faster DNS operations with stronger governance and accountability.

## 3. Portal User Roles (What to Show)

- Requestor:
  - Search zones and records.
  - Submit create/modify/delete requests.
  - Track request status.

- Zone Admin:
  - Review pending requests for assigned zones.
  - Approve or reject with reason.

- CloudOps Admin:
  - Configure zone settings and approval behavior.
  - Manage zone-admin assignments.
  - Maintain policy rules and request limits.
  - Review complete audit history.

## 4. Core Portal Screens and Their Value

1. Login
- Secure role-based entry point.
- Demonstrates session control and access segmentation.

2. Dashboard
- Role-aware landing view.
- Immediate visibility into requests and pending actions.

3. New Request
- Structured form for DNS changes.
- Built-in validation feedback before submission.

4. Requests List and Request Detail
- Lifecycle visibility from submission to final result.
- Per-item status and reason transparency.

5. Approvals Queue (Zone Admin)
- Centralized review screen for pending approvals.
- Clear approve/reject controls.

6. Admin Zones and Policies (CloudOps Admin)
- Toggle zone self-service behavior.
- Configure policy controls for risk handling.

7. Audit Logs (CloudOps Admin)
- Evidence trail for who changed what and when.
- Critical for governance and compliance discussions.

## 5. Recommended Demo Flow (15-20 minutes)

### Step 1: Requestor Journey
1. Login as requestor.
2. Open New Request.
3. Choose zone and create a TXT record request.
4. Show validation by trying an invalid sample first, then correct it.
5. Submit and show status transition.

### Step 2: Approval Journey
1. Login as zone admin.
2. Open pending approvals.
3. Review submitted request.
4. Approve the request.

### Step 3: Execution Outcome
1. Return to requestor account.
2. Open request detail page.
3. Show final status and item-level result.

### Step 4: Governance Journey
1. Login as cloudops admin.
2. Open zone settings and policy pages.
3. Explain configurable controls (approval requirement, restrictions, limits).
4. Open audit logs and filter by action/request.

### Step 5: Architecture Summary Slide
1. Show high-level architecture diagram.
2. Explain that Micetro remains source of truth.
3. Clarify future-ready provider abstraction.

## 6. Talking Points for Client Questions

Q: Does this replace Micetro?
- No. It governs and orchestrates changes to Micetro with workflow and controls.

Q: How do you prevent unsafe updates?
- Validation, policy checks, duplicate/conflict checks, and approval gates.

Q: Can users bypass approvals?
- Not through the portal. Approval logic is policy and role enforced.

Q: How do you investigate incidents?
- Use append-only audit logs and execution history for full traceability.

Q: Can this adapt to another DNS backend later?
- Yes. DNS provider logic is abstracted behind a provider interface.

## 7. Demo Success Criteria

A demo is successful when stakeholders can clearly see:
- Controlled request intake.
- Role-based approval flow.
- Safe execution with status visibility.
- Strong operational governance via auditability.

## 8. What Is Currently In Scope

In scope now:
- Role-based portal for request, approval, and admin.
- DNS request workflow for A/AAAA/CNAME/TXT operations.
- Policy/rate-limit controls.
- Execution and audit logging.

Roadmap/deferred items to communicate transparently:
- SSO/enterprise identity integration.
- Some extended automation integrations.
- Additional record type expansions beyond current support.

## 9. One-Slide Executive Summary (Use in Client Deck)

Problem:
- DNS operations require stronger governance and traceability.

Solution:
- A self-service DNS portal with policy controls, approvals, and auditability.

Outcome:
- Faster request handling, reduced change risk, and improved compliance posture.
