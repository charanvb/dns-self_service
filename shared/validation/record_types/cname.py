import ipaddress
import re

from shared.validation.common import ValidationError

# Valid DNS hostname labels (Letters-Digits-Hyphens-Underscores) — allows underscores
# for DKIM selectors, Azure domain verification (_asuid), and cloud targets.
# Hard-caps input length BEFORE regex matching to avoid pathological-length inputs.
_HOSTNAME_RE = re.compile(r"^(?!-)[A-Za-z0-9-_]{1,63}(?<!-)(\.(?!-)[A-Za-z0-9-_]{1,63}(?<!-))*\.?$")
_MAX_HOSTNAME_LEN = 253


def _is_ip_literal(text: str) -> bool:
    try:
        ipaddress.ip_address(text.rstrip("."))
    except ValueError:
        return False
    return True


def validate(value: dict) -> dict:
    target = str(value.get("target", "")).strip()
    if not target:
        raise ValidationError("target", "Enter the domain name this record should point to, e.g. backend.example.com")
    if len(target) > _MAX_HOSTNAME_LEN:
        raise ValidationError("target", f"That target is too long (max {_MAX_HOSTNAME_LEN} characters) — shorten it.")
    if not _HOSTNAME_RE.match(target):
        raise ValidationError(
            "target",
            f"'{target}' isn't a valid domain name. Enter a plain hostname only — no http://, paths, "
            "or ports — e.g. backend.example.com",
        )
    if _is_ip_literal(target):
        raise ValidationError(
            "target",
            f"'{target}' is an IP address, not a hostname — CNAME must point to a domain name "
            "(e.g. backend.example.com). Use an A/AAAA record to point directly at an IP.",
        )
    return {"target": target}

