"""TCP mesh daemon: peer connectivity monitoring published to Home Assistant over MQTT."""

import json
import logging
import random
import re
import socket
import threading
import time
from typing import Any

import paho.mqtt.client as mqtt

from tcpmesh.config import settings
from tcpmesh.const import ENTITIES, prompt_response_dict
from tcpmesh.logging import get_logger
from tcpmesh.status import StatusRegistry

Address = tuple[str, int]

log = get_logger(__name__)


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


class TCPMeshSensor:
    """Represents a Home Assistant MQTT discovery entity for TCP mesh monitoring."""

    # kind -> (component, ENTITIES key, entity name prefix, unique_id/topic suffix)
    KINDS: dict[str, tuple[str, str, str, str]] = {
        "connection": ("binary_sensor", "connectivity", "Connection", "connected"),
        "latency": ("sensor", "measurement", "Latency", "latency"),
        "disconnects": ("sensor", "counter", "Disconnects", "disconnects"),
    }

    def __init__(self, site_name: str, peer_name: str, kind: str) -> None:
        self.sensor_type, entities_key, name_prefix, id_suffix = self.KINDS[kind]

        slug = f"tcpmesh_{replace_periods(site_name)}_{replace_periods(peer_name)}"
        self.unique_id = f"{slug}_{id_suffix}"
        self.name = f"{name_prefix} From {site_name} to {peer_name}"
        self.state_topic = f"homeassistant/{self.sensor_type}/{self.unique_id}/state"
        self.config_topic = f"homeassistant/{self.sensor_type}/{self.unique_id}/config"

        entity = ENTITIES[entities_key]
        self.device_class = entity["device_class"]
        self.unit_of_measurement = entity["unit_of_measurement"]
        self.state_class = entity["state_class"]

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
    """Handles TCP message parsing and response generation."""

    def __init__(
        self,
        logger: logging.Logger,
        mqtt_client: MQTTClient,
        disconnect_counts: dict[Address, int],
    ) -> None:
        self.logger = logger
        self.mqtt_client = mqtt_client
        self.prompt_response_dict = prompt_response_dict
        self.disconnect_counts = disconnect_counts

    def create_prompt_message(self, prompt: str) -> dict[str, Any]:
        """Create a prompt message to send to peers."""
        return {"type": "prompt", "content": prompt, "timestamp": time.time()}

    def create_response_message(
        self, prompt: str, response: str, original_timestamp: float
    ) -> dict[str, Any]:
        """Create a response message for a received prompt."""
        return {
            "type": "response",
            "prompt": prompt,
            "content": response,
            "original_timestamp": original_timestamp,
            "response_timestamp": time.time(),
        }

    def handle_prompt(self, message: dict[str, Any], address: Address) -> dict[str, Any] | None:
        """Handle a received prompt message."""
        content = message.get("content", "")
        timestamp = message.get("timestamp", 0)

        self.logger.info(f"Received prompt from {address}: {content[:30]}...")

        if content in self.prompt_response_dict:
            response = self.prompt_response_dict[content]
            return self.create_response_message(content, response, timestamp)
        self.logger.critical(
            f"FATAL ERROR: Received unknown prompt from {address}: {content[:30]}..."
        )
        return None

    def handle_response(
        self,
        message: dict[str, Any],
        address: Address,
        sent_prompts: dict[tuple[Address, str], dict[str, Any]],
    ) -> tuple[bool, str | None]:
        """Handle a received response message and update metrics."""
        content = message.get("content", "")
        original_prompt = message.get("prompt", "")
        original_timestamp = message.get("original_timestamp", 0)
        current_time = time.time()

        total_time_ms = (current_time - original_timestamp) * 1000

        self.logger.info(f"Received response from {address}: {content[:30]}...")
        self.logger.info(f"Response time metrics for {address}:")
        total_time_ms_no_dec = round(total_time_ms, 0)
        self.logger.info(f"  Total time: {total_time_ms_no_dec} ms")

        self.mqtt_client.send_latency_measurement(address, total_time_ms)
        self.mqtt_client.send_connection_status(address, True)

        count = self.disconnect_counts.get(address, 0)
        self.mqtt_client.send_disconnect_count(address, count)

        key = (address, original_prompt)
        if key in sent_prompts:
            expected_response = sent_prompts[key]["expected_response"]
            if content == expected_response:
                self.logger.info(f"Response from {address} is correct")
                return True, original_prompt
            self.logger.critical(
                f"FATAL ERROR: Incorrect response from {address}. "
                f"Expected: {expected_response[:30]}..."
            )
            return False, original_prompt
        self.logger.critical(f"FATAL ERROR: Received response from {address} for unknown prompt")
        return False, None


class TCPMeshDaemon:
    """Main TCP mesh daemon that manages connections and message exchange."""

    def __init__(
        self,
        host: str,
        port: int,
        peers: list[Address],
        mqtt_client: MQTTClient | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self.peers = peers
        self.connections: dict[Address, socket.socket] = {}
        self.sent_prompts: dict[tuple[Address, str], dict[str, Any]] = {}
        self.running = True
        self.lock = threading.Lock()
        self.disconnect_counts: dict[Address, int] = {}

        for peer_host, peer_port in peers:
            self.disconnect_counts[(peer_host, peer_port)] = 0

        self.logger = logging.getLogger(f"TCPMeshDaemon-{host}:{port}")

        self.mqtt_client = mqtt_client or MQTTClient(self.logger)
        self.message_handler = MessageHandler(self.logger, self.mqtt_client, self.disconnect_counts)

    def start(self) -> None:
        """Start the TCP mesh daemon."""
        server_thread = threading.Thread(target=self.run_server)
        server_thread.daemon = True
        server_thread.start()

        time.sleep(2)

        for peer_host, peer_port in self.peers:
            client_thread = threading.Thread(
                target=self.connect_to_peer, args=(peer_host, peer_port)
            )
            client_thread.daemon = True
            client_thread.start()

        hello_thread = threading.Thread(target=self.hello_message_loop)
        hello_thread.daemon = True
        hello_thread.start()

        reconnect_thread = threading.Thread(target=self.reconnection_loop)
        reconnect_thread.daemon = True
        reconnect_thread.start()

        try:
            while self.running:
                time.sleep(1)
        except KeyboardInterrupt:
            self.running = False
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
        try:
            if address in self.connections:
                return

            self.logger.info(f"Connecting to peer {peer_host}:{peer_port}")
            client_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            client_socket.settimeout(settings.hello_interval * 1.50)
            client_socket.connect((peer_host, peer_port))

            with self.lock:
                if address in self.connections:
                    # Another thread connected first; keep the existing socket.
                    client_socket.close()
                    return
                self.connections[address] = client_socket

            handler_thread = threading.Thread(
                target=self.handle_connection,
                args=(client_socket, address),
            )
            handler_thread.daemon = True
            handler_thread.start()
        except Exception as exc:
            self.logger.critical(f"FATAL ERROR connecting to peer {peer_host}:{peer_port}: {exc}")
            self.mqtt_client.send_connection_status(address, False)
            self.increment_disconnect_count(address)

    def handle_connection(self, client_socket: socket.socket, address: Address) -> None:
        """Handle an individual client connection."""
        is_our_client = address in self.peers
        try:
            buffer = ""
            while self.running:
                data = client_socket.recv(4096)

                if not data:
                    self.logger.critical(f"FATAL ERROR: Connection closed by {address}")
                    break

                buffer += data.decode("utf-8")

                messages = buffer.split("\n")
                buffer = messages.pop()

                for msg in messages:
                    if msg.strip():
                        self.process_message(msg, client_socket, address)
        except Exception as exc:
            self.logger.critical(f"FATAL ERROR handling connection from {address}: {exc}")
        finally:
            client_socket.close()
            with self.lock:
                if self.connections.get(address) is client_socket:
                    del self.connections[address]
                    if is_our_client:
                        self.increment_disconnect_count(address)
                        self.mqtt_client.send_connection_status(address, False)

    def hello_message_loop(self) -> None:
        """Send hello messages to all connected peers at regular intervals."""
        while self.running:
            time.sleep(settings.hello_interval)

            with self.lock:
                current_connections = list(self.connections.items())

            for address, conn in current_connections:
                try:
                    # Non-cryptographic keepalive prompt selection.
                    prompt = random.choice(  # nosec B311
                        list(self.message_handler.prompt_response_dict)
                    )
                    expected_response = self.message_handler.prompt_response_dict[prompt]

                    current_time = time.time()
                    self.sent_prompts[(address, prompt)] = {
                        "timestamp": current_time,
                        "expected_response": expected_response,
                    }

                    message = self.message_handler.create_prompt_message(prompt)
                    conn.sendall((json.dumps(message) + "\n").encode("utf-8"))
                    self.logger.info(f"Sent prompt to {address}: {prompt[:30]}...")
                except Exception as exc:
                    self.logger.critical(f"FATAL ERROR sending hello to {address}: {exc}")
                    conn.close()
                    with self.lock:
                        removed = self.connections.get(address) is conn
                        if removed:
                            del self.connections[address]
                    if removed:
                        self.mqtt_client.send_connection_status(address, False)
                        self.increment_disconnect_count(address)

    def reconnection_loop(self) -> None:
        """Periodically try to reconnect to disconnected peers."""
        reconnect_interval = 60

        while self.running:
            time.sleep(reconnect_interval)

            for peer_host, peer_port in self.peers:
                if (peer_host, peer_port) not in self.connections:
                    self.logger.info(f"Attempting to reconnect to {peer_host}:{peer_port}")
                    client_thread = threading.Thread(
                        target=self.connect_to_peer, args=(peer_host, peer_port)
                    )
                    client_thread.daemon = True
                    client_thread.start()

    def process_message(self, data: str, client_socket: socket.socket, address: Address) -> None:
        """Process an incoming message."""
        try:
            message: dict[str, Any] = json.loads(data)
            message_type = message.get("type", "")

            if message_type == "prompt":
                response_message = self.message_handler.handle_prompt(message, address)
                if response_message:
                    client_socket.sendall((json.dumps(response_message) + "\n").encode("utf-8"))
                    self.logger.info(
                        f"Sent response to {address}: {response_message['content'][:30]}..."
                    )
            elif message_type == "response":
                success, original_prompt = self.message_handler.handle_response(
                    message, address, self.sent_prompts
                )
                if success and original_prompt:
                    key = (address, original_prompt)
                    if key in self.sent_prompts:
                        del self.sent_prompts[key]
            else:
                self.logger.critical(
                    f"FATAL ERROR: Received unknown message type from {address}: {message_type}"
                )
        except json.JSONDecodeError:
            self.logger.critical(f"FATAL ERROR: Received invalid JSON from {address}: {data}")
        except Exception as exc:
            self.logger.critical(f"FATAL ERROR processing message from {address}: {exc}")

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
    for kind in TCPMeshSensor.KINDS:
        sensor = TCPMeshSensor(settings.local_site_name, name, kind)
        mqtt_client.publish(sensor.config_topic, json.dumps(sensor.to_json()), retain=True)

    logger.info(f"Sensor initialization complete for {name}")

    address = (host, port)
    mqtt_client.send_connection_status(address, False)
    mqtt_client.send_disconnect_count(address, 0)
