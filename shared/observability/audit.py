import logging

from sqlalchemy import event
from sqlalchemy.orm import Session

from shared.models.execution import AuditLog

logger = logging.getLogger("audit")
_PENDING_AUDIT_EVENTS = "pending_audit_log_events"
_installed = False


def _capture_audit_rows(session: Session, _flush_context, _instances) -> None:
    pending = session.info.setdefault(_PENDING_AUDIT_EVENTS, [])
    for row in session.new:
        if isinstance(row, AuditLog):
            pending.append(
                {
                    "request_id": row.request_id,
                    "actor_id": row.user_id,
                    "action": row.action,
                    "entity_type": row.entity_type,
                    "entity_id": row.entity_id,
                    "state": "COMMITTED",
                }
            )


def _log_committed_audit_rows(session: Session) -> None:
    for audit_event in session.info.pop(_PENDING_AUDIT_EVENTS, []):
        logger.info("audit event committed", extra=audit_event)


def _discard_rolled_back_audit_rows(session: Session, _previous_transaction) -> None:
    session.info.pop(_PENDING_AUDIT_EVENTS, None)


def install_audit_log_export() -> None:
    global _installed
    if _installed:
        return
    event.listen(Session, "before_flush", _capture_audit_rows)
    event.listen(Session, "after_commit", _log_committed_audit_rows)
    event.listen(Session, "after_rollback", _discard_rolled_back_audit_rows)
    _installed = True