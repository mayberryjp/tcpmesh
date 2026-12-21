"""Tests for TCP_INFO decoding and exposure."""

import json
import logging
import socket
import struct
import sys
import threading
import time
from unittest.mock import MagicMock

import pytest

from tcpmesh.api import build_json, build_text
from tcpmesh.config import settings
from tcpmesh.mesh import MQTTClient, TCPMeshDaemon, TCPMeshSensor
from tcpmesh.status import StatusRegistry
from tcpmesh.tcp_info import empty_metrics, parse_tcp_info, read_tcp_info


def test_linux_tcp_info_fields_and_partial_kernel_response() -> None:
    data = bytearray(192)
    for offset, value in {
        8: 200000, 16: 1448, 20: 1400, 24: 3, 32: 4, 36: 5, 60: 1500,
        68: 45200, 72: 3100, 80: 10, 100: 6,
    }.items():
        struct.pack_into("=I", data, offset, value)
    for offset, value in {
        120: 4980123, 128: 4550001, 160: 1200000, 176: 1000, 184: 12500,
    }.items():
        struct.pack_into("=Q", data, offset, value)

    assert parse_tcp_info(bytes(data)) == {
        "rtt_ms": 45.2,
        "rtt_variation_ms": 3.1,
        "retransmission_timeout_ms": 200.0,
        "unacknowledged_segments": 3,
        "lost_segments": 4,
        "retransmitted_segments": 5,
        "total_retransmissions": 6,
        "congestion_window_segments": 10,
        "delivery_rate_bytes_per_second": 1200000,
        "bytes_acknowledged": 4980123,
        "bytes_received": 4550001,
        "receiver_window_limited_ms": 1.0,
        "send_buffer_limited_ms": 12.5,
        "path_mtu_bytes": 1500,
        "send_mss_bytes": 1448,
        "receive_mss_bytes": 1400,
    }
    partial = parse_tcp_info(bytes(data[:104]))
    assert partial["total_retransmissions"] == 6
    assert partial["bytes_acknowledged"] is None
    assert partial["send_buffer_limited_ms"] is None
    assert parse_tcp_info(b"") == empty_metrics()


def test_reads_tcp_info_option_and_reports_unsupported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = MagicMock(spec=socket.socket)
    data = bytearray(104)
    struct.pack_into("=I", data, 100, 17)
    conn.getsockopt.return_value = bytes(data)
    monkeypatch.setattr("tcpmesh.tcp_info.supported", lambda: True)
    monkeypatch.setattr(socket, "TCP_INFO", 11, raising=False)
    assert read_tcp_info(conn)["total_retransmissions"] == 17
    conn.getsockopt.assert_called_once_with(socket.IPPROTO_TCP, 11, 192)
    monkeypatch.setattr("tcpmesh.tcp_info.supported", lambda: False)
    with pytest.raises(OSError, match="unavailable"):
        read_tcp_info(conn)


@pytest.mark.skipif(
    not hasattr(socket, "TCP_INFO") or sys.platform != "linux",
    reason="requires Linux TCP_INFO",
)
def test_live_linux_tcp_socket() -> None:
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    client = socket.create_connection(listener.getsockname(), timeout=2)
    server, _ = listener.accept()
    try:
        client.sendall(b"hello")
        assert server.recv(5) == b"hello"
        values = read_tcp_info(client)
        assert values["send_mss_bytes"] is not None
        assert values["send_mss_bytes"] > 0
        assert values["total_retransmissions"] == 0
        assert values["bytes_acknowledged"] is not None
    finally:
        client.close()
        server.close()
        listener.close()


def test_api_and_mqtt_expose_and_clear_per_peer_metrics() -> None:
    address = ("127.0.0.1", 55555)
    mqtt = MQTTClient.__new__(MQTTClient)
    mqtt.status_registry = StatusRegistry()
    mqtt.status_registry.register(address, "Office")
    mqtt.peer_names = {address: "Office"}
    mqtt.publish = MagicMock(return_value=True)
    values = empty_metrics()
    values["total_retransmissions"] = 7
    values["rtt_ms"] = 12.5

    mqtt.send_tcp_info(address, values)
    topic, payload = mqtt.publish.call_args.args
    assert topic.endswith("_Office_tcp_info/state")
    assert json.loads(payload) == values
    assert mqtt.publish.call_args.kwargs == {"retain": True}
    peer = json.loads(build_json(mqtt.status_registry, "Farm"))["peers"][0]
    assert peer["tcp_info"] == values
    text = build_text(mqtt.status_registry, "Farm").decode()
    assert "Office_tcp_info_total_retransmissions: 7\n" in text
    assert "Office_tcp_info_bytes_received: -\n" in text

    mqtt.send_tcp_info(address, empty_metrics())
    peer = json.loads(build_json(mqtt.status_registry, "Farm"))["peers"][0]
    assert all(value is None for value in peer["tcp_info"].values())
    assert all(value is None for value in json.loads(mqtt.publish.call_args.args[1]).values())


def test_tcp_metrics_share_state_topic_and_discovery_device() -> None:
    retransmissions = TCPMeshSensor("Farm", "Office", "total_retransmissions")
    rtt = TCPMeshSensor("Farm", "Office", "rtt_ms")
    assert retransmissions.state_topic == rtt.state_topic
    assert retransmissions.device == rtt.device
    assert retransmissions.to_json()["value_template"] == "{{ value_json.total_retransmissions }}"
    assert rtt.to_json()["unit_of_measurement"] == "ms"


def test_discard_sample_if_connection_was_replaced(monkeypatch: pytest.MonkeyPatch) -> None:
    address = ("127.0.0.1", 55555)
    mqtt = MagicMock(spec=MQTTClient)
    daemon = TCPMeshDaemon("127.0.0.1", 0, [address], mqtt)
    original, old_peer = socket.socketpair()
    replacement, new_peer = socket.socketpair()
    daemon.connections[address] = original

    def replace_before_return(_conn: socket.socket) -> dict[str, int | float | None]:
        daemon.connections[address] = replacement
        return empty_metrics()

    monkeypatch.setattr("tcpmesh.mesh.read_tcp_info", replace_before_return)
    try:
        daemon.sample_tcp_info(address, original)
        mqtt.record_tcp_info.assert_not_called()
        mqtt.publish_tcp_info.assert_not_called()
        daemon.sample_tcp_info(address, replacement)
        mqtt.record_tcp_info.assert_called_once_with(address, empty_metrics())
        mqtt.publish_tcp_info.assert_called_once_with(address, empty_metrics())
    finally:
        original.close()
        old_peer.close()
        replacement.close()
        new_peer.close()


def test_disconnect_clears_api_and_mqtt_socket_metrics() -> None:
    address = ("127.0.0.1", 55555)
    mqtt = MQTTClient.__new__(MQTTClient)
    mqtt.logger = logging.getLogger(__name__)
    mqtt.status_registry = StatusRegistry()
    mqtt.status_registry.register(address, "Office")
    mqtt.peer_names = {address: "Office"}
    mqtt.publish = MagicMock(return_value=True)
    values = empty_metrics()
    values["total_retransmissions"] = 7
    mqtt.send_tcp_info(address, values)
    daemon = TCPMeshDaemon("127.0.0.1", 0, [address], mqtt)
    conn, peer = socket.socketpair()
    daemon.connections[address] = conn
    try:
        daemon.disconnect_peer(address, conn)
        snapshot = json.loads(build_json(mqtt.status_registry, "Farm"))["peers"][0]
        assert all(value is None for value in snapshot["tcp_info"].values())
        publications = [
            call.args[1] for call in mqtt.publish.call_args_list
            if call.args[0].endswith("_tcp_info/state")
        ]
        assert len(publications) == 2
        assert all(value is None for value in json.loads(publications[-1]).values())
        assert daemon.reconnect_events[address].is_set()
    finally:
        conn.close()
        peer.close()


def test_sampling_wakes_immediately_on_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "tcp_info_interval", 300)
    monkeypatch.setattr("tcpmesh.mesh.read_tcp_info", lambda _conn: empty_metrics())
    address = ("127.0.0.1", 55555)
    mqtt = MagicMock(spec=MQTTClient)
    daemon = TCPMeshDaemon("127.0.0.1", 0, [address], mqtt)
    conn, peer = socket.socketpair()
    daemon.connections[address] = conn
    worker = threading.Thread(target=daemon.tcp_info_loop, daemon=True)
    worker.start()
    daemon.tcp_info_event.set()
    try:
        deadline = time.monotonic() + 2
        while not mqtt.publish_tcp_info.called and time.monotonic() < deadline:
            time.sleep(0.01)
        mqtt.publish_tcp_info.assert_called_once_with(address, empty_metrics())
    finally:
        daemon.running = False
        daemon.tcp_info_event.set()
        worker.join(timeout=2)
        conn.close()
        peer.close()
        assert not worker.is_alive()


def test_slow_metric_publish_does_not_delay_disconnect(monkeypatch: pytest.MonkeyPatch) -> None:
    address = ("127.0.0.1", 55555)
    mqtt = MagicMock(spec=MQTTClient)
    daemon = TCPMeshDaemon("127.0.0.1", 0, [address], mqtt)
    conn, peer = socket.socketpair()
    daemon.connections[address] = conn
    publishing = threading.Event()
    release = threading.Event()
    values = empty_metrics()
    values["total_retransmissions"] = 1
    monkeypatch.setattr("tcpmesh.mesh.read_tcp_info", lambda _conn: values)

    def publish(_address: tuple[str, int], sample: dict[str, int | float | None]) -> None:
        if sample["total_retransmissions"] == 1:
            publishing.set()
            assert release.wait(3)

    mqtt.publish_tcp_info.side_effect = publish
    sampler = threading.Thread(target=daemon.sample_tcp_info, args=(address, conn), daemon=True)
    closer = threading.Thread(target=daemon.disconnect_peer, args=(address, conn), daemon=True)
    sampler.start()
    try:
        assert publishing.wait(2)
        closer.start()
        assert daemon.reconnect_events[address].wait(2)
        deadline = time.monotonic() + 2
        while not mqtt.send_connection_status.called and time.monotonic() < deadline:
            time.sleep(0.01)
        mqtt.send_connection_status.assert_called_once_with(address, False)
    finally:
        release.set()
        sampler.join(timeout=3)
        if closer.ident is not None:
            closer.join(timeout=3)
        conn.close()
        peer.close()
        assert not sampler.is_alive()
        assert not closer.is_alive()
