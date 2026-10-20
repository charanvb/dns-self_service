# Per-REQUESTOR daily request cap, configurable by CLOUDOPS_ADMIN via system_config.
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from shared.models.requests import DnsRequest
from shared.models.system import SystemConfig
from shared.support import contact_support

RATE_LIMIT_CONFIG_KEY = "requestor_rate_limit_per_24h"
DEFAULT_RATE_LIMIT = 2
# Roles exempt from the rate limit — they're trusted/accountable differently
# (ZONE_ADMIN approves others' work, CLOUDOPS_ADMIN is fully trusted).
EXEMPT_ROLES = {"ZONE_ADMIN", "CLOUDOPS_ADMIN"}


class RateLimitExceeded(Exception):
    def __init__(self, limit: int):
        self.limit = limit
        super().__init__(
            f"You've submitted {limit} DNS request(s) in the last 24 hours, which is today's limit. "
            "If you have more than one change, combine them into a single request instead of several. "
            f"{contact_support('For an urgent exception,')}"
        )


def get_rate_limit(session: Session) -> int:
    row = session.get(SystemConfig, RATE_LIMIT_CONFIG_KEY)
    if row is None:
        return DEFAULT_RATE_LIMIT
    try:
        return int(row.value)
    except (TypeError, ValueError):
        return DEFAULT_RATE_LIMIT


def check_request_rate_limit(session: Session, user_id: int, roles: list[str]) -> None:
    """Raises RateLimitExceeded if this user has hit their rolling-24h request
    cap. Counts per REQUEST (not per record item) — a request with many items
    still only counts once. ZONE_ADMIN/CLOUDOPS_ADMIN are exempt.

    Serializes concurrent calls for the SAME user via a Postgres advisory
    transaction lock — without this, two simultaneous submissions could both
    pass the "under limit" check before either commits (TOCTOU), silently
    exceeding the cap. The lock is released automatically when the caller's
    transaction commits/rolls back, which only happens once the new
    dns_requests row has actually been inserted — so the next concurrent
    caller's count query is guaranteed to see it.
    """
    if EXEMPT_ROLES.intersection(roles):
        return

    session.execute(text("SELECT pg_advisory_xact_lock(:uid)"), {"uid": user_id})

    limit = get_rate_limit(session)
    window_start = datetime.now(timezone.utc) - timedelta(hours=24)
    count = session.scalar(
        select(func.count())
        .select_from(DnsRequest)
        .where(
            DnsRequest.requestor_id == user_id,
            DnsRequest.created_at >= window_start,
            DnsRequest.status.notin_(("REJECTED", "FAILED")),
        )
    )
    if count >= limit:
        raise RateLimitExceeded(limit)
