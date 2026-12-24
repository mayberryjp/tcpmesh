"""Tests for echo probes and peer reconnection."""

import json
import socket
import threading
import time
from unittest.mock import MagicMock, call

import pytest
from pydantic import ValidationError

from tcpmesh.config import Settings, settings
from tcpmesh.history import HistoryStore
from tcpmesh.mesh import (
    MQTTClient,
    MessageHandler,
    TCPMeshDaemon,
)


def test_payload_exponent_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MAX_PAYLOAD_EXPONENT", raising=False)
    assert Settings().max_payload_exponent == 12
    for value in ("6", "16"):
        monkeypatch.setenv("MAX_PAYLOAD_EXPONENT", value)
        assert Settings().max_payload_exponent == int(value)
    for value in ("5", "17", "invalid"):
        monkeypatch.setenv("MAX_PAYLOAD_EXPONENT", value)
        with pytest.raises(ValidationError):
            Settings()


def test_tcp_keepalive_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TCP_KEEPALIVE_IDLE", raising=False)
    monkeypatch.delenv("TCP_KEEPALIVE_INTERVAL", raising=False)
    monkeypatch.delenv("TCP_KEEPALIVE_COUNT", raising=False)
    defaults = Settings()
    assert (
        defaults.tcp_keepalive_idle,
        defaults.tcp_keepalive_interval,
        defaults.tcp_keepalive_count,
    ) == (30, 3, 3)

    monkeypatch.setenv("HELLO_INTERVAL", "600")
    derived = Settings()
    assert (
        derived.tcp_keepalive_idle,
        derived.tcp_keepalive_interval,
        derived.tcp_keepalive_count,
    ) == (60, 6, 3)

    monkeypatch.setenv("TCP_KEEPALIVE_IDLE", "300")
    monkeypatch.setenv("TCP_KEEPALIVE_INTERVAL", "30")
    monkeypatch.setenv("TCP_KEEPALIVE_COUNT", "5")
    configured = Settings()
    assert (configured.tcp_keepalive_idle, configured.tcp_keepalive_interval, configured.tcp_keepalive_count) == (
        300,
        30,
        5,
    )


@pytest.mark.parametrize("maximum", [6, 12, 16])
def test_each_probe_selects_an_exponent_within_configured_range(
    monkeypatch: pytest.MonkeyPatch, maximum: int
) -> None:
    monkeypatch.setattr(settings, "max_payload_exponent", maximum)
    choose_exponent = MagicMock(side_effect=[6, maximum, 6])
    monkeypatch.setattr("tcpmesh.mesh.random.randint", choose_exponent)
    handler = MessageHandler()

    prompts = [handler.create_prompt_message() for _ in range(3)]

    assert [len(prompt["content"].encode("utf-8")) for prompt in prompts] == [
        64, 2 ** maximum, 64
    ]
    assert choose_exponent.call_args_list == [call(6, maximum)] * 3


@pytest.mark.parametrize("exponent", [6, 10, 16])
def test_generated_probe_is_echoed_with_hash(
    monkeypatch: pytest.MonkeyPatch, exponent: int
) -> None:
    monkeypatch.setattr(settings, "max_payload_exponent", 12)
    monkeypatch.setattr("tcpmesh.mesh.random.randint", lambda _minimum, _maximum: exponent)
    handler = MessageHandler()
    prompt = handler.create_prompt_message()

    assert len(prompt["content"].encode("utf-8")) == 2 ** exponent
    response = handler.handle_prompt(prompt)
    assert response == {**prompt, "type": "response"}
    handler.validate_message(response)
    altered = ("A" if prompt["content"][0] != "A" else "B") + prompt["content"][1:]
    with pytest.raises(ValueError, match="hash"):
        handler.handle_prompt({**prompt, "content": altered})
    with pytest.raises(ValueError, match="power of two"):
        handler.handle_prompt({**prompt, "content": prompt["content"] + "x"})


def test_only_matching_valid_response_marks_peer_connected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("tcpmesh.mesh.random.randint", lambda _minimum, _maximum: 6)
    mqtt = MagicMock(spec=MQTTClient)
    address = ("127.0.0.1", 12345)
    history = HistoryStore()
    daemon = TCPMeshDaemon(
        "127.0.0.1", 0, [address], mqtt, history=history, peer_names={address: "Office"}
    )
    sender, receiver = socket.socketpair()
    try:
        daemon.connections[address] = sender
        daemon.send_probe(address, sender)
        prompt = json.loads(receiver.recv(16384))
        response = {**prompt, "type": "response"}

        with pytest.raises(ValueError, match="hash"):
            daemon.process_message(
                json.dumps({**response, "hash": "invalid"}), sender, address
            )
        with pytest.raises(ValueError, match="outstanding"):
            daemon.process_message(json.dumps({**response, "id": "wrong"}), sender, address)
        mqtt.send_connection_status.assert_not_called()

        daemon.process_message(json.dumps(response), sender, address)
        mqtt.send_connection_status.assert_called_once_with(address, True)
        mqtt.send_latency_measurement.assert_called_once()
        assert address not in daemon.sent_prompts
        stats = history.stats(["Office"], 86400)[0]
        assert (stats["successes"], stats["failures"]) == (1, 0)

        with pytest.raises(ValueError, match="outstanding"):
            daemon.process_message(json.dumps(response), sender, address)
    finally:
        sender.close()
        receiver.close()


def test_immediate_probe_and_reconnect_with_long_hello_interval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "hello_interval", 300)
    monkeypatch.setattr("tcpmesh.mesh.random.randint", lambda _minimum, _maximum: 16)
    mqtt = MagicMock(spec=MQTTClient)
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    listener.settimeout(4)
    address = listener.getsockname()
    daemon = TCPMeshDaemon("127.0.0.1", 0, [address], mqtt)
    worker = threading.Thread(target=daemon.reconnection_loop, args=(address,), daemon=True)
    worker.start()
    accepted = []
    try:
        for _ in range(2):
            conn, _ = listener.accept()
            accepted.append(conn)
            conn.settimeout(2)
            with conn.makefile("rb") as stream:
                prompt = json.loads(stream.readline())
            response = daemon.message_handler.handle_prompt(prompt)
            conn.sendall((json.dumps(response) + "\n").encode())
            deadline = time.monotonic() + 2
            while mqtt.send_connection_status.call_args_list.count(
                call(address, True)
            ) < len(accepted) and time.monotonic() < deadline:
                time.sleep(0.01)
            assert mqtt.send_connection_status.call_args_list.count(
                call(address, True)
            ) == len(accepted)
            conn.shutdown(socket.SHUT_RDWR)
            conn.close()
    finally:
        daemon.running = False
        daemon.reconnect_events[address].set()
        for conn in accepted:
            conn.close()
        listener.close()
        worker.join(timeout=4)
        assert not worker.is_alive()


def test_receiver_handles_fragmented_maximum_size_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("tcpmesh.mesh.random.randint", lambda _minimum, _maximum: 16)
    daemon = TCPMeshDaemon("127.0.0.1", 0, [], MagicMock(spec=MQTTClient))
    server, client = socket.socketpair()
    client.settimeout(4)
    handler = threading.Thread(
        target=daemon.handle_connection, args=(server, ("127.0.0.1", 12345)), daemon=True
    )
    handler.start()
    try:
        prompt = daemon.message_handler.create_prompt_message()
        frame = (json.dumps(prompt) + "\n").encode()
        for offset in range(0, len(frame), 1024):
            client.sendall(frame[offset:offset + 1024])
        with client.makefile("rb") as stream:
            response = json.loads(stream.readline())
        assert response == {**prompt, "type": "response"}
    finally:
        daemon.running = False
        client.close()
        handler.join(timeout=4)
        assert not handler.is_alive()


def test_unanswered_probe_disconnects_without_waiting_for_hello_interval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "hello_interval", 300)
    mqtt = MagicMock(spec=MQTTClient)
    address = ("127.0.0.1", 12345)
    daemon = TCPMeshDaemon("127.0.0.1", 0, [address], mqtt)
    sender, receiver = socket.socketpair()
    daemon.connections[address] = sender
    daemon.sent_prompts[address] = ("probe", "hash", time.monotonic() - 11)
    daemon.last_probes[address] = time.monotonic()
    worker = threading.Thread(target=daemon.hello_message_loop, daemon=True)
    worker.start()
    try:
        deadline = time.monotonic() + 2
        while not mqtt.send_connection_status.called and time.monotonic() < deadline:
            time.sleep(0.01)
        mqtt.send_connection_status.assert_called_once_with(address, False)
        assert address not in daemon.connections
        assert daemon.reconnect_events[address].is_set()
    finally:
        daemon.running = False
        receiver.close()
        sender.close()
        worker.join(timeout=2)
        assert not worker.is_alive()


def test_blocked_large_send_does_not_prevent_probe_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("tcpmesh.mesh.random.randint", lambda _minimum, _maximum: 16)
    monkeypatch.setattr("tcpmesh.mesh.PROBE_TIMEOUT", 0.1)
    mqtt = MagicMock(spec=MQTTClient)
    address = ("127.0.0.1", 12345)
    history = HistoryStore()
    daemon = TCPMeshDaemon(
        "127.0.0.1", 0, [address], mqtt, history=history, peer_names={address: "Office"}
    )
    sender, receiver = socket.socketpair()
    sender.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1024)
    daemon.connections[address] = sender
    sending = threading.Thread(target=daemon.send_scheduled_probe, args=(address, sender))
    monitor = threading.Thread(target=daemon.hello_message_loop)
    sending.start()
    monitor.start()
    try:
        deadline = time.monotonic() + 3
        while not mqtt.send_connection_status.called and time.monotonic() < deadline:
            time.sleep(0.01)
        mqtt.send_connection_status.assert_called_once_with(address, False)
        [outage] = history.outages(86400)
        assert (outage["peer"], outage["reason"]) == ("Office", "probe_timeout")
        assert history.stats(["Office"], 86400)[0]["failures"] == 1
    finally:
        daemon.running = False
        receiver.close()
        sender.close()
        sending.join(timeout=2)
        monitor.join(timeout=2)
        assert not sending.is_alive()
        assert not monitor.is_alive()


def test_corrupted_echo_is_classified_and_recorded_as_failed_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("tcpmesh.mesh.random.randint", lambda _minimum, _maximum: 6)
    address = ("127.0.0.1", 12345)
    history = HistoryStore()
    daemon = TCPMeshDaemon(
        "127.0.0.1", 0, [address], MagicMock(spec=MQTTClient),
        history=history, peer_names={address: "Office"},
    )
    sender, receiver = socket.socketpair()
    receiver.settimeout(2)
    daemon.connections[address] = sender
    handler = threading.Thread(
        target=daemon.handle_connection, args=(sender, address), daemon=True
    )
    handler.start()
    try:
        daemon.send_probe(address, sender)
        prompt = json.loads(receiver.recv(16384))
        receiver.sendall((json.dumps({**prompt, "type": "response", "hash": "bad"}) + "\n").encode())
        handler.join(timeout=2)

        [outage] = history.outages(86400)
        assert (outage["peer"], outage["reason"], outage["ongoing"]) == ("Office", "corrupt", True)
        stats = history.stats(["Office"], 86400)[0]
        assert (stats["successes"], stats["failures"]) == (0, 1)
    finally:
        daemon.running = False
        receiver.close()
        sender.close()
        handler.join(timeout=2)


def test_refused_connection_opens_a_classified_outage() -> None:
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.bind(("127.0.0.1", 0))
    address = probe.getsockname()
    probe.close()
    history = HistoryStore()
    daemon = TCPMeshDaemon(
        "127.0.0.1", 0, [address], MagicMock(spec=MQTTClient),
        history=history, peer_names={address: "Office"},
    )

    daemon.connect_to_peer(*address)

    [outage] = history.outages(86400)
    assert (outage["peer"], outage["reason"], outage["ongoing"]) == ("Office", "refused", True)
    assert history.current_outage("Office") is not None
