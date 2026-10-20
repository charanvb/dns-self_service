# Shared helper for firing the `shared.worker` Cloud Run Job immediately (instead
# of waiting for the next scheduled run) — used by both notification delivery and
# request execution triggers so there's one place that knows how to call the
# Cloud Run Jobs REST API with container-arg overrides.
import logging
import os

logger = logging.getLogger("workflow.job_trigger")


def trigger_worker_job(run_url_env: str, args: list[str], log_context: dict) -> None:
    run_url = os.environ.get(run_url_env, "").strip()
    if not run_url:
        logger.warning(
            "worker job trigger is not configured",
            extra={**log_context, "action": "worker_job.url_missing", "state": "SKIPPED", "env_var": run_url_env},
        )
        return

    session = None
    try:
        from google.auth import default
        from google.auth.transport.requests import AuthorizedSession

        credentials, _ = default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
        session = AuthorizedSession(credentials)
        response = session.post(
            run_url,
            json={"overrides": {"containerOverrides": [{"name": "worker", "args": args}]}},
            timeout=10,
        )
        response.raise_for_status()
    except Exception:
        logger.exception(
            "worker job could not be started",
            extra={**log_context, "action": "worker_job.start_failed", "state": "PENDING"},
        )
    else:
        logger.info(
            "worker job started",
            extra={**log_context, "action": "worker_job.started", "state": "STARTED", "worker_args": args},
        )
    finally:
        if session is not None:
            session.close()
