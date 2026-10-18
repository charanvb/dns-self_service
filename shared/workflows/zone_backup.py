import hashlib
import logging
from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy import select, text
from sqlalchemy.orm import sessionmaker

from shared.models.execution import AuditLog, DnsZoneBackup
from shared.models.requests import DnsRequest
from shared.workflows.azure_backup import backup_azure_zone, update_micetro_soa_serial

logger = logging.getLogger("workflow.zone_backup")


def _zone_lock_key(zone_ref: str) -> int:
    digest = hashlib.sha256(f"dns-prewrite-backup:{zone_ref}".encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


def ensure_request_zone_backup(
    session_factory: sessionmaker,
    request_id: int,
    zone,
    provider,
) -> str:
    engine = session_factory.kw.get("bind")
    if engine is None:
        raise RuntimeError("Workflow session factory has no bound database engine")

    backup_result = None
    backup_id = None
    old_serial = None
    new_serial = None
    soa_record_ref = None
    correlation_id = str(uuid4())
    lock_key = _zone_lock_key(zone.micetro_ref)

    with engine.connect() as lock_connection:
        lock_connection.execute(
            text("SELECT pg_advisory_lock(:lock_key)"),
            {"lock_key": lock_key},
        )
        lock_connection.commit()
        try:
            with session_factory.begin() as session:
                request = session.get(DnsRequest, request_id)
                if request is None:
                    raise RuntimeError(f"DNS request {request_id} no longer exists")

                existing = session.scalars(
                    select(DnsZoneBackup)
                    .where(DnsZoneBackup.request_id == request_id)
                    .order_by(DnsZoneBackup.id.desc())
                    .with_for_update()
                ).first()
                if existing is not None and existing.status == "COMPLETED":
                    return existing.backup_location or ""

                if existing is None:
                    backup = DnsZoneBackup(
                        request_id=request.id,
                        zone_id=zone.id,
                        correlation_id=correlation_id,
                        status="TRIGGERED",
                    )
                    session.add(backup)
                else:
                    backup = existing
                    backup.correlation_id = correlation_id
                    backup.status = "TRIGGERED"
                    backup.backup_location = None
                    backup.error_message = None
                    backup.triggered_at = datetime.now(timezone.utc)
                    backup.completed_at = None
                session.flush()
                backup_id = backup.id
                public_reference = request.public_reference

            try:
                backup_result = backup_azure_zone(zone.zone_name, public_reference)
                old_serial, new_serial, soa_record_ref = update_micetro_soa_serial(provider, zone)
            except Exception as exc:
                with session_factory.begin() as session:
                    backup = session.get(DnsZoneBackup, backup_id)
                    if backup is not None and backup.status == "TRIGGERED":
                        backup.status = "FAILED"
                        backup.backup_location = backup_result.blob_url if backup_result else None
                        backup.error_message = f"{type(exc).__name__}: {str(exc)[:1000]}"
                        backup.completed_at = datetime.now(timezone.utc)
                        session.add(
                            AuditLog(
                                request_id=request_id,
                                action="BACKUP_AZURE_ZONE",
                                entity_type="dns_zone_backup",
                                entity_id=str(backup.id),
                                new_value={"status": "FAILED"},
                                extra={
                                    "zone_name": zone.zone_name,
                                    "error_type": type(exc).__name__,
                                    "backup_location": backup.backup_location,
                                },
                            )
                        )
                raise

            with session_factory.begin() as session:
                backup = session.get(DnsZoneBackup, backup_id)
                if backup is None:
                    raise RuntimeError("Backup tracking row disappeared before completion")
                backup.status = "COMPLETED"
                backup.backup_location = backup_result.blob_url
                backup.error_message = None
                backup.completed_at = datetime.now(timezone.utc)
                session.add(
                    AuditLog(
                        request_id=request_id,
                        action="BACKUP_AZURE_ZONE",
                        entity_type="dns_zone_backup",
                        entity_id=str(backup.id),
                        new_value={"status": "COMPLETED"},
                        extra={
                            "zone_name": zone.zone_name,
                            "backup_location": backup_result.blob_url,
                            "record_set_count": backup_result.record_set_count,
                            "micetro_soa_serial_old": old_serial,
                            "micetro_soa_serial_new": new_serial,
                        },
                    )
                )
                session.add(
                    AuditLog(
                        request_id=request_id,
                        action="UPDATE_SOA_SERIAL",
                        entity_type="dns_record",
                        entity_id=soa_record_ref,
                        old_value={"serial": old_serial},
                        new_value={"serial": new_serial},
                        extra={"zone_name": zone.zone_name, "provider": "micetro"},
                    )
                )
                session.add(
                    AuditLog(
                        request_id=request_id,
                        action="UPDATE_SOA_SERIAL",
                        entity_type="dns_record",
                        entity_id=soa_record_ref,
                        old_value={"serial": old_serial},
                        new_value={"serial": new_serial},
                        extra={"zone_name": zone.zone_name, "provider": "micetro"},
                    )
                )

            logger.info(
                "Azure zone backup completed before Micetro change",
                extra={
                    "request_id": request_id,
                    "operation_id": backup_id,
                    "action": "workflow.zone_backup_completed",
                    "state": "COMPLETED",
                    "provider": "azure_dns",
                    "backup_location": backup_result.blob_url,
                    "record_set_count": backup_result.record_set_count,
                    "micetro_soa_serial_old": old_serial,
                    "micetro_soa_serial_new": new_serial,
                },
            )
            return backup_result.blob_url
        finally:
            lock_connection.execute(
                text("SELECT pg_advisory_unlock(:lock_key)"),
                {"lock_key": lock_key},
            )
            lock_connection.commit()