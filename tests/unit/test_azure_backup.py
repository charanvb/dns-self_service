from datetime import datetime, timezone

import pytest

from unittest.mock import MagicMock

from shared.workflows.azure_backup import (
    next_soa_serial,
    normalize_azure_zone_name,
    update_micetro_soa_serial,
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


def test_micetro_soa_update_changes_only_serial_and_verifies_readback():
    zone = MagicMock(micetro_ref="zones/1", zone_name="example.com.")
    original = MagicMock(ref="dnsRecords/soa", data="ns1.example.com.\tadmin.example.com.\t2026101800\t3600\t600\t604800\t300")
    updated = MagicMock(
        ref=original.ref,
        data="ns1.example.com.\tadmin.example.com.\t2026101900\t3600\t600\t604800\t300",
    )
    provider = MagicMock()
    provider.find_records_by_name.return_value = [original]
    provider.get_record.return_value = updated
    now = datetime(2026, 10, 19, tzinfo=timezone.utc)

    old_serial, new_serial, record_ref = update_micetro_soa_serial(provider, zone, now)

    assert (old_serial, new_serial, record_ref) == (
        "2026101800",
        "2026101900",
        "dnsRecords/soa",
    )
    provider.modify_record.assert_called_once_with(
        "dnsRecords/soa",
        {"data": "ns1.example.com.\tadmin.example.com.\t2026101900\t3600\t600\t604800\t300"},
    )