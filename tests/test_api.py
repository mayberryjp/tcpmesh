"""Tests for the dashboard and history endpoints of the status API."""

import json
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Iterator

import pytest

from tcpmesh.api import StatusHTTPServer
from tcpmesh.failures import FailureKind
from tcpmesh.history import HistoryStore
from tcpmesh.status import StatusRegistry

ADDRESS = ("127.0.0.1", 55555)


@pytest.fixture
def base_url() -> Iterator[str]:
    registry = StatusRegistry()
    registry.register(ADDRESS, "Office")
    registry.set_connected(ADDRESS, True)
    history = HistoryStore(retention_days=30)
    now = time.time()
    history.record_success("Office", 20.0, 64, ts=now - 600)
    history.record_failure("Office", FailureKind.REFUSED, ts=now - 400)
    history.record_success("Office", 40.0, 64, ts=now - 300)
    server = StatusHTTPServer(("127.0.0.1", 0), registry, "Farm", history)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()
    thread.join(timeout=2)


def get(url: str, accept: str = "*/*") -> tuple[int, str, str]:
    request = urllib.request.Request(url, headers={"Accept": accept})
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, response.headers["Content-Type"], response.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers["Content-Type"], exc.read().decode()


def test_root_serves_dashboard_to_browsers_and_json_to_other_clients(base_url: str) -> None:
    code, content_type, body = get(base_url + "/", "text/html,application/xhtml+xml,*/*;q=0.8")
    assert code == 200
    assert content_type.startswith("text/html")
    assert "<title>tcpmesh</title>" in body

    for accept in ("*/*", "application/json"):
        code, content_type, body = get(base_url + "/", accept)
        assert code == 200
        assert content_type.startswith("application/json")
        assert json.loads(body)["site"] == "Farm"


def test_status_includes_outage_and_last_failure(base_url: str) -> None:
    peer = json.loads(get(base_url + "/status")[2])["peers"][0]
    assert peer["outage"] is None
    assert peer["last_failure"]["reason"] == "refused"
    assert "Office_last_failure: refused\n" in get(base_url + "/status.txt")[2]


def test_stats_outages_and_history_endpoints(base_url: str) -> None:
    stats = json.loads(get(base_url + "/stats?window=24h")[2])
    assert stats["window"] == "24h"
    assert stats["peers"][0]["latency_ms"]["p50"] == 30.0
    assert stats["peers"][0]["outages_by_reason"] == {"refused": 1}

    outages = json.loads(get(base_url + "/outages?window=30d&peer=Office")[2])["outages"]
    assert [(o["peer"], o["reason"], o["ongoing"]) for o in outages] == [("Office", "refused", False)]

    series = json.loads(get(base_url + "/history?window=1h")[2])
    assert series["bucket_seconds"] == 300
    assert sum(point["n"] for point in series["peers"]["Office"]) == 2
    hourly = json.loads(get(base_url + "/history?window=24h&bucket=1h")[2])
    assert hourly["bucket_seconds"] == 3600
    assert all(point["t"] % 3600 == 0 for point in hourly["peers"]["Office"])


def test_invalid_requests_are_rejected_with_json_errors(base_url: str) -> None:
    for query, expected in (("window=forever", 400), ("limit=many", 400), ("peer=Nobody", 404)):
        code, content_type, body = get(f"{base_url}/outages?{query}")
        assert code == expected
        assert content_type.startswith("application/json")
        assert "error" in json.loads(body)
    assert get(base_url + "/history?window=30d&bucket=1m")[0] == 400
    assert get(base_url + "/history?bucket=soon")[0] == 400
    assert get(base_url + "/missing")[0] == 404


def test_outages_report_when_the_limit_truncated_the_list(base_url: str) -> None:
    assert json.loads(get(base_url + "/outages?limit=1")[2])["truncated"] is True
    assert json.loads(get(base_url + "/outages?limit=5")[2])["truncated"] is False
