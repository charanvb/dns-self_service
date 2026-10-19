# DNS Self-Service Automation Platform — Design & Demo Overview

> Audience: client stakeholders / demo & presentation reference.
> For developer-level "where do I change X" detail, see [PROJECT_GUIDE.md](PROJECT_GUIDE.md).

---

## 1. The problem

DNS changes (adding/editing/removing A, AAAA, CNAME, and TXT records) are currently made
directly in Micetro by whoever has access. This creates several risks:

- **No consistent approval trail** — anyone with Micetro access can change production DNS,
  including sensitive zone-apex and SPF/security records, with no second set of eyes.
- **No guardrails** — nothing stops an accidental typo'd TTL, a duplicate record, or a
  conflicting SPF entry from going live.
- **No self-service** — every change request flows through a person with direct Micetro
  access, creating a bottleneck and inconsistent turnaround time.
- **No audit trail** — if a record changes unexpectedly, there's no built-in answer to
  "who changed this, when, and why."

## 2. The solution, in one picture

```mermaid
flowchart LR
    subgraph Requestor
        A[Fill out request form] --> B[Submit]
    end
    B --> C{Validation & Policy Engine}
    C -->|Rejected| D[Blocked — reason shown]
    C -->|Needs approval| E[Zone Admin reviews]
    C -->|Auto-approved| F[Executor]
    E -->|Approve| F
    E -->|Reject| G[Requestor notified]
    F --> H[Micetro DNS API]
    F --> I[(Audit Log)]
    H --> J[Change live in DNS]
```

A web portal sits in front of Micetro. Requestors submit changes through guided forms
(not raw API calls or tickets); the system validates, applies policy, routes for approval
where required, executes safely, and records everything. **Micetro remains the single
source of truth for DNS data** — this platform is a controlled front door to it, not a
replacement.

---

## 3. Roles & permissions

| Role | Can do |
|---|---|
| **Requestor** | Search zones/records, submit CREATE/MODIFY/DELETE requests, track their own request history |
| **Zone Admin** | Everything a Requestor can, plus: approve/reject requests for the specific zones they administer |
| **CloudOps Admin** | Full administrative control: assign zone admins, enable/disable zones for self-service, configure policies & record-type restrictions, set the per-user daily request limit, view the full audit log across the platform |

Access is controlled by role-based permissions enforced on every API call — a Requestor
cannot approve their own request, and a Zone Admin can only approve requests for zones
they've been explicitly assigned.

---

## 4. Guardrails built into the request workflow

1. **Input validation** — FQDN format, zone membership, TTL bounds (60–86400s), and
   record-value shape (valid IPv4/IPv6, printable-ASCII-only TXT content, etc.) per record
   type, before anything is ever sent to Micetro.
2. **Duplicate & conflict detection** — live lookup against Micetro at submission time
   (never a stale cache) to catch "this record already exists" and "two SPF records at the
   same name" before they happen.
3. **Zone apex protection** — changes to the root of a zone (NS/SOA-sensitive) are blocked
   via self-service for every record type except TXT (which legitimately holds SPF/DMARC/
   domain-verification values at the apex).
4. **Policy engine** — administrators can configure, without a code deployment:
   - Zones that always require Zone Admin approval regardless of record type.
   - Record types that are fully blocked or that always require approval.
5. **Per-requestor rate limiting** — a configurable cap (default 2/24h) on how many requests
   a plain Requestor can submit per day; Zone Admins and CloudOps Admins are exempt (they're
   already accountable differently).
6. **Fresh-state conflict check at execution time** — immediately before writing a
   MODIFY/DELETE, the Executor re-reads the live record from Micetro and refuses to proceed
   if it no longer matches what was reviewed/approved (prevents overwriting a change nobody
   signed off on).
7. **Append-only audit log** — every execution attempt, every approval/rejection, and every
   administrative change (zone settings, policy edits, rate limit changes, zone-admin
   assignments) is recorded with who/when/what/old-value/new-value, viewable and filterable
   by CloudOps Admins at `/admin/audit-logs`.

---

## 5. Request lifecycle (state machine)

```mermaid
stateDiagram-v2
    [*] --> SUBMITTED
    SUBMITTED --> VALIDATED: passes validation + policy
    VALIDATED --> PENDING_APPROVAL: policy requires approval
    VALIDATED --> READY_TO_EXECUTE: no approval required
    PENDING_APPROVAL --> READY_TO_EXECUTE: Zone Admin approves
    PENDING_APPROVAL --> REJECTED: Zone Admin rejects
    READY_TO_EXECUTE --> PROCESSING
    PROCESSING --> COMPLETED: all items succeed
    PROCESSING --> FAILED: all items fail
    PROCESSING --> PARTIAL_FAILURE: some items fail
    SUBMITTED --> REJECTED: fails validation/policy
```

A single request can contain multiple record changes (items); each item is tracked and
executed independently, so a multi-record request can partially succeed with clear
per-item status.

---

## 6. Architecture (technical, for the appendix slide)

```mermaid
flowchart TB
    subgraph GCP["Google Cloud Platform"]
    UI["IAP-protected Cloud Run UI service"]
    Scheduler["Cloud Scheduler\n(every 6 hours)"]
    RunAPI["Cloud Run Jobs API"]
    Worker["Inventory-sync Cloud Run Job\n(same image, worker command)"]
    SM["Secret Manager\n(DB creds, Micetro creds, JWT key)"]
        AR["Artifact Registry\n(one Docker image)"]
    end
    subgraph Azure["Azure (existing infra)"]
        PG[(PostgreSQL\ndns_self_service)]
    end
    subgraph OnPrem["Micetro"]
        MIC[("Micetro REST API\n(source of truth for DNS)")]
    end

    User[Browser] -->|HTTPS| UI
    Scheduler -->|OAuth via IAM| RunAPI
    RunAPI --> Worker
    UI -->|VPC egress| PG
    UI -->|HTTPS, live reads + writes| MIC
    Worker -->|VPC egress| PG
    Worker -->|HTTPS| MIC
    UI -.pulls secrets.-> SM
    Worker -.pulls secrets.-> SM
    GH[GitHub Actions] -->|build & push| AR
    GH -->|deploy| UI
    GH -->|refresh Job image| Worker
```

- **UI** — Python/FastAPI service (server-rendered Jinja2 pages + JSON API), protected by IAP.
- **Background work** — one Cloud Run Job has queue, inventory-sync, and request-scoped
  notifications modes. The portal starts the notifications mode after a request is committed;
  the six-hour inventory Scheduler invokes inventory-sync, while DNS execution and completion
  emails run when an operator manually starts queue mode.
- **Database** — PostgreSQL, hosted on Azure (existing infrastructure), reached from GCP via
  private VPC egress. Stores workflow state, users/roles, policy config, and the audit log —
  **not** DNS record data itself.
- **Micetro** — the authoritative DNS system. The platform calls its REST API live for zone/
  record search, duplicate checks, and the actual create/modify/delete operations.
- **CI/CD** — 100% GitHub Actions. No manual deployment steps; every environment change is
  either a Terraform apply or a workflow-triggered container build & deploy.
- **Provider abstraction** — DNS operations go through a generic interface
  (`DNSProvider`/`ZoneDTO`/`RecordDTO`); Micetro is the only implementation today, but the
  design anticipates a future migration (e.g. to GCP Cloud DNS) without rewriting the
  workflow/policy/UI layers.

---

## 7. What's deferred / not yet built (be upfront about this with the client)

- **SSO / enterprise identity integration** — current auth is local username+password
  (bcrypt + JWT session cookie); roles are seeded manually. Designed to be swapped for
  SSO/CIH later without touching the authorization logic.
- **Azure Automation runbook backup** — deferred. Azure DNS zone snapshots to Blob and Azure
  SOA serial updates are implemented in the shared worker; the worker sends request-received
  and execution-status emails through the Logic App webhook.
- **Only A / AAAA / CNAME / TXT record types** are supported today; adding a new type
  (e.g. MX, SRV) is a small, well-defined extension (see PROJECT_GUIDE.md §5) but is not
  done yet.
- **No automated integration tests** against live Micetro/Azure Postgres (only reachable
  from inside GCP's VPC) — covered by unit tests + careful code review instead.

---

## 8. Suggested demo script

1. **Login** as `requestor1` → show the dashboard, explain role-based cards.
2. **Submit a request**: search a zone, add a TXT record, submit → show instant
   validation feedback (e.g. try a duplicate or an invalid value to show guardrails live).
3. **Switch to `zoneadmin1`**: show the Pending Approvals queue, approve the request.
4. **Back to `requestor1`**: show the request detail page updating to COMPLETED, with
   the per-item execution result.
5. **Switch to `cloudopsadmin1`**: tour the admin pages —
   - Manage Zones (self-service on/off, approval requirement toggle)
   - Policies & Limits (record-type restriction demo: block MX, show the rejection message)
   - Audit Logs — filter by action/user/date range, expand a row to show the before/after
     JSON — this is the "who changed what, when, why" story.
6. Close with the architecture diagram (§6) and the deferred-items list (§7) so the client
   has realistic expectations for what's live vs. roadmap.
