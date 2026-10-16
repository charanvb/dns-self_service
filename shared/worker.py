import logging

from shared.observability import configure_cloud_logging
from shared.workflows.inventory_sync import run_inventory_sync

configure_cloud_logging()
logger = logging.getLogger("shared.worker")


def main() -> int:
    synced = run_inventory_sync()
    logger.info(
        "inventory sync completed",
        extra={"action": "inventory_sync.completed", "state": "COMPLETED", "outcome": "SUCCESS"},
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())