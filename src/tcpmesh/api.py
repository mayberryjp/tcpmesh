"""HTTP status API exposing the most recent per-peer mesh status.

Two representations are served from the same data:

* JSON (default) at ``/`` and ``/status`` — structured values plus a flat
  ``indicators`` map such as ``{"farm_status": "OK"}``.
* Plain text at ``/status.txt`` (or ``?format=text``) — one keyword line per
  value, e.g. ``farm_status: OK``, suitable for keyword-match monitors.
"""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, cast
from urllib.parse import parse_qs, urlparse

from tcpmesh.logging import get_logger
from tcpmesh.status import PeerStatus, StatusRegistry

log = get_logger(__name__)


def _status_word(peer: PeerStatus) -> str:
    """Return the keyword-friendly health word for a peer."""
    return "OK" if peer.connected else "FAIL"


def _peer_payload(peer: PeerStatus) -> dict[str, Any]:
    """Serialize one peer's latest values for the JSON response."""
    return {
        "name": peer.name,
        "status": _status_word(peer),
        "connected": peer.connected,
        "latency_ms": None if peer.latency_ms is None else round(peer.latency_ms),
        "disconnect_count": peer.disconnect_count,
        "last_update": peer.last_update,
        "tcp_info": peer.tcp_info,
    }


def build_json(registry: StatusRegistry, site_name: str) -> bytes:
    """Build the JSON status document."""
    peers = registry.snapshot()
    payload: dict[str, Any] = {
        "site": site_name,
        "peers": [_peer_payload(peer) for peer in peers],
        "indicators": {f"{peer.name}_status": _status_word(peer) for peer in peers},
    }
    return json.dumps(payload, indent=2).encode("utf-8")


def build_text(registry: StatusRegistry, site_name: str) -> bytes:
    """Build the plain-text keyword document."""
    lines: list[str] = []
    for peer in registry.snapshot():
        latency = "-" if peer.latency_ms is None else str(round(peer.latency_ms))
        lines.append(f"{peer.name}_status: {_status_word(peer)}")
        lines.append(f"{peer.name}_connected: {str(peer.connected).lower()}")
        lines.append(f"{peer.name}_latency_ms: {latency}")
        lines.append(f"{peer.name}_disconnect_count: {peer.disconnect_count}")
        for name, value in peer.tcp_info.items():
            lines.append(f"{peer.name}_tcp_info_{name}: {'-' if value is None else value}")
    return ("\n".join(lines) + "\n").encode("utf-8")


class _StatusHandler(BaseHTTPRequestHandler):
    """Serves the status document as JSON or plain text."""

    server_version = "tcpmesh-status/1.0"

    def do_GET(self) -> None:  # noqa: N802 (name mandated by BaseHTTPRequestHandler)
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        fmt = parse_qs(parsed.query).get("format", [""])[0].lower()

        if path not in {"/", "/status", "/status.txt"}:
            self._respond(404, "text/plain; charset=utf-8", b"not found\n")
            return

        server = cast(StatusHTTPServer, self.server)
        if path.endswith(".txt") or fmt in {"text", "txt"}:
            body = build_text(server.registry, server.site_name)
            content_type = "text/plain; charset=utf-8"
        else:
            body = build_json(server.registry, server.site_name)
            content_type = "application/json; charset=utf-8"
        self._respond(200, content_type, body)

    def _respond(self, code: int, content_type: str, body: bytes) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        """Route the handler's access logging to the module logger at debug level."""
        log.debug("status api %s", format % args)


class StatusHTTPServer(ThreadingHTTPServer):
    """HTTP server that shares a status registry with its request handlers."""

    daemon_threads = True

    def __init__(
        self, address: tuple[str, int], registry: StatusRegistry, site_name: str
    ) -> None:
        super().__init__(address, _StatusHandler)
        self.registry = registry
        self.site_name = site_name


def serve(registry: StatusRegistry, host: str, port: int, site_name: str) -> None:
    """Run the status API server, blocking until the process exits."""
    server = StatusHTTPServer((host, port), registry, site_name)
    log.info("Status API listening on %s:%s", host, port)
    server.serve_forever()


def start(registry: StatusRegistry, host: str, port: int, site_name: str) -> threading.Thread:
    """Start the status API server in a daemon thread and return the thread."""
    thread = threading.Thread(
        target=serve,
        args=(registry, host, port, site_name),
        name="status-api",
        daemon=True,
    )
    thread.start()
    return thread
