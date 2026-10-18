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

Azure backup configuration is non-secret and injected into the shared worker:
`AZURE_TENANT_ID`, `AZURE_MANAGED_IDENTITY_CLIENT_ID`, `AZURE_DNS_SUBSCRIPTION_ID`,
`AZURE_STORAGE_ACCOUNT`, `AZURE_STORAGE_CONTAINER`, and `AZURE_TOKEN_AUDIENCE`.

The shared background Job reads the database, Micetro and Logic App secrets using the existing
application service account. For backup, it obtains a Google ID token from the Cloud Run
metadata server and exchanges it through the configured Azure federated identity. That Azure
identity needs Reader on the DNS subscription to discover the zone resource group, DNS Zone
Contributor on the target DNS zone, and Storage Blob Data Contributor on the target storage
account/container. These Azure role assignments and the federated credential are configured
outside this GCP Terraform project. Cloud Scheduler starts inventory-sync mode through the Cloud
Run API using IAM OAuth; DNS queue processing and notification delivery are started manually.

Role notification recipients are non-secret Terraform settings: requestors and zone admins use
the Unilever address; CloudOps admins use the HCL address. These temporary role-level destinations
can be replaced with each user's SSO email later. The UI stores notification events in PostgreSQL;
only the worker can read the Logic App webhook secret.

Before a queued DNS change, the worker exports the Azure zone and record sets to a timestamped
JSON blob. It then updates and verifies the SOA serial in Micetro before writing the requested
record. If the backup or SOA update fails, the requested record change is not applied.

## Local test users (Phase 3 — local auth only, replaced by CIH/SSO later)

Seeded by migration `0002_add_local_test_users`. All 6 share the same test password `Test@12345`.

| Username | Role |
|---|---|
| `requestor1`, `requestor2` | REQUESTOR |
| `zoneadmin1`, `zoneadmin2` | ZONE_ADMIN |
| `cloudopsadmin1`, `cloudopsadmin2` | CLOUDOPS_ADMIN |

Login via `POST /auth/login {"username": "...", "password": "Test@12345"}` on the UI service — sets an
httpOnly session cookie. `GET /auth/me` returns the current user; `POST /auth/logout` clears the cookie.

