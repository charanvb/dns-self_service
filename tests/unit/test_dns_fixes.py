import unittest
from unittest.mock import MagicMock, patch
import time

from shared.validation.common import validate_fqdn, ValidationError
from shared.validation.record_types.cname import validate as validate_cname
from shared.validation.registry import SUPPORTED_RECORD_TYPES, RECORD_TYPE_VALIDATORS
from shared.micetro.encoding import encode
from shared.micetro.client import MicetroClient, _SESSION_CACHE, _SESSION_LOCK
from shared.micetro.provider import MicetroProvider, _to_relative_name


class TestFqdnValidation(unittest.TestCase):
    def test_txt_fqdn_allows_underscores(self):
        # DKIM selector
        validate_fqdn("default._domainkey.example.com", "example.com", record_type="TXT")
        # DMARC
        validate_fqdn("_dmarc.example.com", "example.com", record_type="TXT")
        # Multiple underscores in label
        validate_fqdn("_asuid.sub_domain.example.com", "example.com", record_type="TXT")

    def test_cname_fqdn_allows_underscores(self):
        # DKIM CNAME delegation
        validate_fqdn("selector1._domainkey.example.com", "example.com", record_type="CNAME")
        # Azure / domain verification CNAME
        validate_fqdn("_acme-challenge.example.com", "example.com", record_type="CNAME")

    def test_a_record_rejects_underscores(self):
        with self.assertRaises(ValidationError) as ctx:
            validate_fqdn("_badhost.example.com", "example.com", record_type="A")
        self.assertIn("isn't a valid part of a domain name", str(ctx.exception))

    def test_cname_value_target_allows_underscores(self):
        # CNAME target pointing to DKIM or cloud provider service with underscores
        val = validate_cname({"target": "s1._domainkey.provider.net"})
        self.assertEqual(val["target"], "s1._domainkey.provider.net")

        val2 = validate_cname({"target": "_dmarc.customdomain.org."})
        self.assertEqual(val2["target"], "_dmarc.customdomain.org.")

    def test_cname_target_rejects_ipv4_literal(self):
        with self.assertRaises(ValidationError) as ctx:
            validate_cname({"target": "10.0.0.1"})
        self.assertIn("IP address", str(ctx.exception))

    def test_cname_target_rejects_ipv6_literal(self):
        # IPv6's colons already fail the hostname-shape check before the
        # IP-literal check runs — still correctly rejected either way.
        with self.assertRaises(ValidationError):
            validate_cname({"target": "2001:db8::1"})

    def test_mx_target_rejects_ip_literal(self):
        from shared.validation.registry import validate_record_value

        with self.assertRaises(ValidationError) as ctx:
            validate_record_value("MX", {"priority": 10, "target": "10.0.0.1"})
        self.assertIn("IP address", str(ctx.exception))


class TestMxRecordSupport(unittest.TestCase):
    # MX was previously removed (unverified Micetro data-tab-layout) but was
    # explicitly re-added per 2026-10-21 product decision (approval routing
    # to AVANADE_APPROVER needs it) — see /memories/repo/micetro-api.md.
    def test_mx_is_supported(self):
        self.assertIn("MX", SUPPORTED_RECORD_TYPES)
        self.assertIn("MX", RECORD_TYPE_VALIDATORS)

    def test_mx_encoding(self):
        self.assertEqual(encode("MX", {"priority": 10, "target": "mail.example.com"}), "10\tmail.example.com")

    def test_mx_validator_rejects_bad_priority(self):
        from shared.validation.registry import validate_record_value

        with self.assertRaises(ValidationError):
            validate_record_value("MX", {"priority": "not-a-number", "target": "mail.example.com"})


class TestMicetroSessionCaching(unittest.TestCase):
    def setUp(self):
        with _SESSION_LOCK:
            _SESSION_CACHE.clear()

    @patch("shared.micetro.client.requests.post")
    def test_session_cached_and_reused(self, mock_post):
        mock_response = MagicMock()
        mock_response.raise_for_status.return_value = None
        mock_response.json.return_value = {"result": {"session": "token-12345"}}
        mock_post.return_value = mock_response

        client = MicetroClient(
            base_url="https://micetro.test/mmws/api/v2",
            username="testuser",
            password="testpassword",
        )

        token1 = client._ensure_token()
        self.assertEqual(token1, "token-12345")
        self.assertEqual(mock_post.call_count, 1)

        # Second call should reuse cached token
        token2 = client._ensure_token()
        self.assertEqual(token2, "token-12345")
        self.assertEqual(mock_post.call_count, 1)

    @patch("shared.micetro.client.requests.post")
    def test_session_eviction_on_invalidation(self, mock_post):
        mock_post_resp = MagicMock()
        mock_post_resp.raise_for_status.return_value = None
        mock_post_resp.json.return_value = {"result": {"session": "token-abc"}}
        mock_post.return_value = mock_post_resp

        client = MicetroClient(
            base_url="https://micetro.test/mmws/api/v2",
            username="testuser",
            password="testpassword",
        )

        token = client._ensure_token()
        self.assertEqual(token, "token-abc")
        self.assertIn(client._cache_key, _SESSION_CACHE)

        # Evict cache
        client._invalidate_cached_token()
        self.assertNotIn(client._cache_key, _SESSION_CACHE)


class TestMicetroBaseUrlNormalization(unittest.TestCase):
    def test_host_only_url_gets_default_api_path(self):
        client = MicetroClient(
            base_url="https://ssportal-qa.unilever.com",
            username="testuser",
            password="testpassword",
        )
        self.assertEqual(client.base_url, "https://ssportal-qa.unilever.com/mmws/api/v2")

    def test_mmws_api_url_gets_version_suffix(self):
        client = MicetroClient(
            base_url="https://ssportal-qa.unilever.com/mmws/api",
            username="testuser",
            password="testpassword",
        )
        self.assertEqual(client.base_url, "https://ssportal-qa.unilever.com/mmws/api/v2")

    def test_v2_url_is_preserved(self):
        client = MicetroClient(
            base_url="https://ssportal-qa.unilever.com/mmws/api/v2",
            username="testuser",
            password="testpassword",
        )
        self.assertEqual(client.base_url, "https://ssportal-qa.unilever.com/mmws/api/v2")


class TestTargetedRecordLookup(unittest.TestCase):
    @patch.object(MicetroClient, "get")
    def test_find_records_by_name_apex(self, mock_get):
        mock_get.return_value = {
            "result": {
                "dnsRecords": [
                    {
                        "ref": "dnsRecords/1",
                        "name": "@",
                        "type": "TXT",
                        "data": "v=spf1 -all",
                        "ttl": 3600,
                    }
                ]
            }
        }
        provider = MicetroProvider(client=MagicMock(spec=MicetroClient))
        provider.client.get = mock_get

        records = provider.find_records_by_name(
            zone_ref="dnsZones/123",
            fqdn="example.com",
            record_type="TXT",
            zone_name="example.com",
        )

        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].name, "example.com")
        self.assertEqual(records[0].record_type, "TXT")
        self.assertEqual(records[0].data, "v=spf1 -all")

        # Verify query parameters
        mock_get.assert_called_once()
        args, kwargs = mock_get.call_args
        self.assertIn("filter", kwargs["params"])
        self.assertIn("type=TXT", kwargs["params"]["filter"])

    def test_lookup_failure_does_not_return_empty_and_allow_duplicate(self):
        client = MagicMock(spec=MicetroClient)
        client.get.side_effect = [RuntimeError("compound filter rejected"), RuntimeError("fallback failed")]
        provider = MicetroProvider(client=client)
        with self.assertRaisesRegex(RuntimeError, "refusing to assume the record is absent"):
            provider.find_records_by_name(
                zone_ref="dnsZones/123",
                fqdn="api.example.com",
                record_type="A",
                zone_name="example.com",
            )


class TestMicetroRecordPagination(unittest.TestCase):
    def test_filtered_pseudo_records_do_not_shift_page_offsets(self):
        client = MagicMock(spec=MicetroClient)
        page_rows = {
            0: [
                {"ref": "comment-1", "name": "", "type": "Comment"},
                {"ref": "record-a", "name": "a", "type": "A", "data": "192.0.2.1"},
            ],
            1: [
                {"ref": "record-a", "name": "a", "type": "A", "data": "192.0.2.1"},
                {"ref": "comment-2", "name": "", "type": "Comment"},
            ],
            2: [
                {"ref": "record-b", "name": "b", "type": "A", "data": "192.0.2.2"},
                {"ref": "comment-3", "name": "", "type": "Comment"},
            ],
            3: [{"ref": "record-b", "name": "b", "type": "A", "data": "192.0.2.2"}],
        }
        client.get.side_effect = lambda _path, params: {
            "dnsRecords": page_rows[params["offset"]],
            "totalResults": 4,
        }
        provider = MicetroProvider(client=client)

        records = provider.list_all_records("dnsZones/1", page_size=2, zone_name="example.com")

        self.assertEqual([record.ref for record in records], ["record-a", "record-b"])
        self.assertEqual(
            [call.kwargs["params"]["offset"] for call in client.get.call_args_list],
            [0, 2],
        )


class TestMicetroNameConversions(unittest.TestCase):
    def test_apex_relative_name_is_empty_for_writes(self):
        self.assertEqual(_to_relative_name("web1.com", "web1.com"), "")
        self.assertEqual(_to_relative_name("web1.com.", "web1.com."), "")


class TestTxtMultiValueCreateConflict(unittest.TestCase):
    """TXT is the one record type allowed to have several independent values
    at the same name — the create-time conflict check must only treat an
    exact-text match as a duplicate, not any existing TXT record at that name."""

    def _make_item(self, record_type, fqdn, text, ttl=300):
        item = MagicMock()
        item.record_type = record_type
        item.fqdn = fqdn
        item.ttl = ttl
        item.new_value = {"text": text}
        return item

    def test_txt_new_distinct_value_is_not_a_conflict(self):
        from shared.dns_provider.base import RecordDTO
        from shared.executor.engine import _execute_create

        zone = MagicMock(micetro_ref="dnsZones/1", zone_name="example.com")
        provider = MagicMock()
        provider.find_records_by_name.return_value = [
            RecordDTO(ref="dnsRecords/1", zone_ref="dnsZones/1", name="example.com",
                      record_type="TXT", ttl="3600", data="v=spf1 -all"),
        ]
        item = self._make_item("TXT", "example.com", "google-site-verification=abc123")

        _execute_create(provider, zone, item)
        provider.create_record.assert_called_once()

    def test_txt_exact_duplicate_text_is_a_conflict(self):
        from shared.dns_provider.base import RecordDTO
        from shared.executor.engine import _execute_create, DriftConflictError

        zone = MagicMock(micetro_ref="dnsZones/1", zone_name="example.com")
        provider = MagicMock()
        provider.find_records_by_name.return_value = [
            RecordDTO(ref="dnsRecords/1", zone_ref="dnsZones/1", name="example.com",
                      record_type="TXT", ttl="3600", data="v=spf1 -all"),
        ]
        item = self._make_item("TXT", "example.com", "v=spf1 -all")

        with self.assertRaises(DriftConflictError):
            _execute_create(provider, zone, item)
        provider.create_record.assert_not_called()

    def test_a_record_distinct_value_is_not_a_conflict(self):
        # DNS allows multiple A records (round-robin) at the same name — a
        # different IP at an existing name is a new value, not a duplicate.
        from shared.dns_provider.base import RecordDTO
        from shared.executor.engine import _execute_create

        zone = MagicMock(micetro_ref="dnsZones/1", zone_name="example.com")
        provider = MagicMock()
        provider.find_records_by_name.return_value = [
            RecordDTO(ref="dnsRecords/2", zone_ref="dnsZones/1", name="server.example.com",
                      record_type="A", ttl="3600", data="10.0.0.1"),
        ]
        item = self._make_item("A", "server.example.com", None)
        item.new_value = {"ipv4": "10.0.0.2"}

        _execute_create(provider, zone, item)
        provider.create_record.assert_called_once()

    def test_a_record_exact_duplicate_value_is_a_conflict(self):
        from shared.dns_provider.base import RecordDTO
        from shared.executor.engine import _execute_create, DriftConflictError

        zone = MagicMock(micetro_ref="dnsZones/1", zone_name="example.com")
        provider = MagicMock()
        provider.find_records_by_name.return_value = [
            RecordDTO(ref="dnsRecords/2", zone_ref="dnsZones/1", name="server.example.com",
                      record_type="A", ttl="3600", data="10.0.0.1"),
        ]
        item = self._make_item("A", "server.example.com", None)
        item.new_value = {"ipv4": "10.0.0.1"}

        with self.assertRaises(DriftConflictError):
            _execute_create(provider, zone, item)
        provider.create_record.assert_not_called()


if __name__ == "__main__":
    unittest.main()
