# Project Guide — DNS Self-Service Automation Platform

This is the developer-facing guide: what each part of the codebase does, how the pieces
fit together at runtime, and **where to make changes** for common tasks. For a client-facing
design/demo document, see [DESIGN_AND_DEMO.md](DESIGN_AND_DEMO.md).

---

## 1. What this system does (one paragraph)

Today, DNS changes (A/AAAA/CNAME/TXT records) in Micetro are made directly by whoever has
Micetro access — no consistent approval trail, no record-type guardrails, no rate limiting.
This platform puts a self-service web portal in front of Micetro: a **requestor** picks a
zone and record, fills a form, and submits; depending on zone/policy settings the request is
queued for execution or first goes to a **zone admin** for approval. A background worker applies
approved changes, and every execution attempt and admin action is written to an **append-only
audit log**. The DNS data itself still lives in Micetro — this system adds a governed workflow
and guardrails in front of it.

---

## 2. Repository layout

```
ui/                    FastAPI web app — IAP-protected Cloud Run service
  app/
    main.py             App entry point — wires up all routers + static files
    middleware.py        Request body size cap
    routes/              One file per API area (auth, zones, requests, approvals, admin, pages)
    schemas/              Pydantic request/response models (one file per route area)
    templates/            Server-rendered Jinja2 HTML pages
    static/css, static/js  Styling + any client-side JS

shared/                Code imported by the UI app (both request-handling routes and the
                       background workflow endpoints) — never import from ui/ here
  auth/                 Password hashing, JWT session tokens, FastAPI auth dependencies
  database/             SQLAlchemy engine/session setup + Alembic migrations
  models/                ORM table definitions (the source of truth for the schema)
  validation/            Per-record-type input validators (FQDN, TTL, record value shape)
  policy/                DB-driven policy engine + per-requestor rate limiting
  dns_provider/          Provider-agnostic DNS interface (ZoneDTO/RecordDTO + abstract base)
  micetro/               The ONE concrete implementation of dns_provider today
  executor/              Applies an approved request's items to Micetro, logs results
  workflows/             Inventory sync, DNS queue and notification delivery; shared/worker.py
                         selects the task mode in one shared Cloud Run Job

terraform/             Infrastructure as code (GCP)
  modules/                Reusable building blocks (Cloud Run service, IAM, secrets, registry)
  environments/dev/       The actual environment — wires modules together with real values

.github/workflows/     CI/CD — every deploy happens here, there is no manual `gcloud` deploy
tests/unit/            Unit tests (pytest) — run automatically on every push/PR
docs/                  This guide + environment variable reference
```

**Golden rule:** the UI service and one background Cloud Run Job share a Docker image.
Domain/workflow logic goes in `shared/`; FastAPI routes, templates and schemas go in `ui/`.
The UI validates live Micetro data and commits requests plus outbox records. After the response,
it starts a request-scoped notification-only Job run; the Job sends the received/approval email
without exposing the webhook secret to the UI. DNS execution remains a separate, manually started
Job mode, and inventory sync is scheduled every six hours.

---

## 3. How a request flows through the system (runtime walkthrough)

```mermaid
sequenceDiagram
    participant U as Requestor (browser)
    participant UI as UI (Cloud Run, FastAPI)
    participant DB as Postgres (Azure)
    participant M as Micetro API
    participant W as Worker (Cloud Run Job)
    participant L as Logic App
    participant ZA as Zone Admin

    U->>UI: POST /api/requests (zone + record items)
    UI->>DB: rate limit check (shared/policy/rate_limit.py)
    UI->>M: live record search / duplicate & SPF checks (shared/micetro/provider.py)
    UI->>UI: per-record-type validation (shared/validation/*)
    UI->>DB: policy evaluation (shared/policy/engine.py)
    UI->>DB: commit request + work/notification outbox rows
    UI-->>U: request accepted
    UI->>W: start request-scoped notification-only run
    W->>DB: claim received/approval notification events
    W->>L: deliver request-received email
    alt zone or policy requires approval
        UI->>DB: status = PENDING_APPROVAL, create ApprovalRequest
        ZA->>UI: GET /api/approvals, review
        ZA->>UI: POST /api/approvals/{id}/approve
        UI->>DB: status = READY_TO_EXECUTE; work already queued
    end
    W->>DB: claim queued DNS item (manual queue-mode run)
    W->>W: snapshot Azure zone; increment and verify Azure SOA serial
    W->>M: create/modify/delete requested DNS record
    W->>DB: persist execution status, audit, and result notification
    W->>L: deliver completion/failure status email
```

Key files for each step:

| Step | File |
|---|---|
| Submit request + validation | [ui/app/routes/requests.py](../ui/app/routes/requests.py) |
| Record-type specific rules (A/AAAA/CNAME/TXT) | [shared/validation/record_types/](../shared/validation/record_types/) |
| Policy / approval-required decision | [shared/policy/engine.py](../shared/policy/engine.py) |
| Per-requestor daily request cap | [shared/policy/rate_limit.py](../shared/policy/rate_limit.py) |
| Approve/reject | [ui/app/routes/approvals.py](../ui/app/routes/approvals.py) |
| Queueing and processing DNS work | [shared/workflows/queue.py](../shared/workflows/queue.py), [shared/workflows/execution.py](../shared/workflows/execution.py) |
| Actually writing to Micetro | [shared/executor/engine.py](../shared/executor/engine.py) |
| Notification outbox and delivery | [shared/workflows/notifications.py](../shared/workflows/notifications.py), [shared/worker.py](../shared/worker.py) |
| Micetro API quirks (relative names, data encoding) | [shared/micetro/provider.py](../shared/micetro/provider.py), [shared/micetro/encoding.py](../shared/micetro/encoding.py) |
| Audit trail | `AuditLog` rows written from executor, approvals, and admin routes; viewed at `/admin/audit-logs` |

---

## 4. Data model (Postgres, via Alembic migrations in `shared/database/migrations/versions/`)

- **users / roles / user_roles** — local username+password auth, 3 fixed roles: `REQUESTOR`,
  `ZONE_ADMIN`, `CLOUDOPS_ADMIN` ([shared/models/auth.py](../shared/models/auth.py)).
- **dns_zones** — a *cache* of Micetro zones (name, ref, `is_active`, `requires_approval`).
  Individual DNS records are **never** stored here — see point 5 below.
- **zone_admins** — which users can approve requests for which zone.
- **dns_requests / dns_request_items** — one submission (`dns_requests`) containing one or
  more record changes (`dns_request_items`), each with its own CREATE/MODIFY/DELETE action
  and status.
- **approval_requests / approval_actions** — the approval decision + who made it.
- **dns_policies / policy_rules** — admin-editable rules (e.g. "reject this record type",
  "always require approval") evaluated by the policy engine.
- **execution_logs** — one row per attempted Micetro API call (supports retries).
- **workflow_outbox / workflow_attempts / workflow_conflict_locks** — durable per-item work,
  attempt IDs, expiring leases, fencing tokens, and record/global conflict locks. Request and
  approval routes enqueue work for the shared worker; DNS execution is not performed in the UI.
- **notification_outbox** — durable, idempotent request-received, approval, and execution-result
  emails. The UI starts a targeted notification-only worker run after submission; DNS result emails
  are queued by the execution worker.
- **dns_zone_backups** — one pre-write Azure DNS JSON snapshot per request, uploaded to the
  configured Blob container; the worker then increments and verifies the Azure SOA serial
  before applying the requested Micetro record change.
- **audit_logs** — append-only who/when/what/why trail for every sensitive action
  (execution, approval, admin change).
- Committed audit rows are also emitted to Cloud Logging as structured JSON with request,
  operation, and attempt identifiers. DNS values and secrets are not copied into these logs.
- **dns_sync_state** — bookkeeping for inventory synchronization.
- **system_config** — small key/value table for admin-tunable settings (currently just the
  rate limit).

### Why DNS records themselves aren't cached in Postgres

Deliberate design decision: zone search is Postgres-backed (zones change rarely, there are
~11k of them), but **record** search, duplicate-detection, and modify/delete always read
**live from Micetro**. This avoids ever acting on stale data — the cost is one extra API
call per request, which is acceptable given DNS change volume.

---

## 5. Where to make changes (common tasks)

### Add a new DNS record type (e.g. MX)
1. Add a validator module: `shared/validation/record_types/mx.py` (see `a.py`/`txt.py` for the pattern).
2. Register it in `shared/validation/registry.py` (`RECORD_TYPE_VALIDATORS` dict).
3. Add its wire-format encoding in `shared/micetro/encoding.py`.
4. Add the corresponding form fields in `ui/app/templates/request_new.html`.
5. No schema migration needed — record type isn't a DB column constraint anywhere outside policy config.

### Add a new policy rule type
1. Add the rule evaluation branch in `shared/policy/engine.py` (`evaluate_item`/`evaluate_request`).
2. Add validation for the rule's `config` shape in `ui/app/routes/admin.py` (`_validate_rule_config`).
3. No migration needed — `policy_rules.config` is a JSONB column, schema-flexible by design.

### Add a new approval/workflow state
1. Add the new status string to the relevant tuple in `shared/models/requests.py`
   (`REQUEST_STATUSES`) or `shared/models/approvals.py`.
2. Add an Alembic migration updating the `CHECK` constraint
   (`shared/database/migrations/versions/`, run `alembic revision -m "..."`).
3. Handle the new status in `shared/executor/engine.py` and/or the relevant route.

### Change what's auditable / add a new AuditLog write
Add an `AuditLog(...)` row at the point of the sensitive action (see existing examples in
`shared/executor/engine.py` and `ui/app/routes/admin.py`/`approvals.py`). Viewer is
`GET /api/admin/audit-logs` + `/admin/audit-logs` page.

### Add a new admin-manageable setting
Follow the pattern in `shared/policy/rate_limit.py` + `ui/app/routes/admin.py`
(`get_rate_limit_setting`/`set_rate_limit_setting`) — store it as a key/value row in
`system_config`, no migration required for new keys.

### Change the DB schema
1. Edit the model in `shared/models/*.py`.
2. `alembic revision --autogenerate -m "describe change"` (from `shared/database/`).
3. Review the generated migration file by hand — autogenerate misses some constraint types.
4. Migrations apply automatically: the container's startup command runs
   `alembic upgrade head` before starting the web server (see `ui/Dockerfile`) — there is no
   manual `alembic upgrade` step and no separate migration job/image.

### Add a new background workflow (e.g. approval-check, notify, monitor)
1. Add the logic in `shared/workflows/` and expose a worker mode in `shared/worker.py`.
2. Persist work in PostgreSQL; do not rely on an in-memory task or a browser request.
3. Add or update the Cloud Run Job and its Scheduler or UI-trigger configuration in Terraform.
4. Add recovery, idempotency and concurrency tests before routing production work to it.
5. The UI and worker can continue sharing the same image; the Job overrides the image command.

### Change the UI look/behavior
- Shared layout: `ui/app/templates/base.html` + `ui/app/static/css/styles.css`.
- Each page is a standalone Jinja2 template with its own inline `<script>` making `fetch()`
  calls to the JSON API — there's no SPA framework/build step by design (keeps the deploy
  simple: just a Python container, no Node build stage).

### Swap or add a DNS backend (e.g. GCP Cloud DNS migration)
Implement `shared/dns_provider/base.py`'s `DNSProvider` ABC (see `shared/micetro/provider.py`
for the reference implementation). Nothing in `ui/` or `shared/executor/` should need to
change — they only depend on the abstract `ZoneDTO`/`RecordDTO` types.

---

## 6. Authentication & roles

- Local username/password only today (bcrypt hash, see `shared/auth/passwords.py`) — no SSO/CIH
  integration yet. Session is a signed JWT in an httpOnly, Secure, SameSite=Lax cookie
  (`shared/auth/tokens.py`, `shared/auth/session.py`), not a server-side session store.
- Three roles, enforced via FastAPI dependencies (`shared/auth/fastapi_deps.py`):
  - `REQUESTOR` — submit/view own requests.
  - `ZONE_ADMIN` — additionally approve/reject requests for zones they administer.
  - `CLOUDOPS_ADMIN` — full admin: manage zone admins, zone settings, policies, rate limit,
    and view all audit logs.
- Test accounts (local/dev only — see [environment-variables.md](environment-variables.md)):
  `requestor1/2`, `zoneadmin1/2`, `cloudopsadmin1/2`, all password `Test@12345`.

---

## 7. Deployment model

Everything deploys through GitHub Actions (`.github/workflows/`) — **there is no supported
local run/test workflow against the real environment**, because the Postgres database is an
Azure-internal instance only reachable from GCP via VPC egress.

| Workflow | Triggers on changes to | What it does |
|---|---|---|
| `ui.yml` | `ui/**`, `shared/**` | Build shared image → push to Artifact Registry → deploy UI service and refresh worker Job image |
| `terraform.yml` | `terraform/**` | `plan` on PRs, `apply` on push to `main` |
| `tests.yml` | any push/PR | Runs `pytest tests/unit` |
| `terraform-import-existing-secrets.yml` | manual only | One-off: bring hand-created secrets under Terraform management |

Migrations run at UI container startup (see above). Cloud Scheduler starts the inventory-sync
Cloud Run Job directly through the Cloud Run API using IAM OAuth; it does not call the UI or
pass through IAP. The Job runs every six hours. The UI can also start the same Job in a targeted
notification-only mode after a request commits. DNS queue execution is enqueued by request and
approval routes but remains manually started; no execution Scheduler trigger is enabled.

Infrastructure (`terraform/modules/`): Artifact Registry (image repo), Secret Manager
(secret *containers* only — values are set by hand via `gcloud secrets versions add`, never
committed), the Cloud Run UI service, inventory and request-execution Jobs, and their Cloud
Scheduler triggers.
By current environment choice, the deployment, UI, worker and Scheduler all reuse the
existing `ul-fs-t-902550-svc01` service account.

---

## 8. Known environment gotchas (read before debugging from scratch)

- Local dev machines may only have newer Python (3.14) installed; Cloud Run containers run
  **Python 3.12**. Importing `shared.executor.engine` (or anything that pulls in
  `shared.models.approvals`) can crash locally under 3.14 + SQLAlchemy 2.0.36 with a typing
  error — this is an environment gap, not an app bug. Validate via code review + CI.
- There is only one Docker image (`ui/Dockerfile`) and one `requirements.txt`
  (`ui/requirements.txt`) now — any new third-party dependency `shared/` code needs just goes
  there.
- Micetro's `DNSRecord.name` field is **relative** to the zone, not a full FQDN — always go
  through `shared/micetro/provider.py`'s `_to_fqdn`-backed methods.
- `DNS_App_notes.txt` at the repo root contains **raw credentials and a live Azure AD JWT** —
  this file should not be committed to a public or widely-shared repo; treat it as a secret
  and rotate anything in it that's genuinely live.

---

## 9. Testing

- `tests/unit/` — pytest unit tests, run automatically by `tests.yml` on every push/PR.
- No integration tests against live Micetro/Azure Postgres exist today (by design — those
  systems aren't reachable outside GCP's VPC).
- When adding a new validator/policy rule, add a corresponding unit test in
  `tests/unit/test_dns_fixes.py` or a new file following that pattern.
