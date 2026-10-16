from shared.workflows.keys import dns_conflict_key, dns_name_conflict_key


def test_conflict_key_normalizes_fqdn_case_and_trailing_dot():
    first = dns_conflict_key("Micetro", "zones/1", "Api.Example.com", "a")
    second = dns_conflict_key("micetro", "zones/1", "api.example.com.", "A")

    assert first == second


def test_conflict_key_distinguishes_zone_and_record_set():
    base = dns_conflict_key("micetro", "zones/1", "api.example.com", "A")

    assert base != dns_conflict_key("micetro", "zones/2", "api.example.com", "A")
    assert base != dns_conflict_key("micetro", "zones/1", "api.example.com", "AAAA")


def test_name_conflict_key_serializes_different_types_at_same_owner():
    first = dns_name_conflict_key("Micetro", "zones/1", "Api.Example.com")
    second = dns_name_conflict_key("micetro", "zones/1", "api.example.com.")

    assert first == second