import argparse
import logging
import os

from shared.database.session import get_session_factory
from shared.observability import configure_cloud_logging
from shared.workflows.inventory_sync import run_inventory_sync
from shared.workflows.notifications import send_pending_notifications

configure_cloud_logging()
logger = logging.getLogger("shared.worker")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=("inventory-sync", "queue"), default="inventory-sync")
    arguments = parser.parse_args()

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