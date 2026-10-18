import json
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone


@dataclass(frozen=True)
class AzureZoneBackupResult:
    blob_url: str
    record_set_count: int
    filename: str


def normalize_azure_zone_name(zone_name: str) -> str:
    return zone_name.strip().rstrip(".").lower()


def next_soa_serial(current_serial: str, now: datetime | None = None) -> int:
    india_timezone = timezone(timedelta(hours=5, minutes=30))
    timestamp = (now or datetime.now(india_timezone)).astimezone(india_timezone)
    today = timestamp.strftime("%Y%m%d")
    serial = str(current_serial).strip()
    if not serial.isdigit():
        raise ValueError("Micetro SOA serial is not numeric")

    if serial[:8] == today:
        suffix = int(serial[8:] or "0") + 1
    else:
        suffix = 0
    if suffix > 99:
        raise ValueError("Micetro SOA serial has exhausted today's two-digit sequence")
    return int(f"{today}{suffix:02d}")


def update_micetro_soa_serial(provider, zone, now: datetime | None = None) -> tuple[str, str, str]:
    soa_records = provider.find_records_by_name(
        zone.micetro_ref,
        fqdn=zone.zone_name,
        record_type="SOA",
        zone_name=zone.zone_name,
    )
    if len(soa_records) != 1:
        raise RuntimeError(f"Expected exactly one apex SOA record for zone {zone.zone_name}")

    soa_record = soa_records[0]
    fields = soa_record.data.split("\t")
    if len(fields) != 7:
        raise RuntimeError("Micetro SOA data is not the expected seven-field tab-separated format")

    old_serial = fields[2].strip()
    new_serial = next_soa_serial(old_serial, now)
    fields[2] = str(new_serial)
    provider.modify_record(soa_record.ref, {"data": "\t".join(fields)})

    updated_record = provider.get_record(soa_record.ref, zone_name=zone.zone_name)
    updated_fields = updated_record.data.split("\t")
    if len(updated_fields) != 7 or updated_fields[2].strip() != str(new_serial):
        raise RuntimeError("Micetro SOA serial update could not be verified")
    return old_serial, str(new_serial), soa_record.ref


def backup_azure_zone(zone_name: str, public_reference: str) -> AzureZoneBackupResult:
    from azure.identity import ClientAssertionCredential
    from azure.mgmt.dns import DnsManagementClient
    from azure.mgmt.resource.resources import ResourceManagementClient
    from azure.storage.blob import BlobServiceClient
    from google.auth.transport.requests import Request
    from google.oauth2.id_token import fetch_id_token

    zone_name = normalize_azure_zone_name(zone_name)
    tenant_id = os.environ["AZURE_TENANT_ID"]
    client_id = os.environ["AZURE_MANAGED_IDENTITY_CLIENT_ID"]
    subscription_id = os.environ["AZURE_DNS_SUBSCRIPTION_ID"]
    storage_account = os.environ["AZURE_STORAGE_ACCOUNT"]
    container_name = os.environ["AZURE_STORAGE_CONTAINER"]
    audience = os.environ.get("AZURE_TOKEN_AUDIENCE", "api://AzureADTokenExchange")

    google_request = Request()
    credential = ClientAssertionCredential(
        tenant_id=tenant_id,
        client_id=client_id,
        func=lambda: fetch_id_token(google_request, audience),
    )
    resource_client = None
    dns_client = None
    blob_service = None
    try:
        resource_client = ResourceManagementClient(credential, subscription_id)
        matches = [
            resource
            for resource in resource_client.resources.list(
                filter="resourceType eq 'Microsoft.Network/dnsZones'"
            )
            if (resource.name or "").lower() == zone_name.lower()
            and (resource.type or "").lower() == "microsoft.network/dnszones"
        ]
        if not matches:
            raise RuntimeError(f"Azure DNS zone was not found: {zone_name}")
        if len(matches) != 1:
            raise RuntimeError(f"Multiple Azure DNS zones match: {zone_name}")

        resource_parts = matches[0].id.strip("/").split("/")
        resource_group_index = resource_parts.index("resourceGroups")
        resource_group = resource_parts[resource_group_index + 1]

        dns_client = DnsManagementClient(credential, subscription_id)
        zone = dns_client.zones.get(resource_group, zone_name)
        record_sets = [
            record_set.as_dict()
            for record_set in dns_client.record_sets.list_by_dns_zone(resource_group, zone_name)
        ]
        now = datetime.now(timezone.utc)
        timestamp = now.strftime("%Y%m%dT%H%M%SZ")
        filename = f"{zone_name.rstrip('.').lower()}-{public_reference}-{timestamp}.json"
        backup = {
            "backup_timestamp_utc": now.isoformat(),
            "subscription_id": subscription_id,
            "resource_group": resource_group,
            "zone_name": zone_name,
            "zone": zone.as_dict(),
            "record_set_count": len(record_sets),
            "record_sets": record_sets,
        }
        blob_service = BlobServiceClient(
            account_url=f"https://{storage_account}.blob.core.windows.net",
            credential=credential,
        )
        blob_client = blob_service.get_blob_client(
            container=container_name,
            blob=filename,
        )
        backup_bytes = json.dumps(backup, indent=2, ensure_ascii=False, default=str).encode("utf-8")
        blob_client.upload_blob(backup_bytes, overwrite=False)
        properties = blob_client.get_blob_properties()
        if properties.size != len(backup_bytes):
            raise RuntimeError("Uploaded Azure DNS backup size does not match the source")
        stored_backup = json.loads(blob_client.download_blob().readall().decode("utf-8"))
        if (
            stored_backup.get("zone_name", "").lower() != zone_name.lower()
            or stored_backup.get("record_set_count") != len(record_sets)
        ):
            raise RuntimeError("Uploaded Azure DNS backup failed content verification")
        return AzureZoneBackupResult(
            blob_url=blob_client.url,
            record_set_count=len(record_sets),
            filename=filename,
        )
    finally:
        if blob_service is not None:
            blob_service.close()
        if dns_client is not None:
            dns_client.close()
        if resource_client is not None:
            resource_client.close()
        credential.close()