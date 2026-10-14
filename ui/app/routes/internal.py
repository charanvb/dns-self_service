# Internal endpoints for scheduled background workflows (Cloud Scheduler is the
# only caller — never exposed in the UI nav). Each workflow from the platform
# task list (inventory sync, approval-check, notify, executor, monitor, backup)
# gets one endpoint here as it's built, all sharing the same auth check.
#
# Auth: a shared secret in the X-Internal-Token header, compared to the
# INTERNAL_WORKFLOW_TOKEN env var (Secret Manager-backed). Simple and explicit —
# does not depend on how/whether IAP is configured in front of the service.
import logging
import os

from fastapi import APIRouter, Header, HTTPException

from shared.workflows.inventory_sync import run_inventory_sync

logger = logging.getLogger("ui.routes.internal")

router = APIRouter(prefix="/internal/workflows", tags=["internal"])


def _check_token(x_internal_token: str | None) -> None:
    expected = os.environ.get("INTERNAL_WORKFLOW_TOKEN")
    if not expected or x_internal_token != expected:
        raise HTTPException(status_code=403, detail="Forbidden")


@router.post("/inventory-sync")
def trigger_inventory_sync(x_internal_token: str | None = Header(default=None)):
    _check_token(x_internal_token)
    try:
        synced = run_inventory_sync()
    except Exception as exc:
        logger.exception("inventory sync workflow failed")
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return {"status": "ok", "zones_synced": synced}
