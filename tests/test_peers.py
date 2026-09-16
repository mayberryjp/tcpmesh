"""Tests for PEERS parsing."""

from tcpmesh.mesh import parse_peers


def test_parse_single_peer() -> None:
    assert parse_peers("Office=10.0.0.5:55554") == [("Office", "10.0.0.5", 55554)]


def test_parse_multiple_peers() -> None:
    result = parse_peers("Office=10.0.0.5:55554, Shop=10.0.0.9:55555")
    assert result == [("Office", "10.0.0.5", 55554), ("Shop", "10.0.0.9", 55555)]


def test_parse_skips_blank_entries() -> None:
    assert parse_peers("Office=10.0.0.5:55554,,") == [("Office", "10.0.0.5", 55554)]


def test_parse_ignores_malformed_entry() -> None:
    assert parse_peers("bad-entry,Office=10.0.0.5:55554") == [("Office", "10.0.0.5", 55554)]
