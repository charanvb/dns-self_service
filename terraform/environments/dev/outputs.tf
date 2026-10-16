output "artifact_registry_url" {
  value = module.artifact_registry.repository_url
}

output "ui_url" {
  value = module.ui_service.url
}

output "inventory_sync_job_name" {
  value = google_cloud_run_v2_job.inventory_sync.name
}

output "request_execution_job_name" {
  value = google_cloud_run_v2_job.request_execution_worker.name
}

output "secret_ids" {
  value = module.secret_manager.secret_ids
}
