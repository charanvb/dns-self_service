from datetime import datetime, timedelta, timezone

from sqlalchemy.dialects.postgresql import insert as pg_insert

from shared.models.requests import DnsRequestReferenceCounter


def allocate_request_reference(session) -> str:
    india_timezone = timezone(timedelta(hours=5, minutes=30))
    request_date = datetime.now(india_timezone).date()
    statement = pg_insert(DnsRequestReferenceCounter).values(request_date=request_date, last_number=1)
    statement = statement.on_conflict_do_update(
        index_elements=["request_date"],
        set_={"last_number": DnsRequestReferenceCounter.last_number + 1},
    ).returning(DnsRequestReferenceCounter.last_number)
    sequence = session.execute(statement).scalar_one()
    # Zero-padded to 3 digits normally (DNS210126001) but never truncated —
    # past 999/day the sequence just grows to 4+ digits instead of failing.
    return f"DNS{request_date:%d%m%y}{sequence:03d}"