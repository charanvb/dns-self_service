# Cloud Run infrastructure connectivity test

This small standard-library HTTP service checks connectivity from a Cloud Run
instance to configured TCP targets, Google APIs, the Cloud Run metadata server,
and optionally a second Cloud Run service. It does not expose environment
variables or send application credentials to the caller.

Deploy it only to the provisioned, IAM-protected Cloud Run services. Do not
enable unauthenticated access. `/check` performs live outbound tests, so invoke
it only during diagnostics.

## Configure

- `TCP_TARGETS`: comma-separated `HOST:PORT` values, for example
  `ssportal-qa.unilever.com:443,10.20.30.40:5432`.
- `WORKER_URL` (optional): base HTTPS URL for the other Cloud Run service.
- `WORKER_HEALTH_PATH` (optional): worker health path; defaults to `/health`.
  Do not use `/healthz`: Cloud Run's front end reserves it, so it never
  reaches the container.
- `PORT`: Cloud Run sets this automatically.

The service identity must have `roles/run.invoker` on the worker when
`WORKER_URL` is configured. The caller obtains an ID token from the Cloud Run
metadata server and uses the worker service URL as its token audience.

## Build and push (PowerShell)

Run from the repository root, with Docker and `gcloud` configured for the
approved project:

```powershell
$project = "ul-fs-t-902550-prj"
$region = "europe-west4"
$registry = "europe-west4-docker.pkg.dev/ul-fs-t-902550-prj/gnl-fs-t-903755-artifact-registry"
$image = "$registry/infra-test:latest"

gcloud auth configure-docker europe-west4-docker.pkg.dev
docker build -t $image .\infra-test
docker push $image
```

Deploy to `crun-01` first. Use the actual service account and network settings
provisioned for the service; do not overwrite ingress, VPC, or IAM settings
without confirming them with the platform team.

```powershell
gcloud run deploy gnl-fs-t-903755-crun-01 `
  --project $project `
  --region $region `
  --image $image `
  --no-allow-unauthenticated `
  --set-env-vars "^@^TCP_TARGETS=ssportal-qa.unilever.com:443,10.20.30.40:5432"
```

Replace the example database IP with the approved private IP. If the env-var
value contains commas, the custom `@` delimiter keeps it as a single value.

## Invoke

Use an authorized caller that can reach the service through its configured
internal ingress. For example, from a suitable VPC-connected host:

```powershell
$url = "https://<service-url>"
$token = gcloud auth print-identity-token
Invoke-RestMethod -Uri "$url/check" -Headers @{ Authorization = "Bearer $token" }
```

For service-to-service checks, deploy the same image to `crun-02`, grant
`crun-01`'s service account `roles/run.invoker` on `crun-02`, then set
`WORKER_URL` on `crun-01` to the worker's service URL. The diagnostic uses an
instance identity token for that call.

## Interpret results

- TCP success confirms DNS resolution and a connection to the target port; it
  does not verify application credentials or database authentication.
- A timeout/refusal usually indicates routing, firewall, or service-listener
  issues. A DNS error suggests DNS/private-zone configuration.
- Google API HTTPS success confirms DNS/TLS/HTTP reachability, not that the
  service account has the required API permissions.
- Worker `401`/`403` means the request reached the worker but authentication
  or `roles/run.invoker` is not configured correctly. Network/ingress failures
  should be investigated separately.
- Remove the test image or redeploy the application image after diagnostics.
