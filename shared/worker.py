import logging

from shared.workflows.inventory_sync import run_inventory_sync

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s [%(name)s] %(message)s")
logger = logging.getLogger("shared.worker")


def main() -> int:
    synced = run_inventory_sync()
    logger.info("inventory sync completed: zones_synced=%d", synced)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())