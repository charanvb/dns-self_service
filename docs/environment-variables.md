# Environment variables / configuration

Runtime config is injected via environment variables; secret values are mounted/read from Secret Manager
(never hard-coded, never committed). See `.env.example` for the full variable list.

## Secret Manager secrets (values set out-of-band, Terraform only manages the containers)

| Secret ID | Purpose |
|---|---|
| `db-connection-string` | PostgreSQL connection string (uses the Azure-internal IP, not a hostname — DNS resolution from GCP doesn't work for it) |
| `micetro-api-username` | Micetro QA API user |
| `micetro-api-password` | Micetro QA API password |
| `app-auth-signing-key` | Signing key for local/test auth session tokens (pre-CIH) |
| `logic-app-webhook-url` | Azure Logic App HTTP trigger used by the shared worker to send email notifications |

The shared background Job reads the database, Micetro and Logic App secrets using the existing
application service account. Cloud Scheduler starts inventory-sync mode through the Cloud Run
API using IAM OAuth; DNS queue processing and notification delivery are started manually.

Role notification recipients are non-secret Terraform settings: requestors and zone admins use
the Unilever address; CloudOps admins use the HCL address. These temporary role-level destinations
can be replaced with each user's SSO email later. The UI stores notification events in PostgreSQL;
only the worker can read the Logic App webhook secret.

Azure Automation zone backup (`azure-automation-backup-webhook-url`,
`azure-automation-backup-callback-secret`, `APP_CALLBACK_BASE_URL`) remains deferred.

## Local test users (Phase 3 — local auth only, replaced by CIH/SSO later)

Seeded by migration `0002_add_local_test_users`. All 6 share the same test password `Test@12345`.

| Username | Role |
|---|---|
| `requestor1`, `requestor2` | REQUESTOR |
| `zoneadmin1`, `zoneadmin2` | ZONE_ADMIN |
| `cloudopsadmin1`, `cloudopsadmin2` | CLOUDOPS_ADMIN |

Login via `POST /auth/login {"username": "...", "password": "Test@12345"}` on the UI service — sets an
httpOnly session cookie. `GET /auth/me` returns the current user; `POST /auth/logout` clears the cookie.

