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
    "serviceAccount:${var.application_service_account_email}",
  ]
}

module "ui_service" {
  source = "../../modules/cloud_run_service"

  project_id            = var.project_id
  location              = var.region
  service_name          = "dns-self-service-ui"
  image                 = "us-docker.pkg.dev/cloudrun/container/hello:latest" # placeholder, replaced by CI
  service_account_email = var.application_service_account_email
  allow_unauthenticated = true
  vpc_network           = var.vpc_network
  vpc_subnetwork        = var.vpc_subnetwork
  vpc_egress            = "ALL_TRAFFIC" # UI now calls Micetro live (request wizard) — same reachability fix as inventory-sync
  env_vars = [
    { name = "MICETRO_API_URL", value = "https://ssportal-qa.unilever.com/mmws/api/v2" },
    { name = "NOTIFICATION_REQUESTOR_EMAIL", value = var.notification_requestor_email },
    { name = "NOTIFICATION_ZONE_ADMIN_EMAIL", value = var.notification_zone_admin_email },
    { name = "NOTIFICATION_CLOUDOPS_ADMIN_EMAIL", value = var.notification_cloudops_admin_email },
    { name = "NOTIFICATION_JOB_RUN_URL", value = "https://run.googleapis.com/v2/projects/${var.project_id}/locations/${var.region}/jobs/${google_cloud_run_v2_job.request_execution_worker.name}:run" },
    { name = "EXECUTION_JOB_RUN_URL", value = "https://run.googleapis.com/v2/projects/${var.project_id}/locations/${var.region}/jobs/${google_cloud_run_v2_job.request_execution_worker.name}:run" },
  ]
  secret_env_vars = [
    { name = "DATABASE_URL", secret_id = "db-connection-string" },
    { name = "APP_AUTH_SIGNING_KEY", secret_id = "app-auth-signing-key" },
    { name = "MICETRO_API_USERNAME", secret_id = "micetro-api-username" },
    { name = "MICETRO_API_PASSWORD", secret_id = "micetro-api-password" },
  ]

  depends_on = [module.secret_manager]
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
  member  = "serviceAccount:${var.application_service_account_email}"
}

resource "google_project_iam_member" "workflow_scheduler_job_runner" {
  project = var.project_id
  role    = "roles/run.developer"
  member  = "serviceAccount:${var.application_service_account_email}"
}

resource "google_secret_manager_secret_iam_member" "logic_app_webhook_accessor" {
  project   = var.project_id
  secret_id = "logic-app-webhook-url"
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${var.application_service_account_email}"
}

resource "google_cloud_scheduler_job" "inventory_sync" {
  name      = "dns-self-service-inventory-sync-trigger"
  project   = var.project_id
  region    = var.region
  schedule  = "0 */6 * * *"
  time_zone = "Etc/UTC"

  http_target {
    http_method = "POST"
    uri         = "https://run.googleapis.com/v2/projects/${var.project_id}/locations/${var.region}/jobs/${google_cloud_run_v2_job.request_execution_worker.name}:run"
    headers     = { "Content-Type" = "application/json" }
    body = base64encode(jsonencode({
      overrides = {
        containerOverrides = [{
          name = "worker"
          args = ["-m", "shared.worker", "--mode", "inventory-sync"]
        }]
      }
    }))

    oauth_token {
      service_account_email = var.application_service_account_email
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
  ]
}

# Safety net in case an immediate post-approval/post-submit trigger failed to
# fire (e.g. a transient Cloud Run Jobs API error) — catches anything still
# queued at least once an hour.
resource "google_cloud_scheduler_job" "execution_catch_up" {
  name      = "dns-self-service-execution-catch-up-trigger"
  project   = var.project_id
  region    = var.region
  schedule  = "0 * * * *"
  time_zone = "Etc/UTC"

  http_target {
    http_method = "POST"
    uri         = "https://run.googleapis.com/v2/projects/${var.project_id}/locations/${var.region}/jobs/${google_cloud_run_v2_job.request_execution_worker.name}:run"
    headers     = { "Content-Type" = "application/json" }
    body = base64encode(jsonencode({
      overrides = {
        containerOverrides = [{
          name = "worker"
          args = ["-m", "shared.worker", "--mode", "queue"]
        }]
      }
    }))

    oauth_token {
      service_account_email = var.application_service_account_email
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
  ]
}

# Re-notifies the authoritative approver(s) of requests that have sat
# PENDING_APPROVAL longer than the configurable reminder interval (see
# /admin/policies — no redeploy needed to change the interval itself).
resource "google_cloud_scheduler_job" "approval_reminders" {
  name      = "dns-self-service-approval-reminders-trigger"
  project   = var.project_id
  region    = var.region
  schedule  = "0 * * * *"
  time_zone = "Etc/UTC"

  http_target {
    http_method = "POST"
    uri         = "https://run.googleapis.com/v2/projects/${var.project_id}/locations/${var.region}/jobs/${google_cloud_run_v2_job.request_execution_worker.name}:run"
    headers     = { "Content-Type" = "application/json" }
    body = base64encode(jsonencode({
      overrides = {
        containerOverrides = [{
          name = "worker"
          args = ["-m", "shared.worker", "--mode", "reminders"]
        }]
      }
    }))

    oauth_token {
      service_account_email = var.application_service_account_email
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
  ]
}

resource "google_cloud_run_v2_job" "request_execution_worker" {
  name     = "dns-self-service-request-execution"
  project  = var.project_id
  location = var.region

  template {
    task_count  = 1
    parallelism = 1

    template {
      service_account = var.application_service_account_email
      timeout         = "3600s"
      max_retries     = 1

      containers {
        name    = "worker"
        image   = "${module.artifact_registry.repository_url}/ui:latest"
        command = ["python"]
        args    = ["-m", "shared.worker", "--mode", "queue"]

        env {
          name  = "MICETRO_API_URL"
          value = "https://ssportal-qa.unilever.com/mmws/api/v2"
        }
        env {
          name  = "WORKFLOW_BATCH_SIZE"
          value = "20"
        }
        env {
          name  = "SYNC_PAGE_SIZE"
          value = "200"
        }
        env {
          name  = "NOTIFICATION_REQUESTOR_EMAIL"
          value = var.notification_requestor_email
        }
        env {
          name  = "NOTIFICATION_ZONE_ADMIN_EMAIL"
          value = var.notification_zone_admin_email
        }
        env {
          name  = "NOTIFICATION_CLOUDOPS_ADMIN_EMAIL"
          value = var.notification_cloudops_admin_email
        }
        env {
          name  = "AZURE_TENANT_ID"
          value = var.azure_tenant_id
        }
        env {
          name  = "AZURE_MANAGED_IDENTITY_CLIENT_ID"
          value = var.azure_managed_identity_client_id
        }
        env {
          name  = "AZURE_DNS_SUBSCRIPTION_ID"
          value = var.azure_dns_subscription_id
        }
        env {
          name  = "AZURE_STORAGE_ACCOUNT"
          value = var.azure_storage_account
        }
        env {
          name  = "AZURE_STORAGE_CONTAINER"
          value = var.azure_storage_container
        }
        env {
          name  = "AZURE_TOKEN_AUDIENCE"
          value = var.azure_token_audience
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
        env {
          name = "LOGIC_APP_WEBHOOK_URL"
          value_source {
            secret_key_ref {
              secret  = "logic-app-webhook-url"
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
        egress = "PRIVATE_RANGES_ONLY"
      }
    }
  }

  lifecycle {
    ignore_changes = [template[0].template[0].containers[0].image]
  }

  depends_on = [module.secret_manager, google_secret_manager_secret_iam_member.logic_app_webhook_accessor]
}
# All background workflow modes use this shared Cloud Run Job.
