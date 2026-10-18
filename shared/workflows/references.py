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
    if sequence > 99:
        raise RuntimeError("Daily DNS request reference limit (99) has been reached")
    return f"DNS{request_date:%d%m%y}{sequence:02d}"