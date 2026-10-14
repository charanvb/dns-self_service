# DNS Self-Service Automation Platform

Enterprise DNS self-service portal (Micetro-backed today, provider-abstracted for future GCP Cloud DNS migration).

## Repository layout

- `ui/` — Cloud Run web application, the only deployable: one Docker image, one Cloud Run
  service, including all background workflows (triggered via `/internal/workflows/*`)
- `shared/` — domain code used by the UI app (database, auth, models, policy engine, DNS
  provider abstraction, executor, background workflow logic)
- `terraform/` — infrastructure as code (`modules/` + per-environment `environments/dev|test|prod`)
- `tests/` — unit/integration/security tests
- `docs/` — architecture and operational docs

## Status

Core platform is implemented and deployed via CI/CD: auth/RBAC, zone/record search, request
workflow with policy-driven approvals, Micetro execution, inventory sync, and audit logging —
all packed into a single Docker image deployed as one Cloud Run service. Background workflows
run as Cloud Scheduler-triggered internal endpoints on that same service (no Cloud Run Jobs).
See [docs/DESIGN_AND_DEMO.md](docs/DESIGN_AND_DEMO.md) for what's live vs. still deferred.

## Documentation

- [docs/PROJECT_GUIDE.md](docs/PROJECT_GUIDE.md) — how the system works, repo layout, and where to make changes for common tasks (developer-facing).
- [docs/TECHNICAL_ARCHITECTURE.md](docs/TECHNICAL_ARCHITECTURE.md) — detailed technical architecture, DB architecture, workflow, stack, and operations model.
- [docs/CLIENT_PORTAL_DEMO_GUIDE.md](docs/CLIENT_PORTAL_DEMO_GUIDE.md) — client-facing portal walkthrough, demo story, and presentation talk track.
- [docs/DESIGN_AND_DEMO.md](docs/DESIGN_AND_DEMO.md) — architecture, design rationale, and a suggested demo script (client-facing).
- [docs/environment-variables.md](docs/environment-variables.md) — runtime configuration and secrets reference.

## Local development

All testing and deployment happens through GitHub Actions — there is no supported local run/test workflow
(the app depends on an internal-network Azure PostgreSQL instance only reachable from GCP via VPC egress).
