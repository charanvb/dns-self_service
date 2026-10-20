import ipaddress

from shared.validation.common import ValidationError


def validate(value: dict) -> dict:
    ipv6 = str(value.get("ipv6", "")).strip()
    try:
        ipaddress.IPv6Address(ipv6)
    except ValueError:
        raise ValidationError(
            "ipv6",
            f"'{ipv6}' isn't a valid IPv6 address. Use groups of hex digits separated by colons, "
            "e.g. 2001:db8::1 (:: represents consecutive zero groups)",
        )
    return {"ipv6": ipv6}
