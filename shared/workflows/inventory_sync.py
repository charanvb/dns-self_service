# Zone inventory sync: pulls all zones from Micetro and upserts them into Postgres
# (dns_zones) so the UI's zone search can stay DB-backed. Individual DNS records are
# never cached here — those are always read live from Micetro (see shared/micetro/provider.py).
# Executed by shared/worker.py in a standalone Cloud Run Job, started by
# Cloud Scheduler through the Cloud Run API (not through the IAP-protected UI).
import logging
import os
from datetime import datetime, timezone

from sqlalchemy import update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from shared.database.session import get_session_factory
from shared.dns_provider.base import ZoneDTO
from shared.micetro.provider import MicetroProvider
from shared.models.execution import DnsSyncState
from shared.models.zones import DnsZone

logger = logging.getLogger("shared.workflows.inventory_sync")

PAGE_SIZE = int(os.environ.get("SYNC_PAGE_SIZE", "200"))
# Optional cap for scoped test runs (e.g. "50") — unset/blank means sync everything.
MAX_ZONES = os.environ.get("SYNC_MAX_ZONES")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _upsert_zone(session: Session, zone: ZoneDTO) -> int:
    now = _now()
    stmt = (
        pg_insert(DnsZone)
        .values(
            zone_name=zone.name,
            micetro_ref=zone.ref,
            is_active=True,
            last_synced_at=now,
            micetro_status="ACTIVE",
            missing_since=None,
        )
        .on_conflict_do_update(
            index_elements=["zone_name"],
            set_={
                "micetro_ref": zone.ref,
                "is_active": True,
                "last_synced_at": now,
                # Reappeared after being flagged missing — clear the flag, but
                # don't touch is_active (an admin's manual on/off stays theirs).
                "micetro_status": "ACTIVE",
                "missing_since": None,
            },
        )
        .returning(DnsZone.id)
    )
    return session.execute(stmt).scalar_one()


def run_inventory_sync() -> int:
    """Sync all Micetro zones into Postgres. Returns the number of zones synced."""
    provider = MicetroProvider()
    session = get_session_factory()()
    sync_started_at = _now()
    try:
        sync_state = DnsSyncState(sync_type="ZONES", status="RUNNING")
        session.add(sync_state)
        session.commit()
        sync_state_id = sync_state.id
        logger.info(
            "inventory sync started",
            extra={"operation_id": sync_state_id, "action": "inventory_sync.started", "state": "RUNNING"},
        )

        synced_count = 0
        offset = 0
        total = None
        try:
            while total is None or offset < total:
                zones, total = provider.get_zones(offset=offset, limit=PAGE_SIZE)
                if not zones:
                    break
                for zone in zones:
                    _upsert_zone(session, zone)
                    synced_count += 1
                session.commit()
                offset += len(zones)
                logger.info(
                    "zone page synced",
                    extra={
                        "operation_id": sync_state_id,
                        "action": "inventory_sync.page_completed",
                        "state": "RUNNING",
                        "zones_synced": offset,
                        "zones_total": total,
                    },
                )
                if MAX_ZONES and offset >= int(MAX_ZONES):
                    logger.info("SYNC_MAX_ZONES=%s reached, stopping early", MAX_ZONES)
                    break

            sync_state.status = "COMPLETED"
            sync_state.records_synced = synced_count
            sync_state.completed_at = _now()
            # Any zone not touched by THIS pass (last_synced_at still predates
            # it) is no longer in Micetro — flag it rather than silently
            # leaving stale/wrong data, functionally disabling self-service
            # for it without erasing the admin's own is_active preference.
            missing_result = session.execute(
                update(DnsZone)
                .where(DnsZone.last_synced_at < sync_started_at, DnsZone.micetro_status == "ACTIVE")
                .values(micetro_status="MISSING", missing_since=_now())
            )
            session.commit()
            logger.info(
                "inventory sync completed",
                extra={
                    "operation_id": sync_state_id,
                    "action": "inventory_sync.completed",
                    "state": "COMPLETED",
                    "zones_synced": synced_count,
                    "zones_newly_missing": missing_result.rowcount,
                },
            )
        except Exception as exc:
            logger.exception(
                "zone sync failed",
                extra={
                    "operation_id": sync_state_id,
                    "action": "inventory_sync.failed",
                    "state": "FAILED",
                    "outcome": "FAILURE",
                },
            )
            session.rollback()
            failed_state = session.get(DnsSyncState, sync_state_id)
            if failed_state:
                failed_state.status = "FAILED"
                failed_state.error_message = str(exc)[:2000]
                failed_state.completed_at = _now()
                session.commit()
            raise

        return synced_count
    finally:
        session.close()
