from datetime import datetime, timezone

import pytest

from unittest.mock import MagicMock

from shared.workflows.azure_backup import (
    advance_azure_soa_record,
    next_soa_serial,
    normalize_azure_zone_name,
    update_azure_soa_serial,
)


def test_azure_backup_sdk_imports():
    from azure.identity import ClientAssertionCredential
    from azure.mgmt.dns import DnsManagementClient
    from azure.mgmt.resource.resources import ResourceManagementClient
    from azure.storage.blob import BlobServiceClient
    from google.auth.transport.requests import Request
    from google.oauth2.id_token import fetch_id_token

    assert all(
        callable(symbol)
        for symbol in (
            ClientAssertionCredential,
            DnsManagementClient,
            ResourceManagementClient,
            BlobServiceClient,
            Request,
            fetch_id_token,
        )
    )


def test_next_soa_serial_starts_today_at_zero():
    now = datetime(2026, 10, 19, 1, 2, tzinfo=timezone.utc)

    assert next_soa_serial("2026101807", now) == 2026101900


def test_azure_zone_name_removes_trailing_dot_and_case():
    assert normalize_azure_zone_name("Web1.Com.") == "web1.com"


def test_next_soa_serial_increments_same_day():
    now = datetime(2026, 10, 19, 1, 2, tzinfo=timezone.utc)

    assert next_soa_serial("2026101907", now) == 2026101908


def test_next_soa_serial_rejects_more_than_two_daily_digits():
    now = datetime(2026, 10, 19, 1, 2, tzinfo=timezone.utc)

    with pytest.raises(ValueError, match="two-digit sequence"):
        next_soa_serial("2026101999", now)


def test_next_soa_serial_rejects_non_numeric_current_value():
    with pytest.raises(ValueError, match="not numeric"):
        next_soa_serial("not-a-serial")


def test_azure_soa_update_changes_only_serial():
    soa_set = MagicMock()
    soa_set.properties.soa_record.serial_number = 2026101800
    soa_set.properties.soa_record.host = "ns1.example.com."
    soa_set.properties.soa_record.email = "admin.example.com."
    soa_set.properties.soa_record.refresh_time = 3600
    soa_set.properties.soa_record.retry_time = 600
    soa_set.properties.soa_record.expire_time = 604800
    soa_set.properties.soa_record.minimum_ttl = 300
    now = datetime(2026, 10, 19, tzinfo=timezone.utc)

    old_serial, new_serial = advance_azure_soa_record(soa_set, now)

    assert (old_serial, new_serial) == ("2026101800", "2026101900")
    assert soa_set.properties.soa_record.host == "ns1.example.com."
    assert soa_set.properties.soa_record.email == "admin.example.com."
    assert soa_set.properties.soa_record.refresh_time == 3600
    assert soa_set.properties.soa_record.retry_time == 600
    assert soa_set.properties.soa_record.expire_time == 604800
    assert soa_set.properties.soa_record.minimum_ttl == 300


def test_azure_soa_update_uses_etag_and_verifies_readback():
    from azure.core import MatchConditions

    soa_set = MagicMock(etag="etag-before", id="/subscriptions/sub/resourceGroups/qa/soa")
    soa_set.properties.soa_record.serial_number = 2026101800
    verified_set = MagicMock()
    verified_set.properties.soa_record.serial_number = 2026101900
    dns_client = MagicMock()
    dns_client.record_sets.get.side_effect = [soa_set, verified_set]
    now = datetime(2026, 10, 19, tzinfo=timezone.utc)

    result = update_azure_soa_serial(dns_client, "qa-rg", "example.com", now)

    assert result == ("2026101800", "2026101900", soa_set.id)
    dns_client.record_sets.update.assert_called_once_with(
        "qa-rg",
        "example.com",
        "@",
        "SOA",
        soa_set,
        etag="etag-before",
        match_condition=MatchConditions.IfNotModified,
    )