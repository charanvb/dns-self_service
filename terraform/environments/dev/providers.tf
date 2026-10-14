terraform {
  required_version = ">= 1.5.0"

  required_providers {
    google = {
      source = "hashicorp/google"
      # >=6.31 is required for google_iap_web_cloud_run_service_iam_member
      # (added in that release); capped below 7.0 to avoid the v7/v8 provider
      # breaking changes until we've reviewed them deliberately.
      version = ">= 6.31.0, < 7.0.0"
    }
  }

  # Bucket/prefix supplied at `terraform init` time via -backend-config,
  # using the TF_STATE_BUCKET / TF_STATE_PREFIX GitHub Actions variables.
  backend "gcs" {}
}

provider "google" {
  project = var.project_id
  region  = var.region
}
