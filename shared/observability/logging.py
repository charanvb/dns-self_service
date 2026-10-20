import json
import logging
import sys
from datetime import datetime, timezone

_CORRELATION_FIELDS = (
    "request_id",
    "request_reference",
    "operation_id",
    "attempt_id",
    "event_id",
    "actor_id",
    "action",
    "state",
    "outcome",
    "provider",
    "worker_id",
    "entity_type",
    "entity_id",
    "zones_synced",
    "zones_total",
    "zones_newly_missing",
    "event_type",
    "error_type",
    "delivery_error",
    "recipient_email",
    "fqdn",
    "record_type",
    "gate_type",
    "reminded_count",
    "zone_name",
    "backup_location",
    "record_set_count",
    "micetro_soa_serial_old",
    "micetro_soa_serial_new",
    "azure_resource_group",
    "azure_soa_serial_old",
    "azure_soa_serial_new",
)


class CloudJsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "timestamp": datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
            "severity": record.levelname,
            "message": record.getMessage(),
            "logger": record.name,
        }
        for field in _CORRELATION_FIELDS:
            value = getattr(record, field, None)
            if value is not None:
                entry[field] = value
        if record.exc_info:
            entry["exception"] = self.formatException(record.exc_info)
        return json.dumps(entry, separators=(",", ":"), default=str)


def configure_cloud_logging() -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(CloudJsonFormatter())
    root_logger = logging.getLogger()
    root_logger.handlers.clear()
    root_logger.addHandler(handler)
    root_logger.setLevel(logging.INFO)

    from shared.observability.audit import install_audit_log_export

    install_audit_log_export()