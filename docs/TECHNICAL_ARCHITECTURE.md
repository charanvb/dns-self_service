# DNS Self-Service Platform - Technical Architecture

## 1. Objective

The DNS Self-Service Platform is a controlled front door for DNS record operations.
It allows users to request DNS changes through a governed workflow, while Micetro remains the source of truth for DNS data.

Primary goals:
- Standardize DNS request intake and execution.
- Enforce role-based governance and approval controls.
- Add validation and policy guardrails before changes reach Micetro.
- Keep a complete, append-only audit trail.

## 2. High-Level Architecture

```mermaid
flowchart TB
  User[Portal User] -->|IAP| UI[FastAPI UI service on Cloud Run]
  Scheduler[Cloud Scheduler] -->|OAuth via IAM, every 6 hours| RunAPI[Cloud Run Jobs API]
  RunAPI --> Worker[Inventory-sync Cloud Run Job\n(same image, worker command)]
  UI -->|IAM-authenticated notification-only run| RunAPI

    UI --> DB[(Azure PostgreSQL)]
    UI --> MIC[(Micetro REST API)]
  Worker --> DB
  Worker --> MIC

    GH[GitHub Actions CI/CD] --> AR[Artifact Registry]
  GH --> UI
  GH --> Worker

    Worker --> SM[Google Secret Manager]
```

## 3. Runtime Components

- UI service:
  - Path: ui/app
  - Framework: FastAPI + Jinja2 templates
  - Role: serves web pages and APIs for requests, approvals and admin operations
  - Migrations: `alembic upgrade head` runs as a startup step before the web server starts
    (no separate migration image/job)

- Shared background worker:
  - Path: `shared/worker.py` dispatches queue and inventory-sync modes from one Cloud Run Job
  - The UI triggers a request-scoped notifications mode after request submission; the worker sends
    request-received and approval-required emails, while queue execution sends completion/status emails
  - Manual execution uses `python -m shared.worker --mode queue`; this processes queued DNS
    work, takes a pre-write Azure DNS snapshot to Blob, increments and verifies Azure SOA,
    applies the requested Micetro change, and sends pending Logic App notifications
  - Cloud Scheduler calls the same Job every six hours with an inventory-sync argument override
  - DNS request scheduling is disabled; operators run the Job manually when ready
  - PostgreSQL stores DNS work items, attempts/leases/fencing tokens, conflict locks and
    durable notification records

- Shared domain layer:
  - Path: shared
  - Role: auth, models, database, policy engine, validation, Micetro provider, executor,
    and workflow logic (shared/workflows/) used by the internal endpoints

- Infrastructure as code:
  - Path: terraform
  - Tooling: Terraform (Google provider)
  - Role: Cloud Run UI service and Job, Scheduler, IAM, Secret Manager, Artifact Registry

## 4. Technical Stack

Application:
- Python (Cloud Run runtime aligned to Python 3.12 in deployment)
- FastAPI 0.115.5
- Uvicorn 0.32.1
- SQLAlchemy 2.0.36
- Pydantic 2.10.2
- Jinja2 3.1.4
- Requests 2.32.3

Data and schema:
- Azure PostgreSQL
- Alembic 1.14.0 migrations
- psycopg2-binary 2.9.10

Security and auth:
- bcrypt 4.2.1 for password hashing
- PyJWT 2.10.1 for session token handling
- httpOnly cookie-based sessions

Platform and delivery:
- Google Cloud Run service for the IAP UI and one shared Cloud Run Job for background work
- Google Secret Manager
- Artifact Registry
- Terraform >= 1.5.0, hashicorp/google >= 6.31.0 and < 7.0.0
- GitHub Actions CI/CD pipelines

## 5. Database Architecture

The database stores workflow, governance, and audit data. DNS records are intentionally not cached as full inventory in app tables for request execution logic.

### 5.1 Core Domains and Tables

Identity and RBAC:
- users
- roles
- user_roles

Zone governance:
- dns_zones
- zone_admins

Request workflow:
- dns_requests
- dns_request_items
- approval_requests
- approval_actions

Policy and controls:
- dns_policies
- policy_rules
- system_config

Execution and observability:
- execution_logs
- audit_logs

Operational support:
- dns_sync_state
- dns_zone_backups
- workflow_outbox
- workflow_attempts
- workflow_conflict_locks

### 5.2 Logical ERD

```mermaid
erDiagram
    users ||--o{ user_roles : has
    roles ||--o{ user_roles : assigned

    dns_zones ||--o{ zone_admins : has_admin
    users ||--o{ zone_admins : administers

    users ||--o{ dns_requests : submits
    dns_zones ||--o{ dns_requests : targets
    dns_requests ||--o{ dns_request_items : contains

    dns_requests ||--o{ approval_requests : may_require
    approval_requests ||--o{ approval_actions : records
    users ||--o{ approval_actions : acts

    dns_policies ||--o{ policy_rules : contains

    dns_request_items ||--o{ execution_logs : attempts
    dns_requests ||--o{ audit_logs : related
    users ||--o{ audit_logs : performs

    dns_zones ||--o{ dns_sync_state : sync_scope
    dns_requests ||--o{ dns_zone_backups : backup_scope
    dns_zones ||--o{ dns_zone_backups : zone_scope
```

## 6. End-to-End Workflow

```mermaid
sequenceDiagram
    participant R as Requestor
    participant UI as Portal API
    participant DB as PostgreSQL
    participant M as Micetro
  participant W as Cloud Run Worker Job
  participant AZ as Azure DNS and Blob
  participant LA as Logic App
    participant A as Zone Admin

    R->>UI: Submit request (create/modify/delete)
    UI->>DB: Rate limit + request persist
    UI->>M: Live lookup for duplicate/conflict checks
    UI->>UI: Record-type validation + policy evaluation
    UI->>DB: Commit request, work outbox, and notification outbox
    UI-->>R: Request accepted
    UI->>W: Start targeted notification-only run after response
    W->>DB: Claim request-received/approval event
    W->>LA: Send request-received email

    alt Approval required
        UI->>DB: status=PENDING_APPROVAL + create approval request
        A->>UI: Approve or reject
      UI->>DB: Persist approval action + audit entry; queue work
    else Auto-approved
        UI->>DB: status=READY_TO_EXECUTE
    end

    W->>DB: Claim DNS work (manual queue-mode run)
    W->>AZ: Snapshot zone and record sets to Blob
    W->>AZ: Increment and verify Azure SOA serial
    W->>M: Execute DNS action via provider/executor
    W->>DB: Write execution_logs, request/item status, audit, and result event
    W->>LA: Send completion/failure email
```

Key behavior:
- Validation and policy checks happen before execution; DNS work is asynchronous and worker-driven.
- Modify/Delete actions use fresh Micetro state checks to prevent stale updates.
- Every sensitive action is audit logged.

## 7. Security and Governance Model

Authentication and sessions:
- Local username/password authentication.
- Signed token session in secure, httpOnly cookie.

Authorization:
- REQUESTOR: submit and view own requests.
- ZONE_ADMIN: approve/reject requests for assigned zones.
- CLOUDOPS_ADMIN: full governance controls and audit visibility.

Guardrails:
- Per-record-type validation.
- Zone-level and policy-driven approval rules.
- Configurable request rate limit for requestors.
- Append-only audit records for traceability.

## 8. Data Freshness Strategy

The platform intentionally uses two strategies:
- Zone inventory: cached in dns_zones through inventory sync.
- Record-level actions: read live from Micetro during request validation and execution.

Rationale:
- Zone names are high-volume but low-churn, making cache useful.
- Record-level operations must avoid stale data risk.

## 9. Deployment and Operations

Delivery model:
- Changes are built and deployed via GitHub Actions.
- The UI and the shared background Job use one Docker image and execution code. This environment
  reuses the existing `ul-fs-t-902550-svc01` service account for deployment, UI, worker and
  Scheduler; separate least-privilege identities remain a possible later hardening step.
- UI DB migrations run at UI container startup (`alembic upgrade head`).
- Cloud Scheduler starts inventory-sync mode through the Cloud Run Jobs API using IAM OAuth;
  it does not call the IAP-protected UI.
- DNS requests are written to PostgreSQL by the UI and executed only by a manual worker run.
- Terraform pipeline governs infrastructure drift and updates.

Runtime config and secrets:
- Environment values and credentials are sourced from Secret Manager.
- Infrastructure settings are parameterized through Terraform variables.

## 10. Extensibility

DNS provider abstraction:
- shared/dns_provider/base.py defines provider contract.
- shared/micetro/provider.py is current implementation.
- A future provider (for example, Cloud DNS) can be added without rewriting workflow, policy, or portal layers.

Policy extensibility:
- policy_rules.config is JSONB, allowing new rule variants without schema redesign.

## 11. Non-Goals / Current Boundaries

Current implementation boundaries:
- No SSO integration yet (local auth in place).
- Limited record type support (A, AAAA, CNAME, TXT in current workflow).
- Integration tests against live private infrastructure are constrained by network boundaries.

This architecture is production-oriented for governance and auditability, while preserving flexibility for phased enhancements.
