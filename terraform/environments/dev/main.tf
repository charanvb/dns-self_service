# Root module for the dev environment — wires together the shared modules
# (registry, secrets, IAM) that the Cloud Run services/jobs depend on.
module "artifact_registry" {
  source = "../../modules/artifact_registry"

  project_id    = var.project_id
  location      = var.region
  repository_id = "dns-self-service"
  description   = "DNS Self-Service Automation Platform container images"
}

resource "google_service_account" "workflow_worker" {
  project      = var.project_id
  account_id   = "dns-workflow-worker"
  display_name = "DNS Self-Service workflow worker"
}

resource "google_service_account" "ui_runtime" {
  project      = var.project_id
  account_id   = "dns-ui-runtime"
  display_name = "DNS Self-Service UI runtime"
}

resource "google_service_account" "workflow_scheduler" {
  project      = var.project_id
  account_id   = "dns-workflow-scheduler"
  display_name = "DNS Self-Service workflow scheduler"
}

module "secret_manager" {
  source = "../../modules/secret_manager"

  project_id = var.project_id
  secret_ids = var.secret_ids
  accessor_members = [
    "serviceAccount:${google_service_account.ui_runtime.email}",
  ]
}

locals {
  runtime_service_accounts = {
    ui        = google_service_account.ui_runtime.name
    worker    = google_service_account.workflow_worker.name
    scheduler = google_service_account.workflow_scheduler.name
  }
}

resource "google_service_account_iam_member" "deployer_act_as_runtime" {
  for_each = local.runtime_service_accounts

  service_account_id = each.value
  role               = "roles/iam.serviceAccountUser"
  member             = "serviceAccount:${var.deployment_service_account_email}"
}

module "ui_service" {
  source = "../../modules/cloud_run_service"

  project_id            = var.project_id
  location              = var.region
  service_name          = "dns-self-service-ui"
  image                 = "us-docker.pkg.dev/cloudrun/container/hello:latest" # placeholder, replaced by CI
  service_account_email = google_service_account.ui_runtime.email
  allow_unauthenticated = true
  vpc_network           = var.vpc_network
  vpc_subnetwork        = var.vpc_subnetwork
  vpc_egress            = "ALL_TRAFFIC" # UI now calls Micetro live (request wizard) — same reachability fix as inventory-sync
  env_vars = [
    { name = "MICETRO_API_URL", value = "https://ssportal-qa.unilever.com/mmws/api/v2" },
  ]
  secret_env_vars = [
    { name = "DATABASE_URL", secret_id = "db-connection-string" },
    { name = "APP_AUTH_SIGNING_KEY", secret_id = "app-auth-signing-key" },
    { name = "MICETRO_API_USERNAME", secret_id = "micetro-api-username" },
    { name = "MICETRO_API_PASSWORD", secret_id = "micetro-api-password" },
    # Azure Automation backup and Logic App webhook secrets are deferred for later review.
  ]

  depends_on = [module.secret_manager, google_service_account_iam_member.deployer_act_as_runtime]
}

# Lets every Unilever Google Workspace user sign in through IAP to reach the
# portal itself (end users: requestors, zone admins, cloudops admins).
resource "google_iap_web_cloud_run_service_iam_member" "org_access" {
  project                = var.project_id
  location               = var.region
  cloud_run_service_name = "dns-self-service-ui"
  role                   = "roles/iap.httpsResourceAccessor"
  member                 = "domain:unilever.com"

  depends_on = [module.ui_service]
}

resource "google_project_iam_member" "workflow_worker_log_writer" {
  project = var.project_id
  role    = "roles/logging.logWriter"
  member  = "serviceAccount:${google_service_account.workflow_worker.email}"
}

resource "google_secret_manager_secret_iam_member" "workflow_worker_access" {
  for_each = toset(["db-connection-string", "micetro-api-username", "micetro-api-password"])

  project   = var.project_id
  secret_id = each.value
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.workflow_worker.email}"

  depends_on = [module.secret_manager]
}

resource "google_project_iam_member" "workflow_scheduler_job_runner" {
  project = var.project_id
  role    = "roles/run.developer"
  member  = "serviceAccount:${google_service_account.workflow_scheduler.email}"
}

resource "google_cloud_run_v2_job" "inventory_sync" {
  name                = "dns-self-service-inventory-sync"
  project             = var.project_id
  location            = var.region
  deletion_protection = false

  template {
    task_count  = 1
    parallelism = 1

    template {
      service_account = google_service_account.workflow_worker.email
      timeout         = "3600s"
      max_retries     = 1

      containers {
        image   = "${module.artifact_registry.repository_url}/ui:latest"
        command = ["python"]
        args    = ["-m", "shared.worker"]

        env {
          name  = "MICETRO_API_URL"
          value = "https://ssportal-qa.unilever.com/mmws/api/v2"
        }
        env {
          name  = "SYNC_PAGE_SIZE"
          value = "200"
        }
        env {
          name = "DATABASE_URL"
          value_source {
            secret_key_ref {
              secret  = "db-connection-string"
              version = "latest"
            }
          }
        }
        env {
          name = "MICETRO_API_USERNAME"
          value_source {
            secret_key_ref {
              secret  = "micetro-api-username"
              version = "latest"
            }
          }
        }
        env {
          name = "MICETRO_API_PASSWORD"
          value_source {
            secret_key_ref {
              secret  = "micetro-api-password"
              version = "latest"
            }
          }
        }
      }

      vpc_access {
        network_interfaces {
          network    = var.vpc_network
          subnetwork = var.vpc_subnetwork
        }
        egress = "ALL_TRAFFIC"
      }
    }
  }

  lifecycle {
    ignore_changes = [template[0].template[0].containers[0].image]
  }

  depends_on = [
    module.secret_manager,
    google_secret_manager_secret_iam_member.workflow_worker_access,
    google_service_account_iam_member.deployer_act_as_runtime,
  ]
}

resource "google_cloud_scheduler_job" "inventory_sync" {
  name      = "dns-self-service-inventory-sync-trigger"
  project   = var.project_id
  region    = var.region
  schedule  = "0 */6 * * *"
  time_zone = "Etc/UTC"

  http_target {
    http_method = "POST"
    uri         = "https://run.googleapis.com/v2/projects/${var.project_id}/locations/${var.region}/jobs/${google_cloud_run_v2_job.inventory_sync.name}:run"

    oauth_token {
      service_account_email = google_service_account.workflow_scheduler.email
      scope                 = "https://www.googleapis.com/auth/cloud-platform"
    }
  }

  retry_config {
    retry_count          = 3
    min_backoff_duration = "5s"
    max_backoff_duration = "120s"
    max_doublings        = 5
  }

  depends_on = [
    google_project_iam_member.workflow_scheduler_job_runner,
    google_service_account_iam_member.deployer_act_as_runtime,
  ]
}

