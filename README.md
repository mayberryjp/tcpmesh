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
| `TCP_KEEPALIVE_IDLE` | `HELLO_INTERVAL / 10` | Seconds a TCP connection must be idle before keepalive probes start; minimum 1. |
| `TCP_KEEPALIVE_INTERVAL` | `HELLO_INTERVAL / 100` | Seconds between TCP keepalive probes; minimum 1. |
| `TCP_KEEPALIVE_COUNT` | `3` | Failed TCP keepalive probes before the connection is considered dead. |
| `MAX_PAYLOAD_EXPONENT` | `12` | Maximum outgoing probe size as a power of two, from `6` (64 bytes) to `16` (65,536 bytes). |
| `HISTORY_PATH` | `/data/tcpmesh.db` | SQLite file for probe and outage history. Empty keeps history in memory only. |
| `HISTORY_RETENTION_DAYS` | `30` | Days of probe and outage history kept (1–365); also the longest query window. |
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

## Home Assistant mesh card

The optional [mesh card](tcpmesh-card.js) shows connections from one site.
Each card explicitly maps its peers to Home Assistant entity IDs, so sites can
have different peers or entity naming conventions. It has no site dropdown or
additional custom-card dependencies.

### Install with HACS

1. In HACS, open the three-dot menu, select **Custom repositories**, and add
   `https://github.com/mayberryjp/tcpmesh` as a **Dashboard** repository.
2. Find **TCP Mesh Card** in HACS and select **Download**. HACS normally adds
   the resource automatically; if it does not, add
   `/hacsfiles/tcpmesh/tcpmesh-card.js` as a JavaScript module in
   **Settings → Dashboards → Resources**. Remove any older resource for this
   card to avoid loading it twice.
3. Add a manual dashboard card using [the Office example](ha/tcpmesh-card.example.yaml),
   and change the site, peers, and entity IDs for that Home Assistant instance.

After an update is pushed, let HACS detect it or select **Update information**,
then download or **Redownload** the updated version and reload the dashboard.
Updating information alone does not download the card. If releases exist, select
the default branch when you need changes newer than the latest release.

### Manual installation

Alternatively, copy `tcpmesh-card.js` to `www/tcpmesh-card.js` in the Home
Assistant configuration directory, add `/local/tcpmesh-card.js` as a JavaScript
module, and configure the card as described above. Copy updates again when the
file changes.

Each peer needs a `name` and a connectivity `binary_sensor` in `connection`;
`latency` and `disconnects` are optional `sensor` entities. `history_hours`
sets the number of hours shown in the connection history bars (1–168, default
24); set it to `0` to hide them. For example, Farm's existing entities use a
different naming pattern:

```yaml
type: custom:tcpmesh-card
site: Farm
peers:
  - name: Office
    connection: binary_sensor.connection_from_farm_to_office
    latency: sensor.latency_from_farm_to_office
    disconnects: sensor.disconnects_from_farm_to_office
```

Add an entry for each peer you want displayed. Missing or unavailable connection
entities appear as unknown, not connected. Missing entity IDs are reported on the
card. Latency summaries use available readings from connected peers only; a
disconnect total is marked partial when not every peer has a valid count.
Disconnect counts reset when the daemon restarts.

The history bars show connected, disconnected, and unknown periods for each
peer. History comes from Home Assistant's recorder, so connection entities
must not be excluded from it and the available period depends on its retention.

## Status API and dashboard

The status API and web dashboard share `API_PORT`. Entity names come from each
peer's configured name.

| Path | Format | Description |
| --- | --- | --- |
| `/` | HTML or JSON | The [web dashboard](#web-dashboard) for browsers (`Accept: text/html`); the same JSON as `/status` for any other client. |
| `/status` | JSON | Structured per-peer values, the current outage and last failure, plus a flat `indicators` map. |
| `/status.txt` | text | One keyword line per value, e.g. `farm_status: OK`. |
| `/stats` | JSON | Probe counts, latency percentiles, success rate, and uptime per peer over a rolling window. |
| `/outages` | JSON | Recorded outages with their classified cause, newest first. |
| `/history` | JSON | Latency percentiles and failure counts in time buckets, for charts. |

`/stats`, `/outages`, and `/history` accept `?window=` (a number plus `m`, `h`,
or `d`, e.g. `90m`, `24h`, `7d`; default and maximum `HISTORY_RETENTION_DAYS`)
and `?peer=<name>`. `/outages` also accepts `?limit=` (default 100, maximum
1000) and reports `truncated` when the limit cut the list. `/history` also
accepts `?bucket=` (e.g. `1h`; default about a 120th of the window, at least five
minutes; at most 2000 buckets), with buckets aligned to multiples of their size.
Invalid values return a JSON `{"error": ...}` with status 400, or 404 for an
unknown peer.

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
      "outage": null,
      "last_failure": { "reason": "reset", "time": 1689990000.0 },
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
Office_last_failure: reset
Office_tcp_info_rtt_ms: 45.2
Office_tcp_info_total_retransmissions: 5
```

`<name>_status` is `OK` when the peer is connected and `FAIL` otherwise.
`outage` is the outage in progress (or `null`), and `last_failure` is the most
recent classified failure, or `null` if none is recorded.

### History, outages, and failure classification

Every probe result is stored for `HISTORY_RETENTION_DAYS` (default 30) in the
SQLite file at `HISTORY_PATH`, so history survives restarts. The compose files
mount a `tcpmesh-data` volume at `/data` for this; without a volume the history
lasts only as long as the container. If the file cannot be opened, the daemon
logs a warning and keeps history in memory instead.

`/stats` reports, per peer and window, `probes`, `successes`, `failures`,
`success_rate`, `uptime_percent`, `outages`, `downtime_seconds`,
`outages_by_reason`, and `latency_ms` with `min`, `avg`, `max`, `p50`, `p90`,
`p95`, and `p99`. Percentiles use linear interpolation over successful probes
only, so they reflect the sampling rate (`HELLO_INTERVAL`) and the randomized
payload sizes. Uptime is measured from the first recorded data when the window
is longer than the history collected so far.

An outage starts at the first failure after a healthy period (or at startup if
the peer is unreachable) and ends at the next verified probe echo. Each outage
records the first cause (`reason`), the most recent (`last_reason`), and the
number of failed attempts. An outage still open when the daemon stops is closed
at its last recorded failure and marked `interrupted`.

Failures are classified as:

| Reason | Meaning |
| --- | --- |
| `refused` | Host reachable, but nothing is listening on the port. |
| `unreachable` | No route to the host, or the network is down. |
| `connect_timeout` | Connection attempts went unanswered (firewall drop or host off). |
| `probe_timeout` | Connected, but no echo arrived within ten seconds. |
| `keepalive_timeout` | An established connection died silently and TCP keepalive gave up. |
| `reset` | The peer or a middlebox reset the connection. |
| `closed` | The peer closed the connection cleanly. |
| `corrupt` | The echo's hash did not match its content: data was altered in transit. |
| `protocol` | A malformed, oversized, or unexpected message. |
| `other` | Any other error. |

### Web dashboard

Open `http://<host>:<API_PORT>/` in a browser. The page is self-contained (no
external requests, so it works on isolated networks), uses a dark theme, and
refreshes every 15 seconds. Pick a 1 h, 24 h, 7 d, or 30 d
window, and click a peer to focus the charts on it. It is built for spotting
patterns by eye rather than reporting verdicts:

- **Peers:** live state, p50/p95/p99, success rate, uptime, and last failure.
- **Compare over time:** one latency chart, in milliseconds or relative to each
  peer's own norm (so a slowdown on one peer stands out from the others), with a
  heat strip per peer underneath on the same time axis. Strip colour shows how
  slow each period was against that peer's norm, and bars mark outages in the
  colour of their cause. Hovering shows every peer at that moment. If all peers
  slow or drop together the cause is likely local to this site; if only one does,
  look at that path.
- **Time-of-day patterns:** disconnects by hour of day and by weekday, a day by
  hour downtime calendar (the number in a cell is how many peers were down), and
  typical latency by hour of day per peer. A tall bar, a vertical stripe, or an
  amber column at the same hour points to something recurring. Hours use your
  browser's time zone; switch to UTC to compare sites. These need several days of
  history, so use 7 d or 30 d.
- **Outages:** causes and the full outage history.

The URL hash keeps the view and can be shared, e.g. `/#7d/Office?mode=rel&tz=utc`.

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
