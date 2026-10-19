import json
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone


@dataclass(frozen=True)
class AzureZoneBackupResult:
    blob_url: str
    record_set_count: int
    filename: str
    resource_group: str
    soa_record_id: str
    soa_serial_old: str
    soa_serial_new: str


def normalize_azure_zone_name(zone_name: str) -> str:
    return zone_name.strip().rstrip(".").lower()


def next_soa_serial(current_serial: str, now: datetime | None = None) -> int:
    india_timezone = timezone(timedelta(hours=5, minutes=30))
    timestamp = (now or datetime.now(india_timezone)).astimezone(india_timezone)
    today = timestamp.strftime("%Y%m%d")
    serial = str(current_serial).strip()
    if not serial.isdigit():
        raise ValueError("Azure SOA serial is not numeric")

    if serial[:8] == today:
        suffix = int(serial[8:] or "0") + 1
    else:
        suffix = 0
    if suffix > 99:
        raise ValueError("Azure SOA serial has exhausted today's two-digit sequence")
    return int(f"{today}{suffix:02d}")


def advance_azure_soa_record(soa_record_set, now: datetime | None = None) -> tuple[str, str]:
    properties = soa_record_set.properties
    if properties is None or properties.soa_record is None:
        raise RuntimeError("Azure SOA record set has no SOA properties")
    soa_record = properties.soa_record
    old_serial = str(soa_record.serial_number)
    new_serial = next_soa_serial(old_serial, now)
    soa_record.serial_number = new_serial
    return old_serial, str(new_serial)


def update_azure_soa_serial(
    dns_client, resource_group: str, zone_name: str, now: datetime | None = None
) -> tuple[str, str, str]:
    from azure.core import MatchConditions

    soa_set = dns_client.record_sets.get(resource_group, zone_name, "@", "SOA")
    if not soa_set.etag:
        raise RuntimeError("Azure SOA record set has no ETag; refusing an unguarded update")
    old_serial, new_serial = advance_azure_soa_record(soa_set, now)
    dns_client.record_sets.update(
        resource_group,
        zone_name,
        "@",
        "SOA",
        soa_set,
        etag=soa_set.etag,
        match_condition=MatchConditions.IfNotModified,
    )

    verified_set = dns_client.record_sets.get(resource_group, zone_name, "@", "SOA")
    if (
        verified_set.properties is None
        or verified_set.properties.soa_record is None
        or str(verified_set.properties.soa_record.serial_number) != str(new_serial)
    ):
        raise RuntimeError("Azure SOA serial update could not be verified")
    return old_serial, str(new_serial), soa_set.id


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
        soa_serial_old, soa_serial_new, soa_record_id = update_azure_soa_serial(
            dns_client,
            resource_group,
            zone_name,
        )
        return AzureZoneBackupResult(
            blob_url=blob_client.url,
            record_set_count=len(record_sets),
            filename=filename,
            resource_group=resource_group,
            soa_record_id=soa_record_id,
            soa_serial_old=soa_serial_old,
            soa_serial_new=soa_serial_new,
        )
    finally:
        if blob_service is not None:
            blob_service.close()
        if dns_client is not None:
            dns_client.close()
        if resource_client is not None:
            resource_client.close()
        credential.close()