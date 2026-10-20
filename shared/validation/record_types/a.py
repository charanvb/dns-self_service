import ipaddress

from shared.validation.common import ValidationError


def validate(value: dict) -> dict:
    ipv4 = str(value.get("ipv4", "")).strip()
    try:
        ipaddress.IPv4Address(ipv4)
    except ValueError:
        raise ValidationError(
            "ipv4",
            f"'{ipv4}' isn't a valid IPv4 address. Use four numbers 0-255 separated by dots, "
            "e.g. 192.0.2.10",
        )
    return {"ipv4": ipv4}
