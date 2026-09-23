# tcpmesh

TCP mesh monitoring daemon. It maintains persistent TCP connections between sites and
publishes per-peer connectivity, latency, and disconnect counters to Home Assistant via
MQTT discovery. Home Assistant entities are named from a local site name and each peer
name (no IP addresses or ports appear in entity identifiers or names).

## Configuration

All configuration is supplied through environment variables (set them in `docker-compose.yml`):

| Variable | Default | Description |
| --- | --- | --- |
| `MQTT_HOST` | `localhost` | MQTT broker host. |
| `MQTT_USERNAME` | `username` | MQTT username. |
| `MQTT_PASSWORD` | `password` | MQTT password. |
| `LISTEN_ADDRESS` | `0.0.0.0` | Local TCP bind address. |
| `LISTEN_PORT` | `55555` | Local TCP listen port. |
| `LOCAL_SITE_NAME` | `local` | Local site name used as the "Connection From" side in entity names. |
| `PEERS` | `peer1=192.168.49.80:55555` | Comma-separated `Name=IP:PORT` peers. |
| `HELLO_INTERVAL` | `300` | Seconds between keepalive probes. |
| `LOG_LEVEL` | `INFO` | Logging level. |
| `API_ADDRESS` | `0.0.0.0` | Status API bind address. |
| `API_PORT` | `8080` | Status API listen port. |

## Status API

An HTTP status API serves the most recent per-peer values (connection status,
latency, disconnect count). Entity names come from each peer's configured name.

| Path | Format | Description |
| --- | --- | --- |
| `/` or `/status` | JSON | Structured per-peer values plus a flat `indicators` map. |
| `/status.txt` | text | One keyword line per value, e.g. `farm_status: OK`. |

The JSON response looks like:

```json
{
  "site": "Farm",
  "peers": [
    {
      "name": "Office",
      "status": "OK",
      "connected": true,
      "latency_ms": 47,
      "disconnect_count": 2,
      "last_update": 1690000000.0
    }
  ],
  "indicators": { "Office_status": "OK" }
}
```

The plain-text form is meant for keyword-match monitors:

```text
Office_status: OK
Office_connected: true
Office_latency_ms: 47
Office_disconnect_count: 2
```

`<name>_status` is `OK` when the peer is connected and `FAIL` otherwise.

## Local runbook

```bash
make install      # pip install .[dev]
make lint         # ruff check .
make typecheck    # mypy src
make test         # pytest -q
make docker-build # docker build -t tcpmesh:dev .
make docker-run   # docker compose up
```

Run the daemon directly:

```bash
python -m tcpmesh
```
