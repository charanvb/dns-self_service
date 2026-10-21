from shared.validation.common import ValidationError
from shared.validation.record_types.cname import _HOSTNAME_RE, _MAX_HOSTNAME_LEN, _is_ip_literal


def validate(value: dict) -> dict:
    priority_raw = value.get("priority", "")
    try:
        priority = int(priority_raw)
    except (TypeError, ValueError):
        raise ValidationError("priority", "Priority must be a whole number (lower numbers are preferred), e.g. 10")
    if not (0 <= priority <= 65535):
        raise ValidationError("priority", "Priority must be between 0 and 65535")

    target = str(value.get("target", "")).strip()
    if not target:
        raise ValidationError("target", "Enter the mail server's hostname this record should point to, e.g. mail.example.com")
    if len(target) > _MAX_HOSTNAME_LEN:
        raise ValidationError("target", f"That target is too long (max {_MAX_HOSTNAME_LEN} characters) — shorten it.")
    if not _HOSTNAME_RE.match(target):
        raise ValidationError(
            "target",
            f"'{target}' isn't a valid mail server hostname. Enter a plain hostname only, e.g. mail.example.com",
        )
    if _is_ip_literal(target):
        raise ValidationError(
            "target",
            f"'{target}' is an IP address, not a hostname — MX must point to a mail server's domain name "
            "(e.g. mail.example.com), per RFC 5321.",
        )
    return {"priority": priority, "target": target}
