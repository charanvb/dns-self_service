import json
import logging

from shared.observability.logging import CloudJsonFormatter


def test_cloud_json_formatter_includes_safe_workflow_correlation_fields():
    record = logging.LogRecord(
        name="workflow.worker",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="workflow item claimed",
        args=(),
        exc_info=None,
    )
    record.request_id = 120
    record.operation_id = 450
    record.attempt_id = "attempt-1"
    record.state = "PROCESSING"
    record.event_type = "REQUEST_SUBMITTED"
    record.error_type = "HTTPError"
    record.delivery_error = "Logic App returned HTTP 400."

    entry = json.loads(CloudJsonFormatter().format(record))

    assert entry["severity"] == "INFO"
    assert entry["message"] == "workflow item claimed"
    assert entry["request_id"] == 120
    assert entry["operation_id"] == 450
    assert entry["attempt_id"] == "attempt-1"
    assert entry["state"] == "PROCESSING"
    assert entry["event_type"] == "REQUEST_SUBMITTED"
    assert entry["error_type"] == "HTTPError"
    assert entry["delivery_error"] == "Logic App returned HTTP 400."