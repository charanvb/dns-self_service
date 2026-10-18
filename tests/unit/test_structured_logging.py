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
    record.zone_name = "example.com"
    record.backup_location = "https://storage.example/container/backup.json"
    record.record_set_count = 12
    record.micetro_soa_serial_old = "2026101800"
    record.micetro_soa_serial_new = "2026101900"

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
    assert entry["zone_name"] == "example.com"
    assert entry["backup_location"].endswith("backup.json")
    assert entry["record_set_count"] == 12
    assert entry["micetro_soa_serial_old"] == "2026101800"
    assert entry["micetro_soa_serial_new"] == "2026101900"