"""Tests for the Home Assistant MQTT discovery entity model."""

from tcpmesh.mesh import TCPMeshSensor


def test_entity_ids_contain_no_ip_or_port() -> None:
    sensor = TCPMeshSensor("Farm", "Office", "connection")
    assert sensor.unique_id == "tcpmesh_Farm_Office_connected"
    assert sensor.name == "Connection From Farm to Office"
    assert sensor.state_topic == "homeassistant/binary_sensor/tcpmesh_Farm_Office_connected/state"


def test_entity_payload_has_no_device_or_ip() -> None:
    latency = TCPMeshSensor("Farm", "Office", "latency")
    payload = latency.to_json()
    assert payload["name"] == "Latency From Farm to Office"
    assert payload["unique_id"] == "tcpmesh_Farm_Office_latency"
    assert payload["unit_of_measurement"] == "ms"
    assert "device" not in payload
