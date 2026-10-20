# Requestor-facing zone search (self-service-enabled zones only) — reads from
# the Postgres cache, never live Micetro (contrast with record search, which is live).
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from shared.auth.fastapi_deps import get_current_user
from shared.database.session import get_session
from shared.micetro.provider import MicetroProvider
from shared.models.zones import DnsZone

router = APIRouter(prefix="/api/zones", tags=["zones"])


@router.get("")
def search_zones(
    search: str = Query("", min_length=0, max_length=255),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=50),
    db: Session = Depends(get_session),
    _user=Depends(get_current_user),
):
    query = select(DnsZone).where(DnsZone.is_active.is_(True), DnsZone.micetro_status == "ACTIVE")
    if search:
        query = query.where(DnsZone.zone_name.ilike(f"%{search}%"))
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    rows = db.execute(
        query.order_by(DnsZone.zone_name).offset((page - 1) * page_size).limit(page_size)
    ).scalars().all()
    return {
        "items": [{"id": z.id, "zone_name": z.zone_name, "requires_approval": z.requires_approval} for z in rows],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


@router.get("/match")
def match_zone_by_fqdn(
    fqdn: str = Query(..., min_length=1, max_length=255),
    db: Session = Depends(get_session),
    _user=Depends(get_current_user),
):
    """Resolves the full domain name a user typed to the most specific active
    zone we manage (longest matching suffix) — lets the request wizard skip
    manual zone hunting entirely. Returns {"zone": null} if nothing matches,
    so the caller can clearly tell the user this domain isn't onboarded."""
    fqdn_clean = fqdn.strip().rstrip(".").lower()
    if not fqdn_clean:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Enter a domain name")

    # Every suffix of the typed name is a candidate zone (e.g. "www.api.example.com"
    # -> "www.api.example.com", "api.example.com", "example.com", "com") — an
    # indexed equality lookup against each candidate, instead of a full table scan.
    labels = fqdn_clean.split(".")
    candidates = [".".join(labels[i:]) for i in range(len(labels))]

    rows = db.execute(
        select(DnsZone).where(
            DnsZone.is_active.is_(True),
            func.lower(func.rtrim(DnsZone.zone_name, ".")).in_(candidates),
        )
    ).scalars().all()
    if not rows:
        return {"zone": None}

    best = max(rows, key=lambda z: len(z.zone_name))
    if best.micetro_status != "ACTIVE":
        return {
            "zone": None,
            "missing_zone_name": best.zone_name,
            "missing_since": best.missing_since.isoformat() if best.missing_since else None,
        }
    return {
        "zone": {"id": best.id, "zone_name": best.zone_name, "requires_approval": best.requires_approval},
    }


@router.get("/{zone_id}/live-records")
def live_zone_records(
    zone_id: int,
    db: Session = Depends(get_session),
    _user=Depends(get_current_user),
):
    """Fetches every record in the zone directly from Micetro — this app never
    caches individual DNS records in Postgres; only zones are cached/searchable
    there, since records must always reflect authoritative, live state before
    any request is created."""
    zone = db.get(DnsZone, zone_id)
    if zone is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Zone not found")

    provider = MicetroProvider()
    records = provider.list_all_records(zone.micetro_ref, zone_name=zone.zone_name)
    return {
        "items": [
            {"ref": r.ref, "fqdn": r.name, "record_type": r.record_type, "ttl": r.ttl, "value": r.data}
            for r in records
        ],
        "total": len(records),
    }
