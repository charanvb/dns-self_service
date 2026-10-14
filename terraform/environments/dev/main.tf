# Root module for the dev environment — wires together the shared modules
# (registry, secrets, IAM) that the Cloud Run services/jobs depend on.
module "artifact_registry" {
  source = "../../modules/artifact_registry"

  project_id    = var.project_id
  location      = var.region
  repository_id = "dns-self-service"
  description   = "DNS Self-Service Automation Platform container images"
}

module "secret_manager" {
  source = "../../modules/secret_manager"

  project_id = var.project_id
  secret_ids = var.secret_ids
  accessor_members = [
    "serviceAccount:${var.runtime_service_account_email}",
  ]
}

module "ui_service" {
  source = "../../modules/cloud_run_service"

  project_id             = var.project_id
  location               = var.region
  service_name           = "dns-self-service-ui"
  image                  = "us-docker.pkg.dev/cloudrun/container/hello:latest" # placeholder, replaced by CI
  service_account_email  = var.runtime_service_account_email
  allow_unauthenticated  = true
  vpc_network            = var.vpc_network
  vpc_subnetwork         = var.vpc_subnetwork
  vpc_egress             = "ALL_TRAFFIC" # UI now calls Micetro live (request wizard) — same reachability fix as inventory-sync
  env_vars = [
    { name = "MICETRO_API_URL", value = "https://ssportal-qa.unilever.com/mmws/api/v2" },
    # Scoped to a small subset for the first test run — raise/remove once verified.
    { name = "SYNC_MAX_ZONES", value = "50" },
    { name = "SYNC_PAGE_SIZE", value = "200" },
  ]
  secret_env_vars = [
    { name = "DATABASE_URL", secret_id = "db-connection-string" },
    { name = "APP_AUTH_SIGNING_KEY", secret_id = "app-auth-signing-key" },
    { name = "MICETRO_API_USERNAME", secret_id = "micetro-api-username" },
    { name = "MICETRO_API_PASSWORD", secret_id = "micetro-api-password" },
    { name = "INTERNAL_WORKFLOW_TOKEN", secret_id = "internal-workflow-token" },
    # Azure Automation backup and Logic App webhook secrets are deferred for later review.
  ]

  depends_on = [module.secret_manager]
}

# Scheduled trigger for the inventory-sync internal workflow endpoint — the
# single UI service now does everything, there is no separate Cloud Run Job.
# Auth is a shared secret header (same value as the internal-workflow-token
# secret) rather than IAM/OIDC, so it works the same regardless of how IAP is
# configured in front of the service.
resource "google_cloud_scheduler_job" "inventory_sync" {
  name      = "dns-self-service-inventory-sync"
  project   = var.project_id
  region    = var.region
  schedule  = "0 */6 * * *"
  time_zone = "Etc/UTC"

  http_target {
    http_method = "POST"
    uri         = "${module.ui_service.url}/internal/workflows/inventory-sync"
    headers = {
      "X-Internal-Token" = var.internal_workflow_token
    }
  }

  depends_on = [module.ui_service]
}
