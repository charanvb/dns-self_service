import argparse
import logging
import os

from shared.database.session import get_session_factory
from shared.observability import configure_cloud_logging
from shared.workflows.inventory_sync import run_inventory_sync
from shared.workflows.notifications import send_approval_reminders, send_pending_notifications

configure_cloud_logging()
logger = logging.getLogger("shared.worker")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=("inventory-sync", "queue", "notifications", "reminders"), default="inventory-sync")
    parser.add_argument("--request-id", type=int)
    arguments = parser.parse_args()

    if arguments.mode == "reminders":
        reminded = send_approval_reminders(get_session_factory())
        notifications_sent = send_pending_notifications(get_session_factory())
        logger.info(
            "approval reminder run completed",
            extra={
                "action": "notification.reminder_run_completed",
                "state": "COMPLETED",
                "reminded_count": reminded,
                "notification_count": notifications_sent,
            },
        )
        return 0

    if arguments.mode == "notifications":
        if arguments.request_id is None:
            parser.error("--request-id is required in notifications mode")
        notifications_sent = send_pending_notifications(
            get_session_factory(),
            request_id=arguments.request_id,
            event_types=("REQUEST_SUBMITTED", "APPROVAL_REQUIRED"),
        )
        logger.info(
            "submission notification batch completed",
            extra={
                "request_id": arguments.request_id,
                "action": "notification.submission_batch_completed",
                "state": "COMPLETED",
                "notification_count": notifications_sent,
            },
        )
        return 0

    if arguments.mode == "queue":
        from shared.workflows.execution import run_queue_batch

        processed = run_queue_batch(max_items=int(os.environ.get("WORKFLOW_BATCH_SIZE", "20")))
        notifications_sent = send_pending_notifications(get_session_factory())
        logger.info(
            "workflow batch completed",
            extra={
                "action": "workflow.batch_completed",
                "state": "COMPLETED",
                "outcome": "SUCCESS",
                "operation_count": processed,
                "notification_count": notifications_sent,
            },
        )
        return 0

    synced = run_inventory_sync()
    logger.info(
        "inventory sync completed",
        extra={"action": "inventory_sync.completed", "state": "COMPLETED", "outcome": "SUCCESS",
               "zones_synced": synced},
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())