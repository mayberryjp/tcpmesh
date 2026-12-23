"""TCP mesh worker entrypoint."""

from tcpmesh import api
from tcpmesh import VERSION
from tcpmesh.config import settings
from tcpmesh.history import HistoryStore
from tcpmesh.logging import configure_logging, get_logger
from tcpmesh.mesh import MQTTClient, TCPMeshDaemon, initialize_peer_sensor, parse_peers


def main() -> None:
    """Configure logging, connect to MQTT, and run the mesh daemon."""
    configure_logging(settings.log_level)
    logger = get_logger("tcpmesh")

    logger.info("Starting TCP Mesh Daemon %s", VERSION)
    logger.info("Configuration:")
    logger.info("  MQTT_HOST: %s", settings.mqtt_host)
    logger.info("  MQTT_USERNAME: %s", settings.mqtt_username)
    logger.info("  LISTEN_ADDRESS: %s", settings.listen_address)
    logger.info("  LISTEN_PORT: %s", settings.listen_port)
    logger.info("  LOCAL_SITE_NAME: %s", settings.local_site_name)
    logger.info("  PEERS: %s", settings.peers)
    logger.info("  API_ADDRESS: %s", settings.api_address)
    logger.info("  API_PORT: %s", settings.api_port)
    logger.info("  HISTORY_PATH: %s", settings.history_path)
    logger.info("  HISTORY_RETENTION_DAYS: %s", settings.history_retention_days)

    mqtt_client = MQTTClient(logger)
    if not mqtt_client.connected:
        logger.critical("Failed to connect to MQTT broker. Exiting.")
        return

    history = HistoryStore(settings.history_path, settings.history_retention_days)
    try:
        parsed_peers = parse_peers(settings.peers)
        peers = [(host, port) for _, host, port in parsed_peers]
        for name, host, port in parsed_peers:
            mqtt_client.peer_names[(host, port)] = name
            mqtt_client.status_registry.register((host, port), name)
        for name, host, port in parsed_peers:
            initialize_peer_sensor(name, host, port, mqtt_client)
        api.start(
            mqtt_client.status_registry,
            settings.api_address,
            settings.api_port,
            settings.local_site_name,
            history,
        )
        daemon = TCPMeshDaemon(
            settings.listen_address,
            settings.listen_port,
            peers,
            mqtt_client,
            history=history,
            peer_names=mqtt_client.peer_names,
        )
        daemon.start()
    except KeyboardInterrupt:
        logger.info("Shutting down...")
    except Exception:
        logger.exception("FATAL ERROR")
    finally:
        mqtt_client.disconnect_persistent()
        history.close()
        logger.info("MQTT client disconnected")
