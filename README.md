# tcpmesh

TCP mesh monitoring daemon. It maintains persistent TCP connections between sites and
publishes per-peer connectivity, latency, disconnect counters, and TCP metrics to Home Assistant via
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
| `HELLO_INTERVAL` | `300` | Positive number of seconds between steady-state application probes. |
| `TCP_INFO_INTERVAL` | `60` | Positive number of seconds between Linux TCP socket samples. |
| `MAX_PAYLOAD_EXPONENT` | `12` | Maximum outgoing probe size as a power of two, from `6` (64 bytes) to `16` (65,536 bytes). |
| `LOG_LEVEL` | `INFO` | Logging level. |
| `API_ADDRESS` | `0.0.0.0` | Status API bind address. |
| `API_PORT` | `8080` | Status API listen port. |

## Peer monitoring

Each outgoing connection immediately sends a randomly generated ASCII payload
with its SHA-256 hash. For each probe, an exponent is chosen randomly from 6
through `MAX_PAYLOAD_EXPONENT` inclusive, and the payload is generated with
exactly 2 to that power bytes. By default sizes range from 64 to 4,096 bytes.
Peers accept probes up to 65,536 bytes regardless of their outgoing limit.
The JSON framing and metadata add extra bytes on the wire. The peer validates
and echoes both; the sender checks the hash and probe ID before reporting the
connection as healthy.
Subsequent probes use `HELLO_INTERVAL`. This is an integrity check, not peer
authentication. The echo protocol is incompatible with older versions: upgrade
all peers together.

On a detected disconnect, reconnection starts immediately and failed attempts
are retried after one second (each TCP connect can take up to three seconds).
An unanswered application probe times out after ten seconds. TCP keepalive is
also enabled; on systems supporting `TCP_KEEPIDLE`, `TCP_KEEPINTVL`, and
`TCP_KEEPCNT`, it uses 10 seconds idle, three seconds between checks, and three
failed checks. Other systems may use their OS defaults. Silent network failures
cannot be detected instantly, and an unresponsive application may not be
detected until the next scheduled probe.

On Linux, the daemon samples `TCP_INFO` for each outgoing peer socket immediately
after connection and every `TCP_INFO_INTERVAL` seconds, independently of hello
probes. It reports RTT, RTT variation, retransmission timeout, unacknowledged,
lost and retransmitted segments, total retransmissions, congestion window,
delivery rate, bytes acknowledged and received, receiver-window and send-buffer
limited time, path MTU, and send and receive MSS. These are local socket
measurements, not end-to-end packet-loss totals. Counters and limited times are
per socket and reset on reconnect. RTT and timeout are milliseconds, rates are
bytes per second, and limited times are cumulative milliseconds.

Disconnected sockets, non-Linux platforms, failed reads, and fields unsupported
by the kernel are reported as `null` in JSON and `-` in text, not zero. Samples
can miss changes between intervals, including retransmissions before a short
connection closes. Socket metrics are published as retained JSON to
`homeassistant/sensor/tcpmesh_<local>_<peer>_tcp_info/state`, and individual
Home Assistant sensors are discovered from that shared topic. A retained MQTT
sample can remain stale if the daemon stops unexpectedly.

## Status API

An HTTP status API serves the most recent per-peer values. Entity names come
from each peer's configured name.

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
      "last_update": 1690000000.0,
      "tcp_info": {
        "rtt_ms": 45.2,
        "rtt_variation_ms": 3.1,
        "retransmission_timeout_ms": 200.0,
        "unacknowledged_segments": 1,
        "lost_segments": 0,
        "retransmitted_segments": 0,
        "total_retransmissions": 5,
        "congestion_window_segments": 10,
        "delivery_rate_bytes_per_second": 1200000,
        "bytes_acknowledged": 4980123,
        "bytes_received": 4550001,
        "receiver_window_limited_ms": 0.0,
        "send_buffer_limited_ms": 12.0,
        "path_mtu_bytes": 1500,
        "send_mss_bytes": 1448,
        "receive_mss_bytes": 1448
      }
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
Office_tcp_info_rtt_ms: 45.2
Office_tcp_info_total_retransmissions: 5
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
