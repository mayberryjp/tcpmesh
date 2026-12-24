"""TCP mesh daemon: peer connectivity monitoring published to Home Assistant over MQTT."""

import hashlib
import json
import logging
import random
import re
import socket
import string
import threading
import time
import uuid
from typing import Any

import paho.mqtt.client as mqtt

from tcpmesh.config import MAX_SUPPORTED_PAYLOAD_EXPONENT, MIN_PAYLOAD_EXPONENT, settings
from tcpmesh.failures import FailureKind, ProbeIntegrityError, classify_failure
from tcpmesh.history import HistoryStore
from tcpmesh.logging import get_logger
from tcpmesh.status import StatusRegistry
from tcpmesh.tcp_info import METRICS, TCPMetrics, empty_metrics, read_tcp_info, supported

Address = tuple[str, int]

log = get_logger(__name__)

ENTITIES = {
    "measurement": {
        "device_class": None,
        "unit_of_measurement": "ms",
        "state_class": "measurement",
    },
    "connectivity": {
        "device_class": "connectivity",
        "unit_of_measurement": None,
        "state_class": None,
    },
    "counter": {
        "device_class": None,
        "unit_of_measurement": "count",
        "state_class": "total_increasing",
    },
}

MIN_PAYLOAD_BYTES = 2 ** MIN_PAYLOAD_EXPONENT
MAX_PAYLOAD_BYTES = 2 ** MAX_SUPPORTED_PAYLOAD_EXPONENT
CONNECT_TIMEOUT = 3
RECONNECT_INTERVAL = 1
PROBE_TIMEOUT = 10
MAX_FRAME_BYTES = 131072


def replace_periods(sensor_name: str) -> str:
    """Replace non-word characters with underscores for MQTT topic compatibility."""
    return re.sub(r"\W", "_", sensor_name)


def parse_peers(raw: str) -> list[tuple[str, str, int]]:
    """Parse a PEERS string of the form ``Name=IP:PORT,Name=IP:PORT`` into (name, host, port)."""
    parsed: list[tuple[str, str, int]] = []
    for raw_entry in raw.split(","):
        entry = raw_entry.strip()
        if not entry:
            continue
        try:
            name, address = entry.split("=", 1)
            host, port_text = address.rsplit(":", 1)
            parsed.append((name.strip(), host.strip(), int(port_text)))
        except ValueError as exc:
            log.error("Ignoring malformed peer '%s': %s", entry, exc)
    return parsed


class MQTTClient:
    """Handles all MQTT communications."""

    def __init__(self, logger: logging.Logger) -> None:
        self.logger = logger
        self.client: Any = None
        self.peer_names: dict[Address, str] = {}
        self.status_registry = StatusRegistry()
        self.connected: bool = self.connect_persistent()

    def connect_persistent(self) -> bool:
        """Create and connect a persistent MQTT client."""
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        self.client.username_pw_set(settings.mqtt_username, settings.mqtt_password)

        try:
            self.client.connect(settings.mqtt_host, 1883)
            self.client.loop_start()
            self.logger.info(f"Successfully connected to MQTT broker at {settings.mqtt_host}")
            return True
        except Exception as exc:
            self.logger.error(f"Error connecting to MQTT broker: {exc}")
            self.client = None
            return False

    def disconnect_persistent(self) -> None:
        """Safely disconnect the persistent MQTT client."""
        if not self.client:
            return

        try:
            self.client.loop_stop()
            self.client.disconnect()
            self.logger.info("Disconnected from MQTT broker")
        except Exception as exc:
            self.logger.error(f"Error disconnecting from MQTT broker: {exc}")

    def publish(self, topic: str, payload: str | int | float, retain: bool = False) -> bool:
        """Publish a message to the MQTT broker and handle errors."""
        if not self.client or not self.connected:
            self.logger.error("No active MQTT connection, attempting to reconnect")
            self.connected = self.connect_persistent()
            if not self.connected:
                return False

        success = False
        try:
            ret = self.client.publish(topic, payload=payload, qos=2, retain=retain)
            ret.wait_for_publish(timeout=5.0)

            if ret.rc == mqtt.MQTT_ERR_SUCCESS:
                success = True
                self.logger.info(f"Successfully published to {topic}: {payload}")
            else:
                self.logger.error(f"Failed to publish to {topic} with error code {ret.rc}")
        except Exception as exc:
            self.logger.error(f"Error publishing to {topic}: {exc}")

        return success

    def peer_entity(self, peer_address: Address) -> str:
        """Build the MQTT entity identifier for a peer, preferring its configured name."""
        name = self.peer_names.get(peer_address)
        if name is None:
            peer_ip, peer_port = peer_address
            name = f"{peer_ip}_{peer_port}"
        return f"{replace_periods(settings.local_site_name)}_{replace_periods(name)}"

    def send_connection_status(self, peer_address: Address, is_connected: bool) -> None:
        """Send connection status for a peer."""
        self.status_registry.set_connected(peer_address, is_connected)
        status = "on" if is_connected else "off"
        entity = self.peer_entity(peer_address)
        topic = f"homeassistant/binary_sensor/tcpmesh_{entity}_connected/state"
        if self.publish(topic, status):
            self.logger.info(f"Published connection status '{status}' for {peer_address}")

    def send_latency_measurement(self, peer_address: Address, latency_ms: float) -> None:
        """Send latency measurement for a peer."""
        self.status_registry.set_latency(peer_address, latency_ms)
        entity = self.peer_entity(peer_address)
        topic = f"homeassistant/sensor/tcpmesh_{entity}_latency/state"
        if self.publish(topic, round(latency_ms, 0)):
            self.logger.debug(f"Published latency {latency_ms:.0f}ms for {peer_address}")

    def send_disconnect_count(self, peer_address: Address, count: int) -> None:
        """Send disconnect count for a peer."""
        self.status_registry.set_disconnect_count(peer_address, count)
        entity = self.peer_entity(peer_address)
        topic = f"homeassistant/sensor/tcpmesh_{entity}_disconnects/state"
        if self.publish(topic, count):
            self.logger.info(f"Published disconnect count {count} for {peer_address}")

    def record_tcp_info(self, peer_address: Address, values: TCPMetrics) -> None:
        """Store a complete socket snapshot for the status API."""
        self.status_registry.set_tcp_info(peer_address, values)

    def publish_tcp_info(self, peer_address: Address, values: TCPMetrics) -> None:
        """Publish a complete socket snapshot, including unavailable fields."""
        entity = self.peer_entity(peer_address)
        topic = f"homeassistant/sensor/tcpmesh_{entity}_tcp_info/state"
        self.publish(topic, json.dumps(values), retain=True)

    def send_tcp_info(self, peer_address: Address, values: TCPMetrics) -> None:
        """Record and publish a complete socket snapshot."""
        self.record_tcp_info(peer_address, values)
        self.publish_tcp_info(peer_address, values)


class TCPMeshSensor:
    """Represents a Home Assistant MQTT discovery entity for TCP mesh monitoring."""

    # kind -> (component, ENTITIES key, entity name prefix, unique_id/topic suffix)
    KINDS: dict[str, tuple[str, str, str, str]] = {
        "connection": ("binary_sensor", "connectivity", "Connection", "connected"),
        "latency": ("sensor", "measurement", "Latency", "latency"),
        "disconnects": ("sensor", "counter", "Disconnects", "disconnects"),
    }

    def __init__(self, site_name: str, peer_name: str, kind: str) -> None:
        self.value_template: str | None = None
        metric = METRICS.get(kind)
        if metric is None:
            self.sensor_type, entities_key, name_prefix, id_suffix = self.KINDS[kind]
            entity = ENTITIES[entities_key]
            self.device_class = entity["device_class"]
            self.unit_of_measurement = entity["unit_of_measurement"]
            self.state_class = entity["state_class"]
        else:
            self.sensor_type = "sensor"
            name_prefix = "TCP " + kind.replace("_", " ").title()
            id_suffix = f"tcp_{kind}"
            self.device_class = None
            self.unit_of_measurement = metric.unit
            self.state_class = "measurement"
            self.value_template = f"{{{{ value_json.{kind} }}}}"

        slug = f"tcpmesh_{replace_periods(site_name)}_{replace_periods(peer_name)}"
        self.unique_id = f"{slug}_{id_suffix}"
        self.name = f"{name_prefix} From {site_name} to {peer_name}"
        self.state_topic = f"homeassistant/{self.sensor_type}/{self.unique_id}/state"
        self.config_topic = f"homeassistant/{self.sensor_type}/{self.unique_id}/config"
        if metric is not None:
            self.state_topic = f"homeassistant/sensor/{slug}_tcp_info/state"

        # All entities for a peer share one device so they group together in HA.
        self.device: dict[str, object] = {
            "identifiers": [slug],
            "name": f"Connection From {site_name} to {peer_name}",
        }

    def to_json(self) -> dict[str, object]:
        """Serialize this entity into a Home Assistant MQTT discovery payload."""
        payload: dict[str, object] = {
            "name": self.name,
            "state_topic": self.state_topic,
            "unique_id": self.unique_id,
            "device": self.device,
        }

        if self.device_class:
            payload["device_class"] = self.device_class
        if self.value_template:
            payload["value_template"] = self.value_template

        if self.sensor_type != "binary_sensor":
            if self.unit_of_measurement:
                payload["unit_of_measurement"] = self.unit_of_measurement
            if self.state_class:
                payload["state_class"] = self.state_class
        else:
            payload["payload_on"] = "on"
            payload["payload_off"] = "off"

        return payload


class MessageHandler:
    """Create and verify echo probes."""

    @staticmethod
    def create_prompt_message() -> dict[str, str]:
        """Create a randomly sized ASCII probe and its SHA-256 digest."""
        exponent = random.randint(MIN_PAYLOAD_EXPONENT, settings.max_payload_exponent)  # nosec B311
        size = 2 ** exponent
        content = "".join(random.choices(string.ascii_letters + string.digits, k=size))  # nosec B311
        return {
            "type": "prompt",
            "id": uuid.uuid4().hex,
            "content": content,
            "hash": hashlib.sha256(content.encode("utf-8")).hexdigest(),
        }

    @staticmethod
    def validate_message(message: dict[str, Any]) -> None:
        """Reject malformed or corrupted probes and responses."""
        content = message.get("content")
        digest = message.get("hash")
        probe_id = message.get("id")
        if not isinstance(content, str) or not isinstance(digest, str) or not isinstance(
            probe_id, str
        ):
            raise ValueError("missing probe content, hash, or ID")
        payload = content.encode("utf-8")
        size = len(payload)
        if not MIN_PAYLOAD_BYTES <= size <= MAX_PAYLOAD_BYTES or size & (size - 1):
            raise ValueError("probe payload size must be a permitted power of two")
        if hashlib.sha256(payload).hexdigest() != digest:
            raise ProbeIntegrityError("probe hash does not match content")

    def handle_prompt(self, message: dict[str, Any]) -> dict[str, Any]:
        """Verify and echo the payload, ID, and original digest."""
        self.validate_message(message)
        return {**message, "type": "response"}


class TCPMeshDaemon:
    """Main TCP mesh daemon that manages connections and message exchange."""

    def __init__(
        self,
        host: str,
        port: int,
        peers: list[Address],
        mqtt_client: MQTTClient | None = None,
        history: HistoryStore | None = None,
        peer_names: dict[Address, str] | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self.peers = peers
        self.connections: dict[Address, socket.socket] = {}
        self.sent_prompts: dict[Address, tuple[str, str, float]] = {}
        self.probe_sizes: dict[Address, int] = {}
        self.last_probes: dict[Address, float] = {}
        self.running = True
        self.lock = threading.Lock()
        self.status_lock = threading.Lock()
        self.reconnect_events = {peer: threading.Event() for peer in peers}
        self.tcp_info_locks = {peer: threading.Lock() for peer in peers}
        self.tcp_info_event = threading.Event()
        self.disconnect_counts: dict[Address, int] = {}

        for peer_host, peer_port in peers:
            self.disconnect_counts[(peer_host, peer_port)] = 0

        self.logger = logging.getLogger(f"TCPMeshDaemon-{host}:{port}")

        self.mqtt_client = mqtt_client or MQTTClient(self.logger)
        self.message_handler = MessageHandler()
        self.history = history or HistoryStore()
        self.peer_names = peer_names or {}

    def peer_label(self, address: Address) -> str:
        """Return the configured peer name, falling back to ``host_port``."""
        return self.peer_names.get(address) or f"{address[0]}_{address[1]}"

    def start(self) -> None:
        """Start the TCP mesh daemon."""
        server_thread = threading.Thread(target=self.run_server)
        server_thread.daemon = True
        server_thread.start()

        for address in self.peers:
            reconnect_thread = threading.Thread(
                target=self.reconnection_loop, args=(address,), daemon=True
            )
            reconnect_thread.start()

        hello_thread = threading.Thread(target=self.hello_message_loop)
        hello_thread.daemon = True
        hello_thread.start()

        if supported():
            threading.Thread(target=self.tcp_info_loop, daemon=True).start()
        else:
            self.logger.warning("Linux TCP_INFO is unavailable; TCP socket metrics will be null")

        try:
            while self.running:
                time.sleep(1)
        except KeyboardInterrupt:
            self.running = False
            self.tcp_info_event.set()
            self.logger.info("Shutting down...")

    def run_server(self) -> None:
        """Run the server to accept incoming connections."""
        server_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)

        try:
            server_socket.bind((self.host, self.port))
            server_socket.listen(5)
            self.logger.info(f"Server listening on {self.host}:{self.port}")

            while self.running:
                try:
                    client_socket, address = server_socket.accept()
                    self.logger.info(f"Accepted connection from {address}")

                    handler_thread = threading.Thread(
                        target=self.handle_connection, args=(client_socket, address)
                    )
                    handler_thread.daemon = True
                    handler_thread.start()
                except Exception as exc:
                    self.logger.critical(f"FATAL ERROR accepting connection: {exc}")
        except Exception as exc:
            self.logger.critical(f"FATAL SERVER ERROR: {exc}")
        finally:
            server_socket.close()

    def connect_to_peer(self, peer_host: str, peer_port: int) -> None:
        """Connect to a peer server."""
        address = (peer_host, peer_port)
        client_socket: socket.socket | None = None
        registered = False
        try:
            self.logger.info(f"Connecting to peer {peer_host}:{peer_port}")
            client_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            client_socket.settimeout(CONNECT_TIMEOUT)
            client_socket.connect((peer_host, peer_port))
            client_socket.settimeout(None)
            self.configure_keepalive(client_socket)

            with self.lock:
                if address in self.connections:
                    client_socket.close()
                    return
                self.connections[address] = client_socket
                registered = True
                self.tcp_info_event.set()

            handler_thread = threading.Thread(
                target=self.handle_connection,
                args=(client_socket, address),
            )
            handler_thread.daemon = True
            handler_thread.start()
            self.send_probe(address, client_socket)
        except OSError as exc:
            reason = classify_failure(exc, connecting=not registered)
            self.logger.warning("Connection to peer %s failed (%s): %s", address, reason, exc)
            if client_socket is not None:
                self.disconnect_peer(address, client_socket, reason=reason)
                client_socket.close()
            if not registered:
                self.history.record_failure(self.peer_label(address), reason)

    def configure_keepalive(self, client_socket: socket.socket) -> None:
        """Enable TCP keepalive; use short detection intervals where supported."""
        try:
            client_socket.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            for name, value in (
                ("TCP_KEEPIDLE", settings.tcp_keepalive_idle or 1),
                ("TCP_KEEPINTVL", settings.tcp_keepalive_interval or 1),
                ("TCP_KEEPCNT", settings.tcp_keepalive_count),
            ):
                option = getattr(socket, name, None)
                if option is None:
                    self.logger.warning("TCP keepalive option %s is unavailable", name)
                    continue
                client_socket.setsockopt(socket.IPPROTO_TCP, option, value)
        except OSError as exc:
            self.logger.warning("Could not configure TCP keepalive: %s", exc)

    def disconnect_peer(
        self,
        address: Address,
        client_socket: socket.socket,
        expected_probe: tuple[str, str, float] | None = None,
        reason: FailureKind = FailureKind.OTHER,
    ) -> None:
        """Remove one outgoing connection, record why, and wake its reconnect worker."""
        with self.status_lock:
            with self.lock:
                if self.connections.get(address) is not client_socket:
                    return
                if expected_probe is not None and self.sent_prompts.get(address) != expected_probe:
                    return
                del self.connections[address]
                pending = self.sent_prompts.pop(address, None)
                probe_size = self.probe_sizes.pop(address, None)
                self.last_probes.pop(address, None)
                self.mqtt_client.record_tcp_info(address, empty_metrics())
            try:
                client_socket.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            client_socket.close()
            self.reconnect_events[address].set()
            self.mqtt_client.send_connection_status(address, False)
            self.increment_disconnect_count(address)
            self.history.record_failure(
                self.peer_label(address),
                reason,
                probe_failed=pending is not None,
                size_bytes=probe_size,
            )
        with self.tcp_info_locks[address]:
            with self.lock:
                if address in self.connections:
                    return
            self.mqtt_client.publish_tcp_info(address, empty_metrics())

    def handle_connection(self, client_socket: socket.socket, address: Address) -> None:
        """Handle an individual client connection."""
        reason = FailureKind.CLOSED
        try:
            buffer = ""
            while self.running:
                data = client_socket.recv(4096)

                if not data:
                    self.logger.info("Connection closed by %s", address)
                    break

                buffer += data.decode("utf-8")

                messages = buffer.split("\n")
                buffer = messages.pop()

                for msg in messages:
                    if msg.strip():
                        if len(msg.encode("utf-8")) > MAX_FRAME_BYTES:
                            raise ValueError("message frame is too large")
                        self.process_message(msg, client_socket, address)
                if len(buffer.encode("utf-8")) > MAX_FRAME_BYTES:
                    raise ValueError("message frame is too large")
        except (OSError, UnicodeError, ValueError) as exc:
            reason = classify_failure(exc)
            self.logger.warning("Connection from %s failed (%s): %s", address, reason, exc)
        finally:
            self.disconnect_peer(address, client_socket, reason=reason)
            client_socket.close()

    def send_probe(self, address: Address, conn: socket.socket) -> None:
        """Send one probe, retaining its ID, hash, and monotonic send time."""
        with self.lock:
            if self.connections.get(address) is not conn or address in self.sent_prompts:
                return
            message = self.message_handler.create_prompt_message()
            now = time.monotonic()
            self.sent_prompts[address] = (message["id"], message["hash"], now)
            self.probe_sizes[address] = len(message["content"])
            self.last_probes[address] = now
        conn.sendall((json.dumps(message) + "\n").encode("utf-8"))
        self.logger.info("Sent %d-byte probe to %s", len(message["content"]), address)

    def send_scheduled_probe(self, address: Address, conn: socket.socket) -> None:
        """Send a scheduled probe without blocking monitoring of other peers."""
        try:
            self.send_probe(address, conn)
        except OSError as exc:
            self.logger.warning("Failed to send probe to %s: %s", address, exc)
            self.disconnect_peer(address, conn, reason=classify_failure(exc))

    def hello_message_loop(self) -> None:
        """Send hello messages to all connected peers at regular intervals."""
        while self.running:
            time.sleep(0.5)

            with self.lock:
                current_connections = list(self.connections.items())

            for address, conn in current_connections:
                with self.lock:
                    pending = self.sent_prompts.get(address)
                    last_probe = self.last_probes.get(address)
                now = time.monotonic()
                if pending and now - pending[2] >= PROBE_TIMEOUT:
                    self.logger.warning("Probe to %s timed out", address)
                    self.disconnect_peer(
                        address, conn, expected_probe=pending, reason=FailureKind.PROBE_TIMEOUT
                    )
                elif (
                    pending is None
                    and last_probe is not None
                    and now - last_probe >= settings.hello_interval
                ):
                    threading.Thread(
                        target=self.send_scheduled_probe, args=(address, conn), daemon=True
                    ).start()

    def reconnection_loop(self, address: Address) -> None:
        """Retry each disconnected peer independently of the hello interval."""
        event = self.reconnect_events[address]
        while self.running:
            with self.lock:
                connected = address in self.connections
            if not connected:
                self.connect_to_peer(*address)
            event.wait(RECONNECT_INTERVAL)
            event.clear()

    def tcp_info_loop(self) -> None:
        """Sample outgoing sockets independently of application hello probes."""
        while self.running:
            self.tcp_info_event.wait(settings.tcp_info_interval)
            self.tcp_info_event.clear()
            if not self.running:
                break
            with self.lock:
                connections = list(self.connections.items())
            for address, conn in connections:
                self.sample_tcp_info(address, conn)

    def sample_tcp_info(self, address: Address, conn: socket.socket) -> None:
        """Publish a sample only if it still belongs to the current connection."""
        try:
            values = read_tcp_info(conn)
        except OSError as exc:
            self.logger.warning("Could not read TCP_INFO for %s: %s", address, exc)
            values = empty_metrics()
        with self.tcp_info_locks[address]:
            with self.lock:
                if self.connections.get(address) is not conn:
                    return
                self.mqtt_client.record_tcp_info(address, values)
            self.mqtt_client.publish_tcp_info(address, values)

    def process_message(self, data: str, client_socket: socket.socket, address: Address) -> None:
        """Process an incoming message."""
        message = json.loads(data)
        if not isinstance(message, dict):
            raise ValueError("message must be a JSON object")
        message_type = message.get("type")
        if message_type == "prompt":
            response = self.message_handler.handle_prompt(message)
            client_socket.sendall((json.dumps(response) + "\n").encode("utf-8"))
        elif message_type == "response":
            self.message_handler.validate_message(message)
            with self.status_lock:
                with self.lock:
                    pending = self.sent_prompts.get(address)
                    if (
                        self.connections.get(address) is not client_socket
                        or pending is None
                        or message["id"] != pending[0]
                        or message["hash"] != pending[1]
                    ):
                        raise ValueError("response does not match an outstanding probe")
                    del self.sent_prompts[address]
                    probe_size = self.probe_sizes.pop(address, None)
                latency_ms = (time.monotonic() - pending[2]) * 1000
                self.mqtt_client.send_connection_status(address, True)
                self.mqtt_client.send_latency_measurement(address, latency_ms)
                self.mqtt_client.send_disconnect_count(
                    address, self.disconnect_counts.get(address, 0)
                )
                self.history.record_success(self.peer_label(address), latency_ms, probe_size)
        else:
            raise ValueError(f"unknown message type: {message_type!r}")

    def increment_disconnect_count(self, address: Address) -> None:
        """Increment the disconnect count for a peer and publish it."""
        self.logger.info("increment disconnect count: " + str(address))
        if address in self.disconnect_counts:
            self.disconnect_counts[address] += 1
            count = self.disconnect_counts[address]
            self.logger.info(f"Disconnect count for {address} incremented to {count}")
            self.mqtt_client.send_disconnect_count(address, count)
        else:
            self.disconnect_counts[address] = 1
            self.logger.info(f"Disconnect count for {address} initialized to 1")
            self.mqtt_client.send_disconnect_count(address, 1)


def initialize_peer_sensor(
    name: str, host: str, port: int, mqtt_client: MQTTClient | None = None
) -> None:
    """Initialize Home Assistant sensors for a peer."""
    logger = get_logger(__name__)

    if mqtt_client is None:
        mqtt_client = MQTTClient(logger)

    logger.info(f"Publishing sensor configuration for {name}")
    for kind in (*TCPMeshSensor.KINDS, *METRICS):
        sensor = TCPMeshSensor(settings.local_site_name, name, kind)
        mqtt_client.publish(sensor.config_topic, json.dumps(sensor.to_json()), retain=True)

    logger.info(f"Sensor initialization complete for {name}")

    address = (host, port)
    mqtt_client.send_connection_status(address, False)
    mqtt_client.send_disconnect_count(address, 0)
    mqtt_client.send_tcp_info(address, empty_metrics())
