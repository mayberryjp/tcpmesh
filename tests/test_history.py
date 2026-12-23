"""Tests for the rolling probe history and outage recording."""

from pathlib import Path

import pytest

from tcpmesh.failures import FailureKind
from tcpmesh.history import HistoryStore, parse_window, window_label

NOW = 1_800_000_000.0
DAY = 86400


def test_percentiles_are_computed_over_successful_probes_in_the_window() -> None:
    store = HistoryStore(clock=lambda: NOW)
    for index, latency in enumerate(range(10, 110, 10)):
        store.record_success("Office", latency, 64, ts=NOW - 100 + index)
    store.record_success("Office", 5000, 64, ts=NOW - 3 * DAY)
    store.record_failure("Office", FailureKind.PROBE_TIMEOUT, probe_failed=True, ts=NOW - 50)

    stats = store.stats(["Office", "Idle"], DAY)
    office = stats[0]

    assert office["probes"] == 11
    assert office["successes"] == 10
    assert office["failures"] == 1
    assert office["success_rate"] == pytest.approx(90.909, abs=0.001)
    assert office["latency_ms"] == {
        "min": 10.0, "avg": 55.0, "max": 100.0, "p50": 55.0, "p90": 91.0, "p95": 95.5, "p99": 99.1,
    }
    wide = store.stats(["Office"], 7 * DAY)[0]
    assert wide["latency_ms"]["max"] == 5000.0
    assert stats[1]["probes"] == 0
    assert stats[1]["latency_ms"]["p50"] is None
    assert stats[1]["uptime_percent"] is None


def test_outage_records_first_and_last_cause_and_ends_on_next_success() -> None:
    store = HistoryStore(clock=lambda: NOW)
    store.record_success("Office", 12, ts=NOW - 1000)
    store.record_failure("Office", FailureKind.RESET, probe_failed=False, ts=NOW - 400)
    store.record_failure("Office", FailureKind.REFUSED, ts=NOW - 300)
    store.record_failure("Office", FailureKind.REFUSED, ts=NOW - 200)

    assert store.current_outage("Office") == {
        "started": NOW - 400, "reason": "reset", "last_reason": "refused", "failures": 3,
    }
    assert store.last_failure("Office") == {"reason": "refused", "time": NOW - 200}

    store.record_success("Office", 14, ts=NOW - 100)
    [outage] = store.outages(DAY)

    assert store.current_outage("Office") is None
    assert (outage["reason"], outage["last_reason"], outage["failures"]) == ("reset", "refused", 3)
    assert outage["ongoing"] is False
    assert outage["duration_seconds"] == 300
    assert store.stats(["Office"], DAY)[0]["uptime_percent"] == 70.0
    assert store.stats(["Office"], DAY)[0]["outages_by_reason"] == {"reset": 1}


def test_failed_probe_is_counted_but_failed_connection_attempt_is_not() -> None:
    store = HistoryStore(clock=lambda: NOW)
    store.record_failure("Office", FailureKind.CORRUPT, probe_failed=True, size_bytes=512, ts=NOW)
    store.record_failure("Office", FailureKind.REFUSED, ts=NOW)

    assert store.stats(["Office"], DAY)[0]["failures"] == 1


def test_outage_open_at_shutdown_is_closed_as_interrupted_on_restart(tmp_path: Path) -> None:
    path = str(tmp_path / "history.db")
    first = HistoryStore(path, clock=lambda: NOW)
    first.record_failure("Office", FailureKind.CONNECT_TIMEOUT, ts=NOW - 500)
    first.record_failure("Office", FailureKind.CONNECT_TIMEOUT, ts=NOW - 450)
    first.close()

    second = HistoryStore(path, clock=lambda: NOW)
    [outage] = second.outages(DAY)

    assert second.persistent
    assert second.current_outage("Office") is None
    assert outage["ongoing"] is False
    assert outage["interrupted"] is True
    assert outage["ended"] == NOW - 450


def test_records_older_than_the_retention_period_are_pruned() -> None:
    clock = [NOW]
    store = HistoryStore(retention_days=1, clock=lambda: clock[0])
    store.record_success("Office", 10, ts=NOW - 2 * DAY)
    store.record_failure("Office", FailureKind.RESET, ts=NOW - 2 * DAY)
    store.record_success("Office", 11, ts=NOW - 2 * DAY + 1)
    clock[0] = NOW + 7200
    store.record_success("Office", 12)

    assert store.stats(["Office"], DAY)[0]["probes"] == 1
    assert store.outages(10 * DAY) == []


def test_series_buckets_latency_and_failures() -> None:
    store = HistoryStore(clock=lambda: NOW)
    store.record_success("Office", 10, ts=NOW - 100)
    store.record_success("Office", 30, ts=NOW - 90)
    store.record_failure("Office", FailureKind.PROBE_TIMEOUT, probe_failed=True, ts=NOW - 80)

    series = store.series(["Office"], DAY)
    points = series["peers"]["Office"]

    assert series["bucket_seconds"] == 720
    assert len(points) == 120
    assert points[-1]["n"] == 2
    assert points[-1]["p50"] == 20.0
    assert points[-1]["failures"] == 1
    assert points[0]["p50"] is None


def test_hourly_series_buckets_are_aligned_to_the_hour() -> None:
    now = NOW + 1234
    store = HistoryStore(clock=lambda: now)
    store.record_success("Office", 10, ts=now - 5)

    series = store.series(["Office"], DAY, bucket_seconds=3600)
    points = series["peers"]["Office"]

    assert all(point["t"] % 3600 == 0 for point in points)
    assert series["start"] <= now - DAY
    assert points[-1]["t"] <= now < points[-1]["t"] + 3600
    assert points[-1]["n"] == 1
    for window, bucket in ((DAY, 30), (30 * DAY, 60)):
        with pytest.raises(ValueError, match="bucket must be"):
            store.series(["Office"], window, bucket_seconds=bucket)


def test_window_parsing_is_capped_at_retention() -> None:
    assert parse_window("30m", 30 * DAY) == 1800
    assert parse_window("24h", 30 * DAY) == DAY
    assert parse_window("90d", 30 * DAY) == 30 * DAY
    assert window_label(30 * DAY) == "30d"
    for invalid in ("", "0h", "-1h", "1w", "day", "1.5h"):
        with pytest.raises(ValueError, match="invalid window"):
            parse_window(invalid, 30 * DAY)
