# Shared validators (FQDN shape, TTL bounds) reused by every record-type validator.
import re

_LABEL_RE = re.compile(r"^(?!-)[A-Za-z0-9-]{1,63}(?<!-)$")
_LABEL_ALLOW_UNDERSCORE_RE = re.compile(r"^(?!-)[A-Za-z0-9-_]{1,63}(?<!-)$")


class ValidationError(Exception):
    def __init__(self, field: str, message: str):
        self.field = field
        self.message = message
        super().__init__(f"{field}: {message}")


def validate_fqdn(
    fqdn: str,
    zone_name: str,
    record_type: str | None = None,
    allow_underscore: bool | None = None,
) -> None:
    fqdn = fqdn.rstrip(".")
    zone_name = zone_name.rstrip(".")
    if not fqdn:
        raise ValidationError("fqdn", "Enter the domain name you want to change (e.g. api)")
    if fqdn != zone_name and not fqdn.endswith("." + zone_name):
        raise ValidationError(
            "fqdn",
            f"'{fqdn}' is outside the zone {zone_name} — this record must end with .{zone_name} "
            f"(e.g. api.{zone_name}), or leave the name blank for the zone root.",
        )
    if len(fqdn) > 253:
        raise ValidationError("fqdn", "That name is too long (DNS names are limited to 253 characters) — shorten it.")

    if allow_underscore is None:
        # Underscores are standard in DNS labels for TXT (DKIM, DMARC) and CNAME records
        allow_underscore = record_type in ("TXT", "CNAME")

    label_re = _LABEL_ALLOW_UNDERSCORE_RE if allow_underscore else _LABEL_RE
    for label in fqdn.split("."):
        if not label_re.match(label):
            allowed = "letters, numbers, hyphens, and underscores" if allow_underscore else "letters, numbers, and hyphens"
            raise ValidationError(
                "fqdn",
                f"'{label}' isn't a valid part of a domain name — each part may only contain {allowed}, "
                "and can't start or end with a hyphen.",
            )


def validate_ttl(ttl, min_ttl: int = 60, max_ttl: int = 86400) -> int:
    try:
        ttl_int = int(ttl)
    except (TypeError, ValueError):
        raise ValidationError("ttl", "TTL (Time To Live) must be a whole number of seconds, e.g. 300")
    if not (min_ttl <= ttl_int <= max_ttl):
        raise ValidationError(
            "ttl",
            f"TTL must be between {min_ttl} and {max_ttl} seconds (how long DNS resolvers may cache this "
            "record). 300 is a safe default — lower values make changes take effect faster.",
        )
    return ttl_int
