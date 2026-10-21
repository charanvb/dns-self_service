import logging

import requests

from shared.micetro.encoding import encode
from shared.micetro.provider import MicetroProvider
from shared.models.requests import DnsRequestItem
from shared.models.zones import DnsZone

logger = logging.getLogger("executor")


class DriftConflictError(Exception):
    """Raised when a fresh Micetro lookup shows the record no longer matches
    the snapshot taken at request-creation time — refuse to execute rather
    than overwrite/remove a change nobody reviewed."""


def _get_record_or_none(provider: MicetroProvider, ref: str, zone_name: str):
    """Fresh by-ref lookup that treats "record not found" as a known, expected
    drift case (e.g. a competing DELETE request executed first) rather than
    letting a raw 404 HTTPError surface as an ambiguous FAILED attempt —
    callers turn None into an explicit DriftConflictError (or a no-op)."""
    try:
        return provider.get_record(ref, zone_name=zone_name)
    except requests.exceptions.HTTPError as exc:
        if exc.response is not None and exc.response.status_code == 404:
            return None
        raise


def _execute_one_item(provider: MicetroProvider, zone: DnsZone, item: DnsRequestItem) -> None:
    if item.action == "CREATE":
        _execute_create(provider, zone, item)
    elif item.action == "MODIFY":
        _execute_modify(provider, zone, item)
    elif item.action == "DELETE":
        _execute_delete(provider, zone, item)
    else:
        raise ValueError(f"Unknown action: {item.action}")


def _execute_create(provider: MicetroProvider, zone: DnsZone, item: DnsRequestItem) -> None:
    from shared.dns_provider.base import RecordDTO

    # Re-check for a duplicate right before writing — closes the TOCTOU window
    # between request creation/approval and execution (could be hours/days).
    # DNS allows several independent values at the same name for these types
    # (round-robin A/AAAA, multiple MX, multiple TXT), so only an exact-value
    # match counts as a conflicting duplicate there; CNAME still treats any
    # existing record of the same type+name as a conflict.
    fqdn_clean = item.fqdn.rstrip(".").lower()
    allows_multiple_values = item.record_type in ("A", "AAAA", "MX", "TXT")
    data = encode(item.record_type, item.new_value or {})
    existing = provider.find_records_by_name(
        zone.micetro_ref, fqdn=item.fqdn, record_type=item.record_type, zone_name=zone.zone_name
    )
    duplicate = next(
        (
            r for r in existing
            if r.name.rstrip(".").lower() == fqdn_clean and r.record_type == item.record_type
            and (not allows_multiple_values or r.data == data)
        ),
        None,
    )
    if duplicate is not None:
        raise DriftConflictError(
            f"A {item.record_type} record now exists at '{item.fqdn}' — created by someone else "
            "since this request was submitted."
        )

    ttl = item.ttl or 300
    record = RecordDTO(ref="", zone_ref=zone.micetro_ref, name=item.fqdn, record_type=item.record_type, ttl=str(ttl), data=data)
    provider.create_record(zone.micetro_ref, record, allow_multiple_at_name=allows_multiple_values)


def _execute_modify(provider: MicetroProvider, zone: DnsZone, item: DnsRequestItem) -> None:
    expected = item.expected_current_value or {}
    ref = expected.get("ref")
    if not ref:
        raise RuntimeError("Missing source record reference for MODIFY")

    current = _get_record_or_none(provider, ref, zone.zone_name)
    if current is None:
        raise DriftConflictError(
            f"Record '{item.fqdn}' no longer exists in Micetro — it was likely deleted by another "
            "request since this one was submitted. Refusing to modify a deleted record."
        )
    if current.data != expected.get("value"):
        raise DriftConflictError(
            f"Record '{item.fqdn}' changed since this request was submitted — refusing to overwrite "
            "an unreviewed change. Create a new request against the current value."
        )

    ttl = item.ttl or expected.get("ttl") or 300
    data = encode(item.record_type, item.new_value or {})
    provider.modify_record(ref, {"data": data, "ttl": str(ttl)})


def _execute_delete(provider: MicetroProvider, zone: DnsZone, item: DnsRequestItem) -> None:
    expected = item.expected_current_value or {}
    ref = expected.get("ref")
    if not ref:
        raise RuntimeError("Missing source record reference for DELETE")

    current = _get_record_or_none(provider, ref, zone.zone_name)
    if current is None:
        # Already gone (e.g. a competing DELETE request executed first) — the
        # end state we wanted is already true, so treat this as a no-op
        # success rather than a conflict.
        return
    if current.data != expected.get("value"):
        raise DriftConflictError(
            f"Record '{item.fqdn}' changed since this request was submitted — refusing to delete to "
            "avoid removing unintended changes. Create a new request against the current value."
        )

    provider.delete_record(ref)
