# shared/

Domain code shared by the IAP-protected UI and the standalone worker image:
`database/`, `auth/`, `models/`, `policy/`, `validation/`, `dns_provider/` + `micetro/`
(DNSProvider implementation), `executor/`, and `workflows/`. The current worker entrypoint
is `worker.py`; it runs zone inventory sync as a Cloud Run Job.

