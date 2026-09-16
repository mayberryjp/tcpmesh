"""Tests for the Home Assistant MQTT discovery entity model."""

from tcpmesh.mesh import TCPMeshSensor


def test_entity_ids_contain_no_ip_or_port() -> None:
    sensor = TCPMeshSensor("Farm", "Office", "connection")
    assert sensor.unique_id == "tcpmesh_Farm_Office_connected"
    assert sensor.name == "Connection From Farm to Office"
    assert sensor.state_topic == "homeassistant/binary_sensor/tcpmesh_Farm_Office_connected/state"


def test_entities_share_one_named_device() -> None:
    latency = TCPMeshSensor("Farm", "Office", "latency")
    payload = latency.to_json()
    assert payload["name"] == "Latency From Farm to Office"
    assert payload["unit_of_measurement"] == "ms"
    assert latency.device["identifiers"] == ["tcpmesh_Farm_Office"]
    assert latency.device["name"] == "Connection From Farm to Office"
