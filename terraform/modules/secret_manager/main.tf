# Declares Secret Manager secret containers (DB URL, Micetro creds, JWT signing key,
# Logic App webhook, etc.) — containers only, values are added manually via gcloud.
resource "google_secret_manager_secret" "this" {
  for_each  = toset(var.secret_ids)
  project   = var.project_id
  secret_id = each.value

  replication {
    auto {}
  }
}

# Grants read access to the secrets for the given runtime service accounts.
# Secret *values* are never managed by Terraform — populate them out-of-band via gcloud.
resource "google_secret_manager_secret_iam_member" "accessor" {
  for_each = {
    for pair in setproduct(var.secret_ids, var.accessor_members) :
    "${pair[0]}-${pair[1]}" => { secret_id = pair[0], member = pair[1] }
  }

  project   = var.project_id
  secret_id = google_secret_manager_secret.this[each.value.secret_id].secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = each.value.member
}
