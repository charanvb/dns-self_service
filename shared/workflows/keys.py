import hashlib
import json


def dns_conflict_key(provider: str, zone_ref: str, fqdn: str, record_type: str) -> str:
    identity = json.dumps(
        [provider.strip().lower(), zone_ref.strip(), fqdn.strip().rstrip(".").lower(), record_type.strip().upper()],
        separators=(",", ":"),
    )
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def dns_name_conflict_key(provider: str, zone_ref: str, fqdn: str) -> str:
    identity = json.dumps(
        [provider.strip().lower(), zone_ref.strip(), fqdn.strip().rstrip(".").lower()],
        separators=(",", ":"),
    )
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()