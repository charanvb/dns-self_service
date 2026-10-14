# shared/

Domain code used by `ui/app` (the single deployable): `database/`, `auth/`, `models/`,
`policy/`, `validation/`, `dns_provider/` + `micetro/` (DNSProvider implementation),
`executor/`, and `workflows/` (background workflow logic exposed via
`ui/app/routes/internal.py`, triggered on a schedule by Cloud Scheduler).

